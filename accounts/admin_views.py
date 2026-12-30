import os
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.db.models import Exists, OuterRef, Q
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import filesizeformat
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from accounts.paging import filter_rows, paginate
from archive.services import in_lists, is_archived, with_filed_at
from bookings.handymen import job_limit, open_job_counts
from bookings.models import HandymanProfileRequest, ServiceRequest
from complaints.models import Complaint, ComplaintMessage
from dashboard.performance import performance_for
from dashboard.ranking import ranking_label
from dashboard.permissions import role_required
from jobs.models import Job, VisitAttempt, VisitLocationIssue
from jobs.report_warnings import missing_report_dates
from notifications.models import Notification
from payments.models import Invoice, Quotation
from payments.payouts import HandymanPayout
from payments.subscriptions import (ACTIVE, CAN_WORK, CANCELLING, GRACE, LAPSED, NEW, STATE_LABELS,
                                    HandymanSubscription)

User = get_user_model()

@role_required('admin')
def profile(request):
    """Admin Profile: the logged-in administrator. A POST saves the full name and email."""
    u = request.user
    errors = {}
    values = {'full_name': _person_name(u), 'email': u.email}
    if request.method == 'POST':
        full_name = ' '.join(request.POST.get('full_name', '').split())
        email = request.POST.get('email', '').strip().lower()
        values = {'full_name': full_name, 'email': email}
        if not full_name:
            errors['full_name'] = 'Enter your full name.'
        elif len(full_name) > 150:
            errors['full_name'] = 'The full name is too long.'
        if not email:
            errors['email'] = 'Enter your email address.'
        else:
            try:
                validate_email(email)
            except ValidationError:
                errors['email'] = 'Enter a valid email address.'
            else:
                if User.objects.filter(email__iexact=email).exclude(pk=u.pk).exists():
                    errors['email'] = 'That email address is already used by another account.'
        if not errors:
            u.first_name, _, u.last_name = full_name.partition(' ')
            u.email = email
            u.save(update_fields=['first_name', 'last_name', 'email'])
            return redirect(reverse('accounts_admin:profile') + '?saved=1')
    admin = {
        'name': _person_name(u),
        'initials': _initials(u),
        'email': u.email,
        'role': 'Administrator',
        'status': 'Active' if u.is_active else 'Inactive',
    }
    return render(request, 'accounts/admin_profile.html', {
        'admin': admin, 'values': values, 'errors': errors,
        'saved': request.GET.get('saved') == '1'})
# ---------- Manage Users (section 3): real accounts.User and accounts.HandymanProfile data ----------
# Suspend / reactivate / delete are in admin_actions.py and registration verification in
# admin_verification.py. Availability, experience and photo are what the handyman saved on My Profile.

def _profile(u):
    """The handyman's HandymanProfile, or None (customers, or a handyman without one)."""
    try:
        return u.handyman_profile
    except HandymanProfile.DoesNotExist:
        return None


def _account_status(u):
    """Suspended (is_suspended or not is_active) comes first; then a handyman's profile approval."""
    if u.is_suspended or not u.is_active:
        return 'Suspended'
    if u.role == 'handyman':
        profile = _profile(u)
        if profile and profile.status == HandymanProfile.STATUS_PENDING:
            return 'Pending'
        if profile and profile.status == HandymanProfile.STATUS_REJECTED:
            return 'Rejected'
    return 'Active'


def _user_url(u):
    name = 'accounts_admin:handyman_profile' if u.role == 'handyman' else 'accounts_admin:customer_detail'
    return reverse(name, args=[u.pk])

def _action_urls(u):
    """Addresses of the Suspend / Reactivate / Delete actions for the pop-ups."""
    return {
        'suspend_url': reverse('accounts_admin:suspend_user', args=[u.pk]),
        'reactivate_url': reverse('accounts_admin:reactivate_user', args=[u.pk]),
        'delete_url': reverse('accounts_admin:delete_user', args=[u.pk]),
    }

def _local_date(dt):
    return timezone.localtime(dt).strftime('%d %B %Y') if dt else '-'


SEARCH_NOUNS = {'users': 'user', 'jobs': 'job', 'requests': 'service request'}


def _match(qs, text, fields):
    """Every word of the search text must be found in one of the fields ("alex smith" finds Alex Smith)."""
    for word in text.split():
        cond = Q()
        for f in fields:
            cond |= Q(**{f + '__icontains': word})
        qs = qs.filter(cond)
    return qs.distinct()


@role_required('admin')
def search(request):
    """Navbar search: users, jobs and service requests matching ?q= (read only)."""
    q = request.GET.get('q', '').strip()
    groups = []
    if q:
        people = _match(User.objects.filter(role__in=['customer', 'handyman']), q,
                        ['username', 'first_name', 'last_name', 'email', 'phone']).order_by('first_name', 'last_name')
        jobs = _match(Job.objects.select_related('customer', 'handyman'), q,
                      ['reference', 'service_name', 'address', 'customer__first_name', 'customer__last_name',
                       'handyman__first_name', 'handyman__last_name']).order_by('-created_at')
        requests_ = _match(ServiceRequest.objects.select_related('customer'), q,
                           ['reference', 'service_category', 'service_address', 'contact_name',
                            'customer__first_name', 'customer__last_name']).order_by('-created_at')
        # Each group has its own pages (5 per page): ?users_page=, ?jobs_page=, ?requests_page=
        pagers = {key: paginate(request, qs, noun=SEARCH_NOUNS[key], param=f'{key}_page', anchor=key)
                  for key, qs in (('users', people), ('jobs', jobs), ('requests', requests_))}
        groups = [
            {'key': 'users', 'title': 'Users', 'count': pagers['users'].total, 'pager': pagers['users'], 'rows': [{
                'title': _person_name(u), 'sub': f'{u.get_role_display()} · {u.email or u.username}',
                'tag': _account_status(u), 'tone': 'ok' if u.is_active else 'bad', 'url': _user_url(u),
            } for u in pagers['users'].rows]},
            {'key': 'jobs', 'title': 'Jobs', 'count': pagers['jobs'].total, 'pager': pagers['jobs'], 'rows': [{
                'title': f'{j.reference} · {j.service_name}',
                'sub': f'{_person_name(j.customer)} → {_person_name(j.handyman)}',
                'tag': _job_state(j)[1], 'tone': 'info',
                'url': reverse('accounts_admin:work_progress_job', args=[j.pk]),
            } for j in pagers['jobs'].rows]},
            {'key': 'requests', 'title': 'Service requests', 'count': pagers['requests'].total,
             'pager': pagers['requests'], 'rows': [{
                'title': f'{r.reference} · {r.service_category or "Service request"}',
                'sub': _person_name(r.customer), 'tag': r.get_status_display(), 'tone': 'info',
                'url': reverse('bookings:admin_request_detail', args=[r.pk]),
            } for r in pagers['requests'].rows]},
        ]
    page = {'q': q, 'groups': groups, 'total': sum(g['count'] for g in groups)}
    return render(request, 'accounts/admin_search.html', {'page': page})


def _subscription_states():
    """Each handyman's subscription state (payments team): active, awaiting, lapsed, ... Handymen without one are 'new'."""
    waiting = set(Invoice.objects.filter(invoice_type=Invoice.SUBSCRIPTION, status=Invoice.ISSUED)
                  .values_list('subscription_id', flat=True))
    return {s.handyman_id: s.state_with(s.pk in waiting)
            for s in HandymanSubscription.objects.all()}


def _subscription(u):
    """Handyman Profile: the subscription row (state, plan and the last paid day)."""
    sub = HandymanSubscription.objects.filter(handyman=u).first()
    state = sub.state if sub else NEW
    until = f'{sub.expires_on:%d %b %Y}' if sub and sub.expires_on else ''
    plan = (sub.paid_plan or {'name': sub.plan_name})['name'] if sub else ''       # the plan of the period that runs now
    text = {ACTIVE: f'{plan} · until {until}' if sub else '',
            GRACE: f'In grace period until {sub.access_ends_on:%d %b %Y}' if state == GRACE else '',
            CANCELLING: f'Ends {until}', LAPSED: f'Lapsed since {until}'}.get(state, STATE_LABELS[state])
    return {'state': state, 'text': text, 'tone': 'ok' if state in (ACTIVE, CANCELLING) else 'bad' if state == LAPSED else '',
            'url': reverse('payments:subscription_list')}


@role_required('admin')
def users(request):
    """Manage Users: every customer and handyman, newest first."""
    accounts = (User.objects.filter(role__in=['customer', 'handyman'])
                .select_related('handyman_profile').order_by('-date_joined'))
    subs = _subscription_states()
    rows = [{
        'name': _person_name(u), 'initials': _initials(u), 'role': u.get_role_display(),
        'email': u.email, 'status': _account_status(u), 'url': _user_url(u),
        # an approved handyman who cannot take new requests: no paid subscription
        'sub_note': STATE_LABELS[subs.get(u.pk, NEW)] if u.role == 'handyman' and subs.get(u.pk, NEW) not in CAN_WORK else '',
        'role_key': u.role, 'user': u,
    } for u in accounts]
    for r in rows:
        if not r['user'].is_active:
            r['status'] = 'Deleted'                      # its own status in this list, not "Suspended"
        r['status_key'] = r['status'].lower()
    stats = {
        'total': len(rows),
        'customers': sum(1 for u in accounts if u.role == 'customer'),
        'handymen': sum(1 for u in accounts if u.role == 'handyman'),
        'pending': sum(1 for r in rows if r['status'] == 'Pending'),   # handymen waiting for approval
    }
    shown = filter_rows(request, rows, search=('name', 'email'), exact={'role': 'role_key', 'status': 'status_key'})
    pager = paginate(request, shown, noun='account')
    from .admin_user_actions import row_actions          # Suspend / Reactivate / Delete (section 6.12)
    for r in pager.rows:
        r['actions'] = row_actions(r['user'], r['url'])
    return render(request, 'accounts/admin_users.html', {'page': {'stats': stats, 'users': pager.rows}, 'pager': pager,
                                                         'any_rows': bool(rows)})


@role_required('admin')
def customer_detail(request, pk):
    """Customer Details: account, contact and service requests (bookings.ServiceRequest)."""
    u = get_object_or_404(User, pk=pk, role='customer')
    reqs = list(ServiceRequest.objects.filter(customer=u).order_by('-created_at'))
    done, cancelled = ServiceRequest.STATUS_COMPLETED, ServiceRequest.STATUS_CANCELLED
    customer = {
                **_action_urls(u),
        'kind': 'customer', 'name': _person_name(u), 'initials': _initials(u),
        'id': f'USR-{u.pk:04d}', 'registered': _local_date(u.date_joined),
        'email': u.email or '-', 'phone': u.phone or '-',
        # The user's address; if empty, the address of the latest service request
        'address': u.address or (reqs[0].service_address if reqs else '-'),
        'status': _account_status(u),
        'counts': {
            'submitted': len(reqs),
            'completed': Job.objects.filter(customer=u, status=Job.COMPLETED).count(),
            'pending': sum(1 for r in reqs if r.status not in (done, cancelled)),
            'cancelled': sum(1 for r in reqs if r.status == cancelled),
        },
        'requests': [{
            'id': r.reference, 'title': r.service_category, 'status': r.get_status_display(),
            'url': reverse('bookings:admin_request_detail', args=[r.pk]),   # Service Request Details
            'state': 'done' if r.status == done else 'cancel' if r.status == cancelled else 'wait',
        } for r in reqs],
    }
    pager = paginate(request, customer['requests'], noun='request', param='requests_page', anchor='requests')
    customer['requests'] = pager.rows
    return render(request, 'accounts/admin_customer_detail.html', {'customer': customer, 'requests_pager': pager})


def _approved_values(u, kind):
    """Current skills or services: the handyman's approved add / modify / remove requests, oldest first."""
    values = []
    for r in (HandymanProfileRequest.objects
              .filter(handyman=u, request_type=kind, status=HandymanProfileRequest.STATUS_APPROVED)
              .order_by('reviewed_at', 'submitted_at')):
        if r.action == HandymanProfileRequest.ACTION_ADD:
            values.append(r.requested_value)
        elif r.action == HandymanProfileRequest.ACTION_MODIFY:
            values = [r.requested_value if v == r.current_value else v for v in values]
        else:
            values = [v for v in values if v != r.current_value]
    return values


@role_required('admin')
def handyman_profile(request, pk):
    """Handyman Profile: account, jobs, and the skills, services and areas of the HandymanProfile."""
    u = get_object_or_404(User.objects.select_related('region'), pk=pk, role='handyman')
    jobs = list(Job.objects.filter(handyman=u).select_related('customer').prefetch_related('time_logs'))
    latest = jobs[0] if jobs else None          # newest first
    profile = _profile(u)
    if profile:
        skills = [s.name for s in profile.skills.order_by('name')]
        services = [s.name for s in profile.services.order_by('name')]
        areas = ', '.join(a.name for a in profile.service_areas.order_by('name'))
        verified = profile.status == HandymanProfile.STATUS_ACTIVE   # approved by an administrator
    else:
        # No profile yet (older accounts): fall back to the approved profile change requests
        skills = _approved_values(u, HandymanProfileRequest.TYPE_SKILL)
        services = _approved_values(u, HandymanProfileRequest.TYPE_SERVICE)
        areas, verified = '', None
    handyman = {
                'pk': u.pk,
                **_action_urls(u),
        'kind': 'handyman', 'name': _person_name(u), 'initials': _initials(u),
        'id': f'USR-{u.pk:04d}', 'verified': verified,
        'status': _account_status(u), 'email': u.email or '-', 'phone': u.phone or '-',
        'areas': areas or (u.region.name if u.region else 'Not recorded'),
        'availability': profile.get_availability_display() if profile else 'Not recorded',
        'experience': (f'{profile.years_experience} year{"" if profile.years_experience == 1 else "s"}'
                       if profile and profile.years_experience is not None else 'Not given'),
        'about': profile.bio if profile else '',
        'photo': profile.photo_url if profile else '',
        'registered': _local_date(u.date_joined),
        'subscription': _subscription(u),
        'completed': sum(1 for j in jobs if j.status == Job.COMPLETED),
        'assigned': sum(1 for j in jobs if j.is_open),
        'open_jobs': open_job_counts().get(u.pk, 0), 'job_limit': job_limit(),
        'paused': profile if profile and profile.is_paused else None,
        'performance': performance_for(u, request.GET.get('period', 'week')), 'ranking': ranking_label(),
        'skills': skills,
        'services': services,
        'reports_url': reverse('accounts_admin:work_progress_reports', args=[latest.pk]) if latest else '',
        # Job history pop-up: every job, newest first, 5 per page; each opens its Job Progress page
        'history': [{
            'ref': j.reference, 'service': j.service_name, 'customer': _person_name(j.customer),
            'status': j.status, 'status_label': j.get_status_display(),
            'date': timezone.localtime(j.completed_at or j.scheduled_start or j.created_at).strftime('%d %b %Y'),
            'time': j.time_taken_label if j.status == Job.COMPLETED or j.finished_visits else '-',
            'url': reverse('accounts_admin:work_progress_job', args=[j.pk]),
        } for j in jobs],
    }
    pagers = {
        'skills_pager': paginate(request, handyman['skills'], noun='skill', param='skills_page', anchor='skills'),
        'services_pager': paginate(request, handyman['services'], noun='service', param='services_page',
                                   anchor='services'),
        'history_pager': paginate(request, handyman['history'], noun='job', order='Newest first',
                                  param='history_page', anchor='history'),
    }
    handyman['skills'] = pagers['skills_pager'].rows
    handyman['services'] = pagers['services_pager'].rows
    handyman['history'] = pagers['history_pager'].rows
    return render(request, 'accounts/admin_handyman_profile.html', {'handyman': handyman, **pagers})

@role_required('admin')
def notifications(request):
    """Display real notifications for the administrator."""

    notifications_list = Notification.objects.filter(
        recipient=request.user
    ).order_by('-created_at')

    unread_count = notifications_list.filter(
        is_read=False
    ).count()

    # The filter buttons (?show=): all, unread, read or one kind; counts for every button
    kinds = [
        'service_request',
        'quotation',
        'job',
        'complaint',
        'ticket',
        'feedback',
    ]
    total = notifications_list.count()
    counts = {'all': total, 'unread': unread_count, 'read': total - unread_count}
    for kind in kinds:
        counts[kind] = notifications_list.filter(notification_type=kind).count()
    show = request.GET.get('show', 'all')
    shown = {'unread': notifications_list.filter(is_read=False),
             'read': notifications_list.filter(is_read=True)}.get(show)
    if shown is None:
        shown = notifications_list.filter(notification_type=show) if show in kinds else notifications_list
    pager = paginate(request, shown, noun='notification', order='Newest first')

    return render(
        request,
        'notifications/admin_notifications.html',
        {
            'notifications': pager.rows,
            'unread_count': unread_count,
            'counts': counts,
            'show': show if show in counts else 'all',
            'pager': pager,
        }
    )
# ---------- Monitor Work Progress (section 5): real data from the jobs app ----------
# Admin-only views over jobs.Job, TimeLog, ProgressReport and WorkEvidence.
# Flagging posts to the jobs app's own view (jobs:flag) with a `next` field,
# so the admin comes back to the same Work Evidence page.

def _job_state(job):
    if job.status == Job.ON_HOLD:
        return 'on_hold', 'On Hold'

    if job.is_delayed:
        return 'delayed', 'Delayed'

    return job.status, job.get_status_display()


def _job_percent(job, latest):
    """Latest report's percent complete; a completed job shows 100%."""
    if job.status == Job.COMPLETED:
        return 100
    return latest.percent_complete if latest else 0


def _photos_by_report(job):
    """Group work evidence by its explicitly linked progress report."""
    photos = {}

    for evidence in job.evidence.all():
        photos.setdefault(evidence.report_id, []).append(evidence)

    return photos


def _get_job(pk):
    return get_object_or_404(
        Job.objects.select_related('customer', 'handyman', 'service_request', 'flagged_by')
        .prefetch_related(
            'reports__author',
            'time_logs',
            'evidence__report',
        ), pk=pk)


@role_required('admin')
def work_progress(request):
    """Keep pending visit reviews visible even if a booking was cancelled or archived."""
    from django.db.models import Prefetch
    from jobs.distance_checks import distance_policy, distance_warning_count

    policy = distance_policy()
    jobs = (with_filed_at(Job.objects.all(), 'jobs', request.user, 'admin')
            .select_related('customer', 'handyman', 'service_request').prefetch_related('reports', 'time_logs')
            .select_related('completion', 'payout')
            .annotate(has_visit_review=Exists(VisitAttempt.objects.filter(
                job_id=OuterRef('pk'), status=VisitAttempt.ABSENT, reviewed_at__isnull=True)),
                has_location_warning=Exists(VisitLocationIssue.objects.filter(job_id=OuterRef('pk'))))
            .filter(Q(has_visit_review=True)
                    | (Q(filed_at__isnull=True) & ~Q(status=Job.CANCELLED)))
            .select_related('address_location')
            .prefetch_related('time_logs', Prefetch('visit_attempts',
                queryset=VisitAttempt.objects.filter(status=VisitAttempt.ABSENT, reported_at__isnull=False),
                to_attr='distance_attempts')))
    rows = []
    now = timezone.now()
    for j in jobs:
        status, label = _job_state(j)
        latest = next(iter(j.reports.all()), None)
        missing_dates = missing_report_dates(j, now=now)
        rows.append({
            'record': j, 'reference': j.reference, 'service': j.service_name,
            'customer': _person_name(j.customer), 'handyman': _person_name(j.handyman),
            'percent': _job_percent(j, latest), 'due': j.due_date,
            'status': status, 'status_label': label, 'is_flagged': j.is_flagged,
            'has_visit_review': j.has_visit_review, 'has_location_warning': j.has_location_warning,
            'missing_report_count': len(missing_dates),
            'report_status': 'missing' if missing_dates else 'current',
            'visit_review_archived': j.has_visit_review and j.filed_at is not None,
            'distance_warning_count': distance_warning_count(j, j.time_logs.all(), j.distance_attempts, policy),
            'url': reverse('accounts_admin:work_progress_job', args=[j.pk]),
        })
    services = sorted({r['service'] for r in rows})
    shown = filter_rows(request, rows, search=('reference', 'customer', 'handyman'),
                        exact={'service': 'service', 'status': 'status', 'report_status': 'report_status'})
    pager = paginate(request, shown, noun='assigned job')
    for r in pager.rows:
        r['actions'] = _flag_action(r)                      # Flag / Remove flag
    return render(request, 'jobs/admin_work_progress.html', {'page': {'services': services, 'jobs': pager.rows},
                                                             'pager': pager, 'any_rows': bool(rows)})

def flag_mark(job):
    """Which flag this is (when it was set), so an old page cannot remove a newer one."""
    return f'{job.flagged_at.timestamp():.6f}' if job.flagged_at else ''


def _flag_action(row):
    """Flag a job, or remove its flag, from its row (jobs:flag). Not for a job in the archive: it is read only."""
    job = row['record']
    if job.filed_at is not None:
        return []
    url = reverse('jobs:flag', args=[job.pk])
    if job.is_flagged:
        return [{'label': 'Unflag', 'tone': 'ok', 'url': url, 'fields': f'want=clear&seen={flag_mark(job)}',
                 'title': f'Remove the flag on {job.reference}?', 'confirm': 'Remove flag',
                 'notes': [f'Flagged because: {job.flag_reason}'], 'text': 'The flag and its reason are deleted.'}]
    return [{'label': 'Flag', 'tone': 'warn', 'url': url, 'fields': 'want=flag', 'title': f'Flag {job.reference}?',
             'confirm': 'Flag job', 'reason': 'required', 'reason_label': 'What looks wrong?', 'reason_max': 1000,
             'text': 'Only administrators see the flag. The job itself does not change.'}]


def _format_work_duration(duration):
    """Format a working duration as hours and minutes."""
    if duration is None:
        return 'In progress'

    total_minutes = int(duration.total_seconds() // 60)
    hours, minutes = divmod(total_minutes, 60)

    return f'{hours}h {minutes:02d}m'

@role_required('admin')
def job_progress(request, pk):
    """Monitor Work Progress - Job Progress Details."""
    j = _get_job(pk)

    if request.method == 'POST':
        from django.contrib import messages
        from django.core.exceptions import ValidationError
        from django.shortcuts import redirect
        from payments.quotations import resolve_declined_materials

        if request.POST.get('action') == 'resolve_material_hold':
            try:
                resolve_declined_materials(
                    request.user,
                    j,
                    request.POST.get('resolution_note', ''),
                )
                messages.success(
                    request,
                    'Material hold resolved. Work may resume.',
                )
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))

        return redirect(
            'accounts_admin:work_progress_job',
            pk=j.pk,
        )

    status, label = _job_state(j)
    reports = list(j.reports.all())            # newest first
    latest = reports[0] if reports else None
    from jobs.visits import visit_context
    visit_data = visit_context(j)
    journeys = {a.time_log_id: a for a in visit_data['visit_attempts'] if a.time_log_id}
    logs = sorted(j.time_logs.all(), key=lambda t: t.arrived_at)
    started = logs[0].arrived_at if logs else None
    from jobs.distance_checks import (
        absence_assessment, confirmation_token, confirmed_location, distance_policy,
        reference_coordinates, time_log_assessments,
    )
    from jobs.forms import JobAddressLocationForm

    policy = distance_policy()
    location = confirmed_location(j)
    reference = reference_coordinates(j)
    archived = is_archived('jobs', j, request.user)
    address_form = None
    if not archived and j.address.strip():
        initial = {'address_snapshot': j.address, 'confirmation_token': confirmation_token(j)}
        if location:
            initial.update(latitude=location.latitude, longitude=location.longitude)
        address_form = JobAddressLocationForm(initial=initial)
    for attempt in visit_data['visit_exceptions']:
        attempt.distance_assessment = absence_assessment(attempt, reference, policy)

    visits = []
    total_duration = timedelta()

    for number, log in enumerate(logs, start=1):
        duration = log.duration

        if duration is not None:
            total_duration += duration

        clock_in_distance, clock_out_distance = time_log_assessments(log, reference, policy)
        visits.append({
            'clock_in_distance': clock_in_distance, 'clock_out_distance': clock_out_distance,
            'number': number,
            'departed_at': journeys[log.pk].departed_at if log.pk in journeys else None,
            'arrived_at': log.arrived_at,
            'clocked_out_at': log.clocked_out_at,

            'clock_in_latitude': log.clock_in_latitude,
            'clock_in_longitude': log.clock_in_longitude,
            'clock_in_accuracy': log.clock_in_accuracy,

            'clock_out_latitude': log.clock_out_latitude,
            'clock_out_longitude': log.clock_out_longitude,
            'clock_out_accuracy': log.clock_out_accuracy,

            'has_clock_in_location': (
                log.clock_in_latitude is not None
                and log.clock_in_longitude is not None
            ),

            'has_clock_out_location': (
                log.clock_out_latitude is not None
                and log.clock_out_longitude is not None
            ),

            'duration': _format_work_duration(duration),
            'is_active': log.clocked_out_at is None,
        })
    handyman, customer = _person_name(j.handyman), _person_name(j.customer)

    timeline = [{'kind': 'assigned', 'title': 'Assigned to handyman', 'when': j.created_at,
                 'text': f'{handyman} assigned to the {j.service_name.lower()} job for {customer}.'}]
    if started:
        timeline.append({'kind': 'started', 'title': 'Work started', 'when': started,
                         'text': f'{handyman} arrived on site.'})
    for r in reversed(reports):                # oldest first
        timeline.append({'kind': 'report', 'title': f'Daily report for {r.report_date:%d %b %Y} · {r.percent_complete}%',
                         'when': r.updated_at, 'text': r.details})
    overdue = ''
    if j.is_delayed:
        days = (timezone.localdate() - j.due_date).days
        overdue = f'{days} day{"s" if days != 1 else ""} overdue'
        missed = timezone.make_aware(datetime.combine(j.due_date + timedelta(days=1), time.min))
        timeline.append({'kind': 'delay', 'title': 'Due date missed', 'when': missed,
                         'text': f'Expected completion was {j.due_date:%d %b %Y}. The job is still open.'})
    if j.completed_at:
        timeline.append({'kind': 'started', 'title': 'Job completed', 'when': j.completed_at,
                         'text': j.completion_notes or f'{handyman} marked the job as completed.'})
    if j.is_flagged and j.flagged_at:
        timeline.append({'kind': 'delay', 'title': 'Flagged for review', 'when': j.flagged_at,
                         'text': j.flag_reason})
    timeline.sort(key=lambda e: e['when'])
    # Only 4 events fit on one screen: the assignment and the latest 3 (all reports are on Daily Work Reports).
    if len(timeline) > 4:
        timeline = timeline[:1] + timeline[-3:]
    additional_materials = []

    if j.service_request_id:
        additional_materials = list(
            Quotation.objects.filter(
                request_id=j.service_request_id,
                labour_estimate__handyman=j.handyman,
                quotation_type=Quotation.EXTRA,
                on_site=True,
            )
            .prefetch_related('on_site_evidence', 'lines')
            .order_by('-pk')
        )

    job = {
        'reference': j.reference, 'title': j.description.splitlines()[0][:80] if j.description else j.service_name,
        'handyman': handyman, 'customer': customer, 'started': started, 'due': j.due_date,
        'service': j.service_name,
        'request_ref': j.service_request.reference if j.service_request else '',
        'scheduled': j.scheduled_start,
        'status': status, 'status_label': label, 'percent': _job_percent(j, latest),
        'overdue': overdue, 'latest_note': latest.details if latest else '',
        'missing_report_dates': missing_report_dates(j, logs=logs, reports=reports),
        'last_report': max((r.updated_at for r in reports), default=None),
        'is_flagged': j.is_flagged, 'flag_reason': j.flag_reason, 'timeline': timeline,
        'reports_url': reverse('accounts_admin:work_progress_reports', args=[j.pk]),
        # ?from=job so the Evidence page's back link returns here
        'evidence_url': reverse('accounts_admin:work_progress_evidence', args=[j.pk]) + '?from=job',
        'payout': _payout_step(j),
        'visits': visits,
        'visit_count': len(visits),
        'additional_materials': additional_materials,
        'completed_visit_count': sum(
            1 for visit in visits if not visit['is_active']
        ),
        'total_work_duration': _format_work_duration(total_duration),
        'has_active_visit': any(
            visit['is_active'] for visit in visits
        ),
        'pk': j.pk,
        'on_hold': j.status == Job.ON_HOLD,
        'hold_reason': j.hold_reason,
        'waiting_on': j.waiting_on,
        'can_resolve_material_hold': (
            j.status == Job.ON_HOLD
            and j.waiting_on == 'admin_decision'
        ),
    }
    return render(request, 'jobs/admin_job_progress.html', {
        'job': job, 'record': j, **visit_data, 'location_issues': j.location_issues.all(),
        'visit_review_archived': archived,
        'address_location': location, 'address_location_form': address_form,
        'address_location_stale': not location and getattr(j, 'address_location', None) is not None,
        'distance_policy': policy,
    })


def _payout_step(j):
    """Completed job: the next step, paying the handyman (payments team's payouts). None before completion."""
    if j.status != Job.COMPLETED:
        return None
    payout = HandymanPayout.objects.filter(job=j).first()
    if payout:
        return {'state': payout.status, 'title': f'Payout {payout.number} · MUR {payout.amount:,.2f}',
                'text': payout.get_status_display(), 'label': 'View Payout',
                'url': reverse('payments:payout_detail', args=[payout.pk])}
    _invoice, blocker = HandymanPayout.blocker(j)
    if blocker:   # usually: the customer's job invoice is not paid yet
        return {'state': 'waiting', 'title': 'Handyman payout', 'text': blocker, 'label': '', 'url': ''}
    return {'state': 'ready', 'title': 'Ready to pay the handyman', 'text': "The customer's payment is cleared.",
            'label': 'Record Payout', 'url': reverse('payments:payout_record', args=[j.pk])}


@role_required('admin')
def daily_reports(request, pk):
    """Monitor Work Progress - Daily Work Reports for one job."""
    j = _get_job(pk)
    photos = _photos_by_report(j)

    reports = [{
        'report_date': r.report_date,
        'updated_at': r.updated_at,
        'handyman': _person_name(r.author),
        'details': r.details,
        'percent': r.percent_complete,
        'photos': len(photos.get(r.pk, [])),
        'url': reverse(
            'accounts_admin:work_progress_report_evidence',
            args=[j.pk, r.pk]
        ),
    } for r in j.reports.all()]

    page = {
        'reference': j.reference,
        'service': j.service_name,
        'customer': _person_name(j.customer),
        'job_url': reverse(
            'accounts_admin:work_progress_job',
            args=[j.pk]
        ),
        'handymen': sorted({r['handyman'] for r in reports}),
    }
    pager = paginate(request, filter_rows(request, reports, exact={'handyman': 'handyman'}), noun='report')
    page['reports'] = pager.rows

    return render(
        request,
        'jobs/admin_daily_reports.html',
        {'page': page, 'pager': pager, 'any_rows': bool(reports)}
    )


@role_required('admin')
def work_evidence(request, pk, report_pk=None):
    """Monitor Work Progress - Work Evidence & Completion Notes."""

    """Display report-specific evidence or all evidence for a job."""
    j = _get_job(pk)
    reports = list(j.reports.all())

    if report_pk is not None:
        report = next(
            (r for r in reports if r.pk == report_pk),
            None
        )

        if report is None:
            raise Http404('No such report for this job.')

        photos = _photos_by_report(j).get(report.pk, [])
    else:
        report = None
        photos = list(j.evidence.all())
    status, label = _job_state(j)
    here = request.get_full_path()
    from_job = request.GET.get('from') == 'job'
    page = {
        'reference': j.reference,
        'title': j.description.splitlines()[0][:80] if j.description else j.service_name,
        'reports_url': reverse('accounts_admin:work_progress_reports', args=[j.pk]),
        'job_url': reverse('accounts_admin:work_progress_job', args=[j.pk]),
        'back_url': reverse('accounts_admin:work_progress_job' if from_job else 'accounts_admin:work_progress_reports', args=[j.pk]),
        'back_label': 'Job Progress Details' if from_job else 'Daily Work Reports',
        'report_date': report.report_date if report else None,
        'updated_at': report.updated_at if report else None,
        'handyman': _person_name(report.author if report else j.handyman),
        'status': status, 'status_label': label,
        'photos': [{
            'caption': e.caption,
            'filename': os.path.basename(e.image.name),
            'url': reverse('jobs:evidence_file', args=[e.pk]),
            'report_date': e.report.report_date if e.report_id else None,
            'uploaded_at': e.uploaded_at,
        } for e in photos],
        'notes': j.completion_notes or (report.details if report else ''),
        'notes_title': 'Completion notes' if j.completion_notes or not report else 'Report notes',
        'is_flagged': j.is_flagged, 'flag_reason': j.flag_reason,
        'flag_url': reverse('jobs:flag', args=[j.pk]), 'next_url': here,
    }
    pager = paginate(request, page['photos'], noun='photo', param='photos_page', anchor='photos')
    page['photos'] = pager.rows
    return render(request, 'jobs/admin_work_evidence.html', {'page': page, 'pager': pager})

# ---------- Complaints (section 12): real data from the complaints app ----------
# The pages post to the complaints app's own views (complaints:enquiry and
# complaints:resolution) with a `next` field, so the admin comes back to the same page.

def _person_name(user):
    return (user.get_full_name() or user.username) if user else 'Unknown'


def _initials(user):
    if not user:
        return '?'
    parts = (user.get_full_name() or user.username).split()
    return ''.join(p[0] for p in parts[:2]).upper()


def _complaint_people(c):
    """The customer and the handyman on a complaint (either one may have filed it)."""
    people = [u for u in (c.submitted_by, c.against) if u]
    customer = next((u for u in people if u.role == 'customer'), None)
    handyman = next((u for u in people if u.role == 'handyman'), None)
    return customer, handyman


def _thread(c, person):
    """Messages between the administrator and one person: enquiries to them and their replies."""
    if not person:
        return []
    return [m for m in c.messages.all() if m.recipient_id == person.pk or m.author_id == person.pk]


def _case_page(c):
    """Everything the case, chat and resolve pages need about one complaint."""
    customer, handyman = _complaint_people(c)
    customer_msgs, handyman_msgs = _thread(c, customer), _thread(c, handyman)
    labels = dict(Complaint.STATUS_CHOICES)
    activity = [{'title': log.note or f'Moved to {labels.get(log.to_status, log.to_status).lower()}',
                 'at': log.created_at, 'done': True} for log in c.log.all()]
    evidence = []
    for e in c.evidence.all():
        try:
            size = filesizeformat(e.file.size)
        except (OSError, ValueError):
            size = ''
        evidence.append({'name': os.path.basename(e.file.name), 'size': size,
                         'url': reverse('complaints:evidence_file', args=[e.pk])})
    return {
        'pk': c.pk, 'reference': c.reference, 'subject': c.subject, 'description': c.description,
        'status': c.status, 'status_label': c.get_status_display(), 'is_resolved': c.is_resolved,
        'created_at': c.created_at, 'job': c.job.reference,
        'filed_by': _person_name(c.submitted_by), 'against': _person_name(c.against),
        'customer_name': _person_name(customer), 'handyman_name': _person_name(handyman),
        'customer': customer, 'handyman': handyman, 'evidence': evidence,
        'customer_msgs': len(customer_msgs), 'handyman_msgs': len(handyman_msgs),
        'customer_thread': customer_msgs, 'handyman_thread': handyman_msgs,
        'activity': activity,
        'outcome': c.outcome, 'resolved_by': _person_name(c.resolved_by), 'resolved_at': c.resolved_at,
        'category_label': c.get_category_display(), 'incident_date': c.incident_date,
        'preferred_outcome_label': c.get_preferred_outcome_display() or 'Not given',
        'internal_notes': c.internal_notes,
        'notes_url': reverse('complaints:internal_note', args=[c.pk]),
        'queue_url': reverse('accounts_admin:complaints'),
        'case_url': reverse('accounts_admin:complaint_case', args=[c.pk]),
        'customer_url': reverse('accounts_admin:complaint_customer', args=[c.pk]),
        'handyman_url': reverse('accounts_admin:complaint_handyman', args=[c.pk]),
        'resolve_url': reverse('accounts_admin:complaint_resolve', args=[c.pk]),
        'status_url': reverse('complaints:resolution', args=[c.pk]),
        'enquiry_url': reverse('complaints:enquiry', args=[c.pk]),
        'resolution_url': reverse('complaints:resolution', args=[c.pk]),
    }


def _get_complaint(pk):
    return get_object_or_404(
        Complaint.objects.select_related('submitted_by', 'against', 'job', 'resolved_by')
        .prefetch_related('messages__author', 'log', 'evidence'), pk=pk)


@role_required('admin')
def complaint_queue(request):
    """Complaints - Complaint Queue (all complaints, newest first)."""
    rows = [{
        'record': c, 'reference': c.reference, 'subject': c.subject, 'filed_by': _person_name(c.submitted_by),
        'role': c.submitted_by.role, 'role_label': c.submitted_by.get_role_display(),
        'job': c.job.reference, 'created_at': c.created_at,
        'status': c.status, 'status_label': c.get_status_display(),
        'url': reverse('accounts_admin:complaint_case', args=[c.pk]),
    } for c in in_lists(Complaint.objects.select_related('submitted_by', 'job'), 'complaints', request.user)]
    stats = {'total': len(rows)}
    for key in (Complaint.PENDING, Complaint.IN_PROGRESS, Complaint.RESOLVED):
        stats[key] = sum(1 for r in rows if r['status'] == key)
    shown = filter_rows(request, rows, search=('reference', 'subject', 'filed_by', 'job'),
                        exact={'status': 'status', 'by': 'role'})
    start, end = request.GET.get('from', ''), request.GET.get('to', '')       # YYYY-MM-DD from the date boxes
    shown = [r for r in shown if (not start or f"{timezone.localdate(r['created_at'])}" >= start)
             and (not end or f"{timezone.localdate(r['created_at'])}" <= end)]
    pager = paginate(request, shown, noun='complaint', order='Newest first')
    return render(request, 'complaints/admin_complaint_queue.html', {'page': {'stats': stats, 'complaints': pager.rows},
                                                                    'pager': pager, 'any_rows': bool(rows)})


@role_required('admin')
def complaint_case(request, pk):
    """Complaints - Case Overview (also shows a resolved case)."""
    c = _get_complaint(pk)
    return render(request, 'complaints/admin_complaint_case.html', {'page': _case_page(c), 'record': c})


@role_required('admin')
def complaint_conversation(request, pk, who):
    """Complaints - private conversation with the customer or the handyman."""
    page = _case_page(_get_complaint(pk))
    person = page[who]
    if person is None:
        raise Http404('This complaint has no ' + who + '.')
    other = 'handyman' if who == 'customer' else 'customer'
    page.update({
        'who': who.capitalize(), 'other_label': other.capitalize(), 'other_url': page[other + '_url'],
        'person': {'name': _person_name(person), 'first_name': person.first_name or person.username,
                   'initials': _initials(person), 'email': person.email},
        'recipient_id': person.pk,
        'messages': [{'author': _person_name(m.author), 'from_admin': m.kind == ComplaintMessage.ENQUIRY,
                      'at': m.created_at, 'body': m.body} for m in page[who + '_thread']],
        'next_url': page[who + '_url'],
    })
    return render(request, 'complaints/admin_complaint_conversation.html', {'page': page})


@role_required('admin')
def complaint_resolve(request, pk):
    """Complaints - Resolve case (a resolved case goes back to its overview)."""
    c = _get_complaint(pk)
    if c.is_resolved:
        return redirect('accounts_admin:complaint_case', pk=c.pk)
    page = _case_page(c)
    customer, handyman = page['customer'], page['handyman']
    page['checks'] = {
        'customer_replied': any(m.author_id == getattr(customer, 'pk', None) for m in page['customer_thread']),
        'handyman_replied': any(m.author_id == getattr(handyman, 'pk', None) for m in page['handyman_thread']),
        'has_evidence': bool(page['evidence']),
    }
    return render(request, 'complaints/admin_complaint_resolve.html', {'page': page})