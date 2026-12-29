"""Handyman visit actions, private evidence and administrator review."""
from django.contrib import messages
from django.db import IntegrityError, OperationalError, transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from archive.services import is_archived
from notifications.services import notify_user

from .forms import AbsenceForm, LocationForm, VisitReviewForm
from .models import Job, VisitAttempt, VisitLocationIssue
from .permissions import get_role, role_required
from .views import _back
from .visits import (active_travel, admin_url, before_booked_date, can_attempt,
                     customer_url, notify_visit, record_location_issue)


def _locked_job(request, pk):
    return get_object_or_404(Job.objects.select_for_update(), pk=pk, handyman=request.user)


@require_POST
@role_required('handyman')
@transaction.atomic
def on_my_way(request, pk):
    job = _locked_job(request, pk)
    now = timezone.now()
    if before_booked_date(job, now):
        messages.error(request, 'Travel updates are available from the booked date.')
    elif not can_attempt(job, now):
        messages.error(request, 'A new visit is not available yet. Check the booking or outstanding review.')
    elif active_travel(job, now):
        messages.info(request, 'You have already marked yourself on the way.')
    else:
        VisitAttempt.objects.create(job=job, departed_at=now)
        notify_visit(job, 'Handyman on the way',
                     f'Your handyman is on the way to {job.reference}.')
        messages.success(request, 'The customer and administrator have been notified.')
    return _back(request, pk)


@require_POST
@role_required('handyman')
@transaction.atomic
def cancel_travel(request, pk):
    job = _locked_job(request, pk)
    travelling = active_travel(job) if job.is_open else None
    if not job.is_open or travelling is None:
        messages.error(request, 'There is no active travel update to cancel.')
    else:
        travelling.status = VisitAttempt.WITHDRAWN
        travelling.withdrawn_at = timezone.now()
        travelling.save(update_fields=['status', 'withdrawn_at'])
        notify_visit(job, 'Travel update cancelled',
                     f'The handyman cancelled the travel update for {job.reference}. The booking is unchanged.')
        messages.success(request, 'Travel update cancelled. Your booking is unchanged.')
    return _back(request, pk)


@require_POST
@role_required('handyman')
@transaction.atomic
def customer_absent(request, pk):
    job = _locked_job(request, pk)
    now = timezone.now()
    if before_booked_date(job, now):
        messages.error(request, 'Unsuccessful visits can only be reported from the booked date.')
        return _back(request, pk)
    if not can_attempt(job, now):
        messages.error(request, 'Report an unsuccessful visit before clocking in, and only when another visit is allowed.')
        return _back(request, pk)

    form = AbsenceForm(request.POST, request.FILES)
    if not form.is_valid():
        if not LocationForm(request.POST).is_valid():
            record_location_issue(job, VisitLocationIssue.ABSENCE, 'invalid')
        messages.error(request, 'Visit report not saved: ' + '; '.join(
            str(error) for errors in form.errors.values() for error in errors))
        return _back(request, pk)

    attempt = active_travel(job, now) or VisitAttempt(job=job)
    attempt.status = VisitAttempt.ABSENT
    attempt.reported_at = now
    for field in ('note', 'photo', 'latitude', 'longitude', 'accuracy'):
        setattr(attempt, field, form.cleaned_data[field])
    attempt.save()
    notify_visit(job, 'Unsuccessful visit reported',
                 f'The handyman reported that access was unavailable for {job.reference}. '
                 'The administrator will review the report before another visit.')
    messages.success(request, 'Visit attempt recorded. Wait for administrator instructions. No working time has been added.')
    return _back(request, pk)


@require_POST
@role_required('admin')
@transaction.atomic
def review_visit(request, pk):
    # Lock parent before the attempt, just like the handyman actions.
    attempt = get_object_or_404(VisitAttempt.objects.only('job_id'), pk=pk)
    job = get_object_or_404(Job.objects.select_for_update(), pk=attempt.job_id)
    attempt = get_object_or_404(job.visit_attempts, pk=pk)
    if is_archived('jobs', job, request.user):
        messages.error(request, 'Unarchive this job before reviewing a visit.')
    elif not attempt.pending_review:
        messages.error(request, 'This visit is not waiting for review.')
    else:
        form = VisitReviewForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Enter review instructions (up to 1000 characters).')
        else:
            attempt.reviewed_at = timezone.now()
            attempt.reviewed_by = request.user
            attempt.review_note = form.cleaned_data['note']
            attempt.save(update_fields=['reviewed_at', 'reviewed_by', 'review_note'])
            for user in (job.customer, job.handyman):
                notify_user(user, 'job', 'Visit report reviewed',
                            f'{job.reference}: {attempt.review_note}', url=customer_url(job))
            messages.success(request, 'Visit review saved. Instructions sent to both parties.')
    return redirect(admin_url(job))


@role_required('admin', 'handyman')
def visit_photo(request, pk):
    attempts = VisitAttempt.objects.exclude(photo='').select_related('job')
    if get_role(request.user) == 'handyman':
        attempts = attempts.filter(job__handyman=request.user)
    attempt = get_object_or_404(attempts, pk=pk)
    try:
        file = attempt.photo.open('rb')
    except FileNotFoundError:
        raise Http404
    response = FileResponse(file)
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_POST
@role_required('handyman')
@transaction.atomic
def location_issue(request, pk):
    job = _locked_job(request, pk)
    action, reason = request.POST.get('action'), request.POST.get('reason')
    if action not in dict(VisitLocationIssue.ACTIONS) or reason not in dict(VisitLocationIssue.REASONS):
        return JsonResponse({'recorded': False}, status=400)
    open_log = job.time_logs.filter(clocked_out_at__isnull=True).exists()
    # A capture warning must concern a currently available action.
    allowed = (
        (action == VisitLocationIssue.ABSENCE and can_attempt(job))
        or (action == VisitLocationIssue.CLOCK_IN and job.status in (Job.ASSIGNED, Job.IN_PROGRESS)
            and not before_booked_date(job)
            and not open_log and not job.visit_attempts.filter(
                status=VisitAttempt.ABSENT, reviewed_at__isnull=True).exists())
        or (action == VisitLocationIssue.CLOCK_OUT and job.is_open and open_log)
        or (action == VisitLocationIssue.COMPLETE and job.status == Job.IN_PROGRESS and open_log)
    )
    if not allowed:
        return JsonResponse({'recorded': False}, status=409)
    record_location_issue(job, action, reason)
    return JsonResponse({'recorded': True})


def _address_confirmation_conflict(exc):
    """Recognise expected write contention, but do not hide unrelated DB errors."""
    detail = str(exc).lower()
    cause = exc.__cause__
    if isinstance(exc, IntegrityError):
        constraint = getattr(getattr(cause, 'diag', None), 'constraint_name', '') or ''
        if ('unique constraint failed: jobs_jobaddresslocation.job_id' in detail
                or constraint == 'jobs_jobaddresslocation_job_id_key'):
            return 'Another administrator confirmed this address. Refresh the page before trying again.'
        return ''
    sqlite_code = getattr(cause, 'sqlite_errorcode', None)
    sqlstate = getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None)
    if ((sqlite_code is not None and sqlite_code & 0xff in (5, 6))
            or sqlstate in ('40001', '40P01', '55P03')
            or any(s in detail for s in ('database is locked', 'database table is locked',
                                         'database schema is locked'))):
        return 'The system is busy. The address location was not saved. Refresh the page before trying again.'
    return ''


@require_POST
@role_required('admin')
def confirm_job_address(request, pk):
    from .distance_checks import confirmation_token
    from .forms import JobAddressLocationForm
    from .models import JobAddressLocation

    saved = False
    try:
        with transaction.atomic():
            job = get_object_or_404(Job.objects.select_for_update(), pk=pk)
            form = JobAddressLocationForm(request.POST)
            if is_archived('jobs', job, request.user):
                messages.error(request, 'Unarchive the job before confirming its address location.')
            elif not job.address.strip():
                messages.error(request, 'No booked address is available to confirm.')
            elif not form.is_valid():
                messages.error(request, 'Address location not saved: ' + '; '.join(
                    str(error) for errors in form.errors.values() for error in errors))
            elif (form.cleaned_data['address_snapshot'] != job.address
                  or form.cleaned_data['confirmation_token'] != confirmation_token(job)):
                messages.error(request, 'The address or its confirmation has changed. Review the current details and try again.')
            else:
                JobAddressLocation.objects.update_or_create(job=job, defaults={
                    'address_snapshot': job.address,
                    'latitude': form.cleaned_data['latitude'],
                    'longitude': form.cleaned_data['longitude'],
                    'confirmed_at': timezone.now(),
                    'confirmed_by': request.user,
                })
                saved = True
    except (OperationalError, IntegrityError) as exc:
        message = _address_confirmation_conflict(exc)
        if not message:
            raise
        messages.error(request, message)
    else:
        if saved:
            messages.success(request, 'Address location confirmed. Distance checks have been recalculated.')
    return redirect(reverse('accounts_admin:work_progress_job', args=[pk]) + '#job-address-location')
