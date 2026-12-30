from datetime import date

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.paging import paginate
from accounts.private_files import private_file
from .directions import map_preview_url
from archive.services import in_lists, is_archived
from .forms import (
    CompletionForm,
    EvidenceForm,
    FlagForm,
    ProgressReportForm,
    LocationForm,
)
from .models import Job, ProgressReport, TimeLog, WorkEvidence, VisitLocationIssue
from .report_warnings import missing_report_blocker, missing_report_context, missing_report_dates
from .visits import (active_travel, attach_arrival, before_booked_date, pending_absence,
                     record_location_issue, visit_context)
from bookings.cancellation import cancel_plan, withdraw_issue
from bookings.models import Appointment, AppointmentEvent, ServiceRequest
from bookings.waiting import somebody_may_be_free
from .permissions import base_template_for, get_role, role_required
from .signals import job_completed

ALL_ROLES = ('admin', 'handyman', 'customer')


def jobs_for(user):
    """Jobs the user may see: admin all, handyman/customer only their own."""
    qs = Job.objects.select_related('customer', 'handyman')
    role = get_role(user)
    if role == 'admin':
        return qs
    if role == 'handyman':
        return qs.filter(handyman=user)
    return qs.filter(customer=user)


@role_required(*ALL_ROLES)
def job_list(request):
    role = get_role(request.user)
    jobs = in_lists(jobs_for(request.user), 'jobs', request.user).select_related('service_request')      # the others: the Archive page
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '')
    handyman = request.GET.get('handyman', '')
    if q:
        jobs = jobs.filter(
            Q(reference__icontains=q) | Q(service_name__icontains=q) |
            Q(customer__first_name__icontains=q) | Q(customer__last_name__icontains=q) |
            Q(handyman__first_name__icontains=q) | Q(handyman__last_name__icontains=q))
    if status in dict(Job.STATUS_CHOICES):
        jobs = jobs.filter(status=status)
    if role == 'admin' and handyman.isdigit():
        jobs = jobs.filter(handyman_id=int(handyman))
    jobs = jobs.order_by('-created_at', '-pk')
    if request.GET.get('delayed'):
        jobs = [j for j in jobs if j.is_delayed]
    if request.GET.get('flagged') and role == 'admin':
        jobs = [j for j in jobs if j.is_flagged]
    pager = paginate(request, jobs, noun='job', order='Newest first')
    context = {
        'base_template': base_template_for(request.user), 'role': role, 'jobs': pager.rows, 'pager': pager,
        'filtered': any(request.GET.get(name) for name in ('q', 'status', 'handyman', 'delayed', 'flagged')),
        'status_choices': Job.STATUS_CHOICES, 'f': request.GET,
        'handymen': get_user_model().objects.filter(role='handyman') if role == 'admin' else [],
    }
    return render(request, 'jobs/job_list.html', context)


@role_required(*ALL_ROLES)
def job_detail(request, pk):
    job = get_object_or_404(jobs_for(request.user), pk=pk)
    role = get_role(request.user)
    context = {
        'base_template': base_template_for(request.user), 'role': role, 'job': job,
        'time_logs': job.time_logs.all(), 'reports': job.reports.all(),
        'evidence': job.evidence.select_related('uploaded_by'),
        'open_log': job.time_logs.filter(clocked_out_at__isnull=True).first(),
        'complaints': job.complaints.all() if role == 'admin' else [],
    }
    context.update(visit_context(job))
    if role == 'handyman':
        context.update(missing_report_context(job, request.user, logs=context['time_logs'], reports=context['reports']))
    if role == 'handyman' and job.is_open:
        context['show_directions'] = True             # the link itself is in jobs/_visit_actions.html
        offer = job.service_request and job.service_request.handyman_responses.filter(handyman=request.user).first()
        context['withdraw_offer'] = offer if offer and not withdraw_issue(offer) else None
        context['map_preview_url'] = map_preview_url(job.address)
        today = job.reports.filter(report_date=timezone.localdate()).first()
        context['report_form'] = ProgressReportForm(instance=today)
        context['evidence_form'] = EvidenceForm(job=job)
        context['complete_form'] = CompletionForm()
    if role == 'customer' and job.is_open:              # until the first clock-in the customer cancels here
        context['can_cancel'] = job.service_request is not None and cancel_plan(job.service_request).allowed
    if role == 'admin':
        context['flag_form'] = FlagForm()
        context['location_issues'] = job.location_issues.all()
        context['visit_review_archived'] = is_archived('jobs', job, request.user)
    return render(request, 'jobs/job_detail.html', context)


def _own_job(request, pk):
    """Job of the logged-in handyman (404 for anyone else's)."""
    return get_object_or_404(Job, pk=pk, handyman=request.user)


@require_POST
@role_required('handyman')
def clock_in(request, pk):
    with transaction.atomic():
        job = get_object_or_404(
            Job.objects.select_for_update(),
            pk=pk,
            handyman=request.user,
        )

        if not job.is_open:
            messages.error(
                request,
                'This job is no longer open.'
            )

        elif pending_absence(job):
            messages.error(request, 'Wait for the administrator to review the unsuccessful visit.')

        elif job.status == Job.ON_HOLD:
            messages.error(
                request,
                'This job is on hold. Resolve the outstanding '
                'material request before resuming work.'
            )
            
        elif job.time_logs.filter(
            clocked_out_at__isnull=True
        ).exists():
            messages.error(
                request,
                'You are already clocked in on this job.'
            )

        elif before_booked_date(job):
            messages.error(request, 'Clock-in is available from the booked date.')

        else:
            form = LocationForm(request.POST)

            if not form.is_valid():
                record_location_issue(job, VisitLocationIssue.CLOCK_IN, 'invalid')
                messages.error(
                    request,
                    'A valid location is required to clock in. '
                    'Enable location access and try again.'
                )
            else:
                log = TimeLog.objects.create(
                    job=job,
                    arrived_at=timezone.now(),
                    clock_in_latitude=form.cleaned_data['latitude'],
                    clock_in_longitude=form.cleaned_data['longitude'],
                    clock_in_accuracy=form.cleaned_data['accuracy'],
                )

                attach_arrival(job, log)

                if job.status == Job.ASSIGNED:
                    job.status = Job.IN_PROGRESS
                    job.save(
                        update_fields=['status', 'updated_at']
                    )

                messages.success(
                    request,
                    'Arrival time and location recorded successfully.'
                )

    if job.status == Job.ASSIGNED and request.POST.get('error_next'):
        return _back(request, pk, next_field='error_next')
    return _back(request, pk)


@require_POST
@role_required('handyman')
def clock_out(request, pk):
    with transaction.atomic():
        job = get_object_or_404(
            Job.objects.select_for_update(),
            pk=pk,
            handyman=request.user,
        )

        log = job.time_logs.filter(
            clocked_out_at__isnull=True
        ).first()

        if not log:
            messages.error(
                request,
                'You are not clocked in on this job.'
            )

        else:
            form = LocationForm(request.POST)

            if not form.is_valid():
                record_location_issue(job, VisitLocationIssue.CLOCK_OUT, 'invalid')
                messages.error(
                    request,
                    'A valid location is required to clock out. '
                    'Enable location access and try again.'
                )
            else:
                log.clocked_out_at = timezone.now()
                log.clock_out_latitude = form.cleaned_data['latitude']
                log.clock_out_longitude = form.cleaned_data['longitude']
                log.clock_out_accuracy = form.cleaned_data['accuracy']

                log.save(update_fields=[
                    'clocked_out_at',
                    'clock_out_latitude',
                    'clock_out_longitude',
                    'clock_out_accuracy',
                ])

                messages.success(
                    request,
                    'Clock-out time and location recorded successfully.'
                )

    return _back(request, pk)


def _report_write_conflict(exc):
    """Recognise report uniqueness conflicts and transient database write contention.

    Handle these only after exiting atomic(), including failures during commit.
    Other database errors must still be raised, rather than silently hidden.
    """
    detail = str(exc).lower()
    if isinstance(exc, IntegrityError):
        if ('one_report_per_job_day' in detail
                or 'unique constraint failed: jobs_progressreport.job_id, jobs_progressreport.report_date' in detail):
            return 'A report for this work date was saved in another session. Refresh the page before trying again.'
        return ''
    cause = exc.__cause__
    sqlite_code = getattr(cause, 'sqlite_errorcode', None)
    sqlstate = getattr(cause, 'sqlstate', None) or getattr(cause, 'pgcode', None)
    if ((sqlite_code is not None and sqlite_code & 0xff in (5, 6))
            or sqlstate in ('40001', '40P01', '55P03')
            or any(s in detail for s in ('database is locked', 'database table is locked',
                                         'database schema is locked'))):
        return 'The system is busy. Your report was not saved. Refresh the page before trying again.'
    return ''


@require_POST
@role_required('handyman')
def submit_report(request, pk):
    try:
        with transaction.atomic():
            job = get_object_or_404(Job.objects.select_for_update(), pk=pk, handyman=request.user)
            if not job.is_open:
                messages.error(request, 'This job is no longer open.')
                return _back(request, pk)
            report_date = timezone.localdate()
            today = job.reports.filter(report_date=report_date).first()
            form = ProgressReportForm(request.POST, instance=today)
            if not form.is_valid():
                messages.error(request, 'Report not saved: ' + '; '.join(
                    e for errs in form.errors.values() for e in errs))
                return _back(request, pk)
            report = form.save(commit=False)
            report.job, report.author = job, request.user
            report.report_date = report_date
            report.save()
    except (OperationalError, IntegrityError) as exc:
        message = _report_write_conflict(exc)
        if not message:
            raise
        messages.error(request, message)
    else:
        messages.success(request, "Today's work report saved.")
    return _back(request, pk)


@require_POST
@role_required('handyman')
def submit_missing_report(request, pk):
    """Accept a new report only for an outstanding, recorded work date."""
    try:
        with transaction.atomic():
            job = get_object_or_404(Job.objects.select_for_update(), pk=pk, handyman=request.user)
            blocker = missing_report_blocker(job, request.user, lock=True)
            if blocker:
                messages.error(request, blocker)
                return _back(request, pk)
            try:
                report_date = date.fromisoformat(request.POST.get('report_date', ''))
            except ValueError:
                report_date = None
            if report_date is not None and job.reports.filter(report_date=report_date).exists():
                messages.error(request, 'A report already exists for this work date. Refresh the page.')
                return _back(request, pk)
            if report_date not in missing_report_dates(job):
                messages.error(request, 'Choose an outstanding work date without a report.')
                return _back(request, pk)
            form = ProgressReportForm(request.POST)
            if not form.is_valid():
                messages.error(request, 'Report not saved: ' + '; '.join(
                    e for errs in form.errors.values() for e in errs))
                return _back(request, pk)
            report = form.save(commit=False)
            report.job, report.author, report.report_date = job, request.user, report_date
            report.save()
    except (OperationalError, IntegrityError) as exc:
        message = _report_write_conflict(exc)
        if not message:
            raise
        messages.error(request, message)
    else:
        messages.success(request, f'Work report for {report_date:%d %b %Y} saved.')
    return _back(request, pk)


@require_POST
@role_required('handyman')
def upload_evidence(request, pk):
    job = _own_job(request, pk)

    if not job.is_open:
        messages.error(request, 'This job is no longer open.')
        return _back(request, pk)

    form = EvidenceForm(
        request.POST,
        request.FILES,
        job=job,
    )

    if form.is_valid():
        ev = form.save(commit=False)
        ev.job = job
        ev.uploaded_by = request.user
        ev.save()

        if ev.report_id:
            messages.success(
                request,
                f'Photo uploaded and linked to the work report '
                f'for {ev.report.report_date:%d/%m/%Y}.'
            )
        else:
            messages.success(
                request,
                'Photo uploaded as general job evidence.'
            )
    else:
        messages.error(
            request,
            'Photo not saved: ' + '; '.join(
                e for errs in form.errors.values() for e in errs
            )
        )

    return _back(request, pk)


@require_POST
@role_required('handyman')
def complete_job(request, pk):
    with transaction.atomic():
        job = get_object_or_404(
            Job.objects.select_for_update(),
            pk=pk,
            handyman=request.user,
        )

        if job.status != Job.IN_PROGRESS:
            messages.error(
                request,
                'Only a job in progress can be completed. Clock in first.'
            )
            return _back(request, pk)

        if pending_absence(job):
            messages.error(request, 'Wait for the administrator to review the unsuccessful visit.')
            return _back(request, pk)
        if active_travel(job):
            messages.error(request, 'Clock in or cancel the travel update before completing the job.')
            return _back(request, pk)

        form = CompletionForm(request.POST, instance=job)

        if not form.is_valid():
            messages.error(
                request,
                '; '.join(
                    e for errs in form.errors.values() for e in errs
                )
            )
            return _back(request, pk)

        open_logs = job.time_logs.filter(
            clocked_out_at__isnull=True
        )

        location_form = None

        if open_logs.exists():
            location_form = LocationForm(request.POST)

            if not location_form.is_valid():
                record_location_issue(job, VisitLocationIssue.COMPLETE, 'invalid')
                messages.error(
                    request,
                    'A valid location is required for the final clock-out. '
                    'Enable location access and try again.'
                )
                return _back(request, pk)
        from payments.models import MaterialPurchaseRequest

        purchases = MaterialPurchaseRequest.objects.filter(
            request_id=job.service_request_id,
            handyman=job.handyman,
        ).select_related('quotation')

        for purchase in purchases:
            quotation = purchase.quotation

            if quotation is None:
                continue

            if not quotation.is_service:
                continue

            if purchase.estimated_cost <= 0:
                continue

            no_purchase = (
                request.POST.get('no_materials_purchased') == '1'
            )

            has_receipts = purchase.receipts.exists()

            if no_purchase and has_receipts:
                messages.error(
                    request,
                    'You cannot declare that no materials were '
                    'purchased when receipts have already been uploaded.'
                )
                return _back(request, pk)

            if not has_receipts and not no_purchase:
                messages.error(
                    request,
                    'Upload the material receipts or confirm '
                    'that no material money was spent.'
                )
                return _back(request, pk)
        completed_at = timezone.now()

        job = form.save(commit=False)
        job.status = Job.COMPLETED
        job.completed_at = completed_at
        job.save()
        somebody_may_be_free()                  # he has one open job less

        if location_form is not None:
            open_logs.update(
                clocked_out_at=completed_at,
                clock_out_latitude=location_form.cleaned_data['latitude'],
                clock_out_longitude=location_form.cleaned_data['longitude'],
                clock_out_accuracy=location_form.cleaned_data['accuracy'],
            )

        if job.service_request_id:
            service_request = job.service_request
            service_request.status = ServiceRequest.STATUS_COMPLETED
            service_request.save(
                update_fields=['status', 'updated_at']
            )

            appointments = Appointment.objects.filter(
                service_request=service_request,
                handyman=job.handyman,
                appointment_type=Appointment.TYPE_SERVICE,
                status=Appointment.STATUS_CONFIRMED,
            )

            for appointment in appointments:
                appointment.status = Appointment.STATUS_COMPLETED
                appointment.save(
                    update_fields=['status', 'updated_at']
                )

                AppointmentEvent.objects.create(
                    appointment=appointment,
                    event_type=AppointmentEvent.COMPLETED,
                    actor=request.user,
                )
        for purchase in purchases:
            if (
                purchase.quotation is None
                or not purchase.quotation.is_service
                or purchase.quotation.status != 'accepted'
                or purchase.estimated_cost <= 0
                or purchase.receipts_done_at
                or getattr(
                    purchase.quotation, 'final_material', None
                ) is not None
            ):
                continue

            purchase.no_materials_purchased = (
                request.POST.get('no_materials_purchased') == '1'
            )

            purchase.receipts_done_at = completed_at

            purchase.save(update_fields=[
                'no_materials_purchased',
                'receipts_done_at',
            ])

        from payments.completion import JobCompletion
        JobCompletion.start(job)
    job_completed.send(sender=Job, job=job)
    messages.success(
        request,
        'Job submitted successfully. Waiting for the customer '
        'to confirm the completed work.'
    )
    return _back(request, pk)


@require_POST
@role_required('handyman')
def payout_stage(request, pk, stage):
    """Waiting for payout -> Finished work (FR-H-6.2, FR-H-6.4)."""
    job = _own_job(request, pk)
    if job.status != Job.COMPLETED:
        messages.error(request, 'The job must be completed first.')
    elif stage == 'waiting' and job.payout_stage == Job.PAYOUT_NONE:
        job.payout_stage = Job.PAYOUT_WAITING
        job.save(update_fields=['payout_stage', 'updated_at'])
        messages.success(request, 'Job marked as waiting for payout.')
    elif stage == 'finished' and job.payout_stage == Job.PAYOUT_WAITING:
        job.payout_stage = Job.PAYOUT_FINISHED
        job.save(update_fields=['payout_stage', 'updated_at'])
        messages.success(request, 'Job marked as finished work.')
    else:
        messages.error(request, 'That step is not available now.')
    return _back(request, pk)


def _back(request, pk, *, next_field='next'):
    """Go back to the page the form came from (`next`), if it is on this site; else the job page."""
    nxt = request.POST.get(next_field, '')
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect('jobs:detail', pk=pk)


@require_POST
@role_required('admin')
def flag_job(request, pk):
    """Flag, or clear the flag on, a suspicious submission (FR-A-6.6)."""
    job = get_object_or_404(Job, pk=pk)
    if is_archived('jobs', job, request.user):
        messages.error(request, 'This job is in your archive. Unarchive it first to change it.')
        return _back(request, pk)
    # A list row says what it wants, so an old page cannot do the opposite (another administrator was first)
    want = request.POST.get('want')
    if want in ('flag', 'clear') and (want == 'clear') != job.is_flagged:
        messages.info(request, f'{job.reference} is already flagged.' if job.is_flagged
                      else f'{job.reference} has no flag any more.')
        return _back(request, pk)
    if want == 'clear':
        from accounts.admin_views import flag_mark
        if request.POST.get('seen', '') != flag_mark(job):
            messages.info(request, f'{job.reference} was flagged again after you opened this page. Read the new reason first.')
            return _back(request, pk)
    if job.is_flagged:
        job.is_flagged, job.flag_reason = False, ''
        job.flagged_by, job.flagged_at = None, None
        messages.success(request, 'Flag removed.')
    else:
        form = FlagForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Give a reason to flag this job.')
            return _back(request, pk)
        job.is_flagged = True
        job.flag_reason = form.cleaned_data['reason']
        job.flagged_by, job.flagged_at = request.user, timezone.now()
        messages.success(request, 'Job flagged.')
    job.save()
    return _back(request, pk)


@role_required(*ALL_ROLES)
def evidence_file(request, pk):
    """Serve a work photo only to people allowed to see the job."""
    ev = get_object_or_404(WorkEvidence.objects.filter(job__in=jobs_for(request.user)), pk=pk)
    return private_file(ev.image)
