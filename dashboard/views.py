import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from zoneinfo import ZoneInfo
from django.utils import timezone
from notifications.models import Notification
from archive.services import in_archive, in_lists
from accounts.paging import paginate as admin_paginate   # the handyman pages use .pagination.paginate
from .permissions import role_required
from .pagination import HANDYMAN_PAGE_SIZE, paginate, paginate_work, paginate_complaints
from .services import (
    get_admin_dashboard_stats,
    get_recent_activities,
    get_admin_pending_tasks,
    get_admin_payment_details,
)

logger = logging.getLogger(__name__)


def _handyman_page(name, template):
    @role_required('handyman')
    def view(request):
        return render(request, template)
    view.__name__ = name
    return view


@role_required('handyman')
def report_customer(request):
    from complaints.forms import ComplaintForm, ReplyForm
    from complaints.views import complaints_for, _visible_messages
    from jobs.views import jobs_for
    from django.shortcuts import get_object_or_404

    jobs = jobs_for(request.user)
    complaints = complaints_for(request.user).order_by('-created_at', '-pk')

    initial = {}
    job_id = request.GET.get('job', '')

    if job_id.isdigit() and jobs.filter(pk=int(job_id)).exists():
        initial['job'] = int(job_id)

    form = ComplaintForm(
        user=request.user,
        jobs=jobs,
        initial=initial,
    )

    selected = None
    complaint_id = request.GET.get('complaint', '')

    if complaint_id:
        if not complaint_id.isdigit():
            from django.http import Http404
            raise Http404

        selected = get_object_or_404(
            complaints,
            pk=int(complaint_id),
        )
    else:
        selected = in_lists(complaints.filter(
            submitted_by=request.user
        ), 'complaints', request.user).first()

    # Archived complaints are on the Archive page; one opened from a link is still shown here
    shown = in_lists(complaints, 'complaints', request.user).values('pk')
    complaints = complaints.filter(Q(pk__in=shown) | Q(pk=selected.pk if selected else None))

    context = {
        'jobs': jobs,
        'form': form,
        'selected_complaint': selected,
    }
    context.update(
        paginate_complaints(request, complaints, selected)
    )
    if selected:
        context.update({
            'thread': _visible_messages(
                selected, request.user, 'handyman'
            ),
            'case_log': selected.log.select_related('actor'),
            'case_evidence': selected.evidence.filter(
                uploaded_by=request.user
            ),
        })

        if not selected.is_resolved:
            context['reply_form'] = ReplyForm()

    return render(
        request,
        'dashboard/handyman_report_customer.html',
        context,
    )


# ------------------------------------------------------------------ handyman work pages (real data)
# These pages only read. Every button posts to the existing endpoints (bookings.handyman_respond,
# jobs.clock_in / clock_out / report / evidence / complete / payout, payments estimate / material /
# receipt pages) with ?next= or a hidden `next`, so the handyman comes back to the same page.

def _missing_report_todos(handyman, works):
    """Offer one task per job with actionable missing dates, using the report rules."""
    from django.db.models import Exists, OuterRef, Prefetch
    from jobs.models import Job, ProgressReport, TimeLog
    from jobs.report_warnings import missing_report_dates

    # Limit the bulk read to jobs in this handyman's work list, with recorded
    # visits and reporting still open. Exclude archived jobs before loading logs.
    # The shared missing_report_dates() also checks completed-job finalisation.
    jobs = in_lists(
        Job.objects.filter(handyman=handyman, pk__in=[w.job.pk for w in works if w.job])
        .filter(Q(status__in=Job.OPEN_STATUSES) |
                Q(status=Job.COMPLETED, completion__isnull=False,
                  completion__reviewed_at__isnull=True, payout__isnull=True))
        .filter(Exists(TimeLog.objects.filter(job_id=OuterRef('pk')))),
        'jobs', handyman,
    ).select_related('completion', 'payout').prefetch_related(
        Prefetch('time_logs', queryset=TimeLog.objects.only('job_id', 'arrived_at', 'clocked_out_at')),
        Prefetch('reports', queryset=ProgressReport.objects.only('job_id', 'report_date')),
    )
    now = timezone.now()
    tasks = []
    for job in jobs:
        dates = missing_report_dates(job, now=now)
        if not dates:
            continue
        if job.status == Job.COMPLETED:
            url = reverse('dashboard:job_completed') + f'?job=j{job.pk}'
        elif job.status in (Job.IN_PROGRESS, Job.ON_HOLD):
            url = reverse('dashboard:job_in_progress') + f'?job=j{job.pk}'
        else:
            # A recorded work date on an assigned job can be reported on the
            # job detail page, which also uses the shared missing-report form.
            url = reverse('jobs:detail', args=[job.pk])
        count = len(dates)
        title = 'Submit missing daily report' if count == 1 else 'Submit missing daily reports'
        detail = f'{job.reference} · {count} outstanding work date{"s" if count != 1 else ""}'
        tasks.append((dates[0], job.pk, (title, detail, f'{url}#missing-report-heading-{job.pk}')))
    return [task for _, _, task in sorted(tasks)]


def _taking_jobs(user):
    """Whether this handyman is offered to customers now: the job limit, his open jobs, and his own pause."""
    from accounts.models import HandymanProfile
    from bookings.handymen import job_limit, open_job_counts
    limit, open_jobs = job_limit(), open_job_counts().get(user.pk, 0)
    profile = HandymanProfile.objects.filter(user=user).first()
    return {'job_limit': limit, 'open_jobs': open_jobs, 'at_limit': bool(limit) and open_jobs >= limit,
            'paused': profile if profile and profile.is_paused else None}


@role_required('handyman')
def handyman_dashboard(request):
    from bookings.models import ServiceRequestAssignment
    from jobs.models import Job, VisitAttempt
    from payments.payouts import handyman_earnings
    from .handyman_work import work_for
    from .performance import performance_for

    works = work_for(request.user)
    new_requests = (ServiceRequestAssignment.objects
                    .filter(handyman=request.user, status=ServiceRequestAssignment.STATUS_SENT)
                    .select_related('service_request').order_by('-sent_at', '-pk'))
    today = timezone.localdate()
    active = [w for w in works if not w.job or w.job.is_open]
    in_progress = [
        w for w in works
        if w.job and w.job.status in (
            Job.IN_PROGRESS,
            Job.ON_HOLD,
        )
    ]
    done_month = [w for w in works if w.job and w.job.status == Job.COMPLETED and w.job.completed_at
                  and timezone.localtime(w.job.completed_at).date().replace(day=1) == today.replace(day=1)]
    booked = sorted(
        [w for w in works if w.job and w.job.status == Job.ASSIGNED and w.job.scheduled_start],
        key=lambda w: (w.job.scheduled_start, w.job.pk),
    )
    # A pending unsuccessful visit blocks clock-in until an administrator reviews it.
    # Keep the booking visible, but do not prompt the handyman to start.
    pending_review_jobs = set(VisitAttempt.objects.filter(
        job_id__in=[w.job.pk for w in booked],
        status=VisitAttempt.ABSENT, reviewed_at__isnull=True,
    ).values_list('job_id', flat=True))
    today_tasks, overdue_tasks, upcoming = [], [], []
    for w in booked:
        booked_date = timezone.localtime(w.job.scheduled_start).date()
        url = reverse('dashboard:assigned_jobs') + f'?job={w.key}'
        if booked_date < today:
            if w.job.pk not in pending_review_jobs:
                overdue_tasks.append(('Overdue booked job', f'{w.ref} · {booked_date:%d %b %Y} · {w.address}', url))
            continue
        upcoming.append(w)
        if booked_date == today and w.job.pk not in pending_review_jobs:
            today_tasks.append(('Start the job today', f'{w.ref} · {w.address}', url))

    # Actual work due today first, followed by overdue unstarted jobs and
    # actionable daily reports, before quotes, receipts and new offers.
    todo = today_tasks + overdue_tasks + _missing_report_todos(request.user, works)
    for a in new_requests:
        # Resolve the request's current inbox position when the link is opened.
        todo.append(('New request to answer', f'{a.service_request.reference} · {a.service_request.service_category or "Service request"}',
                     reverse('dashboard:job_requests') + f'?request={a.service_request_id}#new-requests'))
    for w in works:
        if w.can_revise_estimate:
            todo.append(('Revise your labour estimate', f'{w.ref} · {w.estimate.admin_note}',
                         reverse('payments:estimate_resubmit', args=[w.estimate.pk])))
        elif w.can_revise_quotation:
            todo.append(('Edit and resend your quotation', f'{w.ref} · {w.title}',
                         reverse('payments:handyman_quotation_revise', args=[w.service_quotation.pk])))
        elif w.can_create_quotation:
            todo.append(('Send your quotation', f'{w.ref} · {w.title}', reverse('payments:estimate_submit', args=[w.sr.pk])))
        for p in w.purchases:
            if p.can_revise:
                todo.append(('Revise a material request', f'{w.ref} · {p.obj.admin_note}',
                             reverse('payments:material_request_resubmit', args=[p.obj.pk])))
        for p in w.receipts_missing:
            todo.append(('Upload the receipt for approved materials', f'{w.ref} · MUR {p.obj.estimated_cost}',
                         reverse('payments:receipt_upload', args=[p.obj.pk])))
    performance = performance_for(request.user, request.GET.get('period', 'week'))
    # The performance filter affects only its cards; keep the four list positions.
    period_links = []
    for key, label in performance['periods']:
        params = request.GET.copy()
        params['period'] = key
        period_links.append({'key': key, 'label': label, 'url': f'?{params.urlencode()}#perf-h'})

    sections = {
        'todo': (todo, 'todo-h'),
        'materials': ([(w, p) for w in works if not w.job or w.job.is_open for p in w.purchases], 'mat-h'),
        'upcoming': (upcoming, 'next-h'),
        'recent': (Notification.objects.filter(recipient=request.user).order_by('-created_at', '-pk'), 'note-h'),
    }
    lists = {}
    for name, (records, anchor) in sections.items():
        pagination = paginate(
            request, records, parameter=f'{name}_page', anchor=anchor,
            set_parameters={'period': performance['period']},
        )
        lists[name] = list(pagination['page'].object_list)
        lists[f'{name}_pagination'] = pagination
    return render(request, 'dashboard/handyman_dashboard.html', {
        'stats': {'new': new_requests.count(), 'active': len(active), 'in_progress': len(in_progress),
                  'done_month': len(done_month)},
        'performance': performance,
        'performance_period_links': period_links,
        'earnings': handyman_earnings(request.user),
        **_taking_jobs(request.user),
        **lists,
    })


@role_required('handyman')
def performance(request):
    """My performance: the measures of dashboard/performance.py for a period, and the completed jobs of the last weeks."""
    from .performance import performance_for
    from .ranking import WEEKS, weekly_jobs
    return render(request, 'dashboard/handyman_performance.html', {
        'performance': performance_for(request.user, request.GET.get('period', 'week')),
        'weeks': weekly_jobs(request.user), 'week_count': WEEKS})


@role_required('handyman')
def job_requests(request):
    # Links from earlier message notifications (?request=<id>&thread=<id>) now open the conversation page
    if request.GET.get('request', '').isdigit() and 'thread' in request.GET:
        return redirect('bookings:thread_page', pk=int(request.GET['request']))
    from bookings.models import Appointment, ServiceRequestAssignment, ServiceRequest
    from bookings.services import can_complete_inspection
    from payments.inspection_fee import fee_refunded

    assignments = (
        ServiceRequestAssignment.objects
        .filter(handyman=request.user)
        .select_related(
            'service_request',
            'service_request__customer'
        )
        .prefetch_related('service_request__attachments', 'service_request__inspection_requests','service_request__quotations',
                          'service_request__appointments')
        .order_by('-sent_at', '-pk')
    )

    new_requests = assignments.filter(
        status=ServiceRequestAssignment.STATUS_SENT
    )

    # An accepted request that was archived is on the Archive page
    answered_requests = assignments.exclude(
        status=ServiceRequestAssignment.STATUS_SENT
    ).exclude(
        status=ServiceRequestAssignment.STATUS_ACCEPTED,
        service_request__in=in_archive('requests', request.user, 'handyman').values('pk'),
    )

    # A dashboard link identifies a request, not a potentially stale page.
    # Only pending offers belonging to this handyman can influence the page.
    selected_page = None
    try:
        selected_pk = int(request.GET.get('request', ''))
    except (TypeError, ValueError):
        selected_pk = None
    if selected_pk is not None and 0 < selected_pk <= 2**63 - 1:
        target = new_requests.filter(service_request_id=selected_pk).values('pk', 'sent_at').first()
        if target is not None:
            ahead = new_requests.filter(
                Q(sent_at__gt=target['sent_at']) |
                Q(sent_at=target['sent_at'], pk__gt=target['pk'])
            ).count()
            selected_page = ahead // HANDYMAN_PAGE_SIZE + 1

    new_pagination = paginate(
        request,
        new_requests,
        parameter='new_page',
        anchor='new-requests',
        page_number=selected_page,
        drop_parameters=('request',),
    )

    answered_pagination = paginate(
        request,
        answered_requests,
        parameter='answered_page',
        anchor='answered-requests',
        drop_parameters=('request',),
        # Once there, normal navigation keeps the resolved page instead of
        # repeatedly jumping to the request as the inbox changes.
        set_parameters={'new_page': new_pagination['page'].number} if selected_page is not None else None,
    )

    from bookings.cancellation import earlier_price
    new = list(new_pagination['page'].object_list)
    for a in new:
        a.price = earlier_price(a.service_request)         # a job that is already paid: he sees the first price
    answered = list(answered_pagination['page'].object_list)
    for a in answered:
        sr = a.service_request
        # this handyman's own inspection request (not another handyman's), and whether they may ask for one
        a.inspection = next((i for i in sr.inspection_requests.all() if i.handyman_id == request.user.id), None)
        a.can_request_inspection = (
            a.status == ServiceRequestAssignment.STATUS_ACCEPTED
            and sr.status == ServiceRequest.STATUS_ASSIGNED
            and a.inspection is None
            and not any(q.status != 'cancelled' for q in sr.quotations.all())
            and not any(v.appointment_type == Appointment.TYPE_INSPECTION and v.status != Appointment.STATUS_CANCELLED
                        for v in sr.appointments.all())       # an earlier handyman already visited
        )
        # the inspection visit (not a cancelled one), and whether it can be marked as done
        a.visit = max((v for v in sr.appointments.all() if v.handyman_id == request.user.id
                       and v.appointment_type == Appointment.TYPE_INSPECTION
                       and v.status != Appointment.STATUS_CANCELLED), key=lambda v: v.pk, default=None)
        a.visit_can_be_done = bool(a.visit and can_complete_inspection(a.visit))
        a.fee_refunded = bool(a.inspection and a.inspection.status == 'accepted' and fee_refunded(sr))
        a.can_quote_now = (sr.status == ServiceRequest.STATUS_ASSIGNED
                           and not any(q.status != 'cancelled' for q in sr.quotations.all()))

    return render(
        request,
        'dashboard/handyman_job_requests.html',
        {
            'new': new,
            'answered': answered,
            **_taking_jobs(request.user),
            'new_pagination': new_pagination,
            'answered_pagination': answered_pagination,
        }
    )


@role_required('handyman')
def assigned_jobs(request):
    from .handyman_work import work_for

    works = work_for(
        request.user,
        statuses={'none', 'assigned'}
    )

    context = paginate_work(request, works, anchor='assigned-jobs')
    if context['current'] and context['current'].job:
        from jobs.visits import visit_context
        context.update(visit_context(context['current'].job))

    return render(
        request,
        'dashboard/handyman_assigned_jobs.html',
        context
    )


@role_required('handyman')
def propose_date(request, request_id):
    from datetime import date
    from django.contrib import messages
    from django.core.exceptions import ValidationError
    from django.shortcuts import get_object_or_404, redirect
    from django.utils.http import url_has_allowed_host_and_scheme
    from bookings.models import Appointment, ServiceRequest
    from bookings.services import create_appointment_proposal

    if request.method != 'POST':
        return redirect('dashboard:assigned_jobs')
    sr = get_object_or_404(ServiceRequest, pk=request_id)
    nxt = request.POST.get('next', '')
    if not (nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()},
                                                    require_https=request.is_secure())):
        nxt = reverse('dashboard:assigned_jobs')
    try:
        day = date.fromisoformat(request.POST.get('date', ''))
    except ValueError:
        messages.error(request, 'Choose a valid date.')
        return redirect(nxt)
    try:
        create_appointment_proposal(
            service_request=sr, handyman=request.user, appointment_type=Appointment.TYPE_SERVICE,
            day=day, slot=request.POST.get('slot', ''), notes=request.POST.get('notes', '').strip()[:500],
            actor=request.user,
        )
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, 'Date sent to the customer. The job is booked as soon as they accept.')
    return redirect(nxt)

@role_required('handyman')
def job_in_progress(request):
    from jobs.forms import CompletionForm, EvidenceForm, ProgressReportForm
    from .handyman_work import job_extras, work_for

    works = work_for(
        request.user,
        statuses={'in_progress', 'on_hold'}
    )

    ctx = paginate_work(request, works, anchor='in-progress-jobs')
    current = ctx['current']

    if current:
        extras = job_extras(current.job)
        ctx.update(extras)
        from jobs.visits import visit_context
        ctx.update(visit_context(current.job))
        ctx['report_form'] = ProgressReportForm(
            instance=extras['today_report']
        )
        ctx['evidence_form'] = EvidenceForm(job=current.job)
        ctx['complete_form'] = CompletionForm()

    return render(
        request,
        'dashboard/handyman_job_in_progress.html',
        ctx
    )




@role_required('handyman')
def job_completed(request):
    from .handyman_work import job_extras, work_for

    works = work_for(
        request.user,
        statuses={'completed'}
    )
    # Archived jobs are on the Archive page. One opened from a link (?job=) is still shown here.
    archived = set(in_archive('jobs', request.user, 'handyman').values_list('pk', flat=True))
    works = [w for w in works if w.job.pk not in archived or w.key == request.GET.get('job')]

    works.sort(
        key=lambda w: (
            w.job.completed_at or w.job.updated_at,
            w.job.pk,
        ),
        reverse=True
    )

    ctx = paginate_work(request, works, anchor='completed-jobs')
    current = ctx['current']

    if current:
        ctx.update(job_extras(current.job))
        from jobs.visits import visit_context
        ctx.update(visit_context(current.job))

        from django.core.exceptions import ObjectDoesNotExist

        try:
            ctx['review'] = current.job.review
        except ObjectDoesNotExist:
            ctx['review'] = None

    return render(
        request,
        'dashboard/handyman_job_completed.html',
        ctx
    )



def _profile_page(request, *, form=None, skill_form=None, tab='profile'):
    """My profile, with its four tabs. form and skill_form are passed in when they hold errors to show."""
    from accounts.models import HandymanProfile
    from jobs.models import Job
    from services.models import ServiceCategory, Skill
    from .profile_form import HandymanProfileForm
    from .skill_form import SkillRequestForm

    user = request.user
    profile = HandymanProfile.objects.filter(user=user).prefetch_related('categories').first()
    if form is None and profile is not None:
        form = HandymanProfileForm(instance=HandymanProfile.objects.select_related('user').get(pk=profile.pk))
    skills = profile.skills.select_related('category').order_by('name') if profile else []
    asked = _skill_requests(user)
    taken = {name.lower() for name in [s.name for s in skills] + [r['skill'] for r in asked if r['pending']]}
    jobs = Job.objects.filter(handyman=user)
    return render(request, 'dashboard/handyman_profile.html', {
        'profile': profile,
        'form': form,
        'chosen_regions': _chosen_regions(form),
        'tab': tab if tab in PROFILE_TABS else 'profile',
        'stats': {
            'assigned': jobs.filter(status__in=Job.OPEN_STATUSES).count(),
            'completed': jobs.filter(status=Job.COMPLETED).count(),
            'skills': len(skills),
            'pending': sum(r['pending'] for r in asked),
            'rejected': sum(r['tone'] == 're' for r in asked),
        },
        'skills': paginate(request, skills, parameter='skills_page', anchor='my-skills', set_parameters={'tab': 'skills'}),
        'skill_requests': paginate(request, asked, parameter='requests_page', anchor='my-requests',
                                   set_parameters={'tab': 'skills'}),
        'skill_form': skill_form or SkillRequestForm(handyman=user),
        'skill_options': [(s, s.name.lower() in taken) for s in
                          Skill.objects.filter(is_active=True).select_related('category').order_by('name')],
        'categories': ServiceCategory.objects.filter(is_active=True).order_by('name'),
        'history': paginate(request, _work_history(user), parameter='history_page', anchor='work-history',
                            set_parameters={'tab': 'history'}),
    })


def _skill_requests(user):
    """The handyman's skill requests, newest first, with the administrator's answer."""
    from accounts.skill_requests import details, skill_of
    from bookings.models import HandymanProfileRequest as Request

    labels = {Request.STATUS_PENDING: ('Pending review', 'ye'), Request.STATUS_APPROVED: ('Approved', 'gr'),
              Request.STATUS_REJECTED: ('Rejected', 're'), Request.STATUS_WITHDRAWN: ('Withdrawn', '')}
    rows = []
    for r in Request.objects.filter(handyman=user, request_type=Request.TYPE_SKILL).order_by('-submitted_at', '-pk'):
        label, tone = labels.get(r.status, (r.get_status_display(), ''))
        rows.append({
            'pk': r.pk, 'ref': f'SKR-{100 + r.pk}',               # same reference as the admin skill pages
            'skill': skill_of(r), 'action': r.action, 'current': r.current_value, 'submitted': r.submitted_at,
            'status': label, 'tone': tone, 'pending': r.status == Request.STATUS_PENDING, 'note': r.admin_note,
            'reason': details(r)['reason'],
        })
    return rows


@role_required('handyman')
def handyman_profile(request):
    """My profile. The Profile tab is a normal form: name and phone (User), and regions, experience, availability,
    About me and photo (HandymanProfile). Customers and the administrator see the saved details."""
    from accounts.models import HandymanProfile
    from .profile_form import HandymanProfileForm

    if request.method != 'POST':
        return _profile_page(request, tab=request.GET.get('tab'))
    profile = HandymanProfile.objects.select_related('user').filter(user=request.user).first()
    if profile is None:
        messages.error(request, 'Your handyman profile is not set up yet. Contact the administrator from the Help Centre.')
        return redirect('dashboard:handyman_profile')
    form = HandymanProfileForm(request.POST, request.FILES, instance=profile)
    if form.is_valid():
        try:
            form.save()
        except OSError:
            logger.exception('Could not save the profile photo of handyman %s', request.user.pk)
            form.add_error('new_photo', 'Your photo could not be stored, so nothing was saved. Try again.')
        else:
            messages.success(request, 'Profile saved. Customers and the administrator now see these details.')
            return redirect('dashboard:handyman_profile')
    else:
        messages.error(request, 'Nothing was saved yet. Check the fields marked below.')
    form.photo_lost = bool(request.FILES)          # a browser never sends a chosen file twice
    return _profile_page(request, form=form)


@role_required('handyman')
@require_POST
def take_jobs_again(request):
    """The handyman ends his pause: customers see him in the list again."""
    from django.utils.http import url_has_allowed_host_and_scheme
    from accounts.models import HandymanProfile
    from bookings.waiting import somebody_may_be_free

    HandymanProfile.objects.filter(user=request.user).update(paused=False, paused_until=None, updated_at=timezone.now())
    somebody_may_be_free()
    messages.success(request, 'You take new jobs again. Customers can choose you.')
    nxt = request.POST.get('next', '')
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect('dashboard:handyman_dashboard')


@role_required('handyman')
@require_POST
def skill_request(request):
    """Skills tab: ask the administrator to add a skill."""
    from .skill_form import SkillRequestForm

    form = SkillRequestForm(request.POST, request.FILES, handyman=request.user)
    sent = None
    if form.is_valid():
        try:
            sent = form.save()
        except OSError:
            logger.exception('Could not save the certificate of handyman %s', request.user.pk)
            form.add_error('certificate', 'Your file could not be stored, so nothing was sent. Try again.')
    if sent is None:
        messages.error(request, 'Your request was not sent. Check the fields marked below.')
        form.file_lost = bool(request.FILES)
        return _profile_page(request, skill_form=form, tab='skills')
    messages.success(request, f'Your request for {sent.requested_value} was sent. The administrator will review it.')
    return redirect(reverse('dashboard:handyman_profile') + '?tab=skills')


@role_required('handyman')
@require_POST
def skill_withdraw(request, pk):
    """Skills tab: take back a skill request the administrator has not answered yet."""
    from accounts import skill_requests
    try:
        name = skill_requests.withdraw(pk, request.user)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, f'Your request for {name} was withdrawn. You can ask again at any time.')
    return redirect(reverse('dashboard:handyman_profile') + '?tab=skills')


def _work_history(user):
    """Every job the handyman completed, newest first, with what the page shows: customer, review and time on site."""
    from jobs.models import Job

    return (Job.objects.filter(handyman=user, status=Job.COMPLETED)
            .select_related('customer', 'review').prefetch_related('time_logs')
            .order_by('-completed_at', '-pk'))


PROFILE_TABS = ('profile', 'skills', 'history', 'plan')


def _chosen_regions(form):
    """Ids of the ticked regions as text: what was just sent, else what is saved."""
    if form is None:
        return []
    value = form['service_areas'].value() or []
    return [str(getattr(area, 'pk', area)) for area in value]


@login_required
def handyman_photo(request, user_id):
    """A handyman's photo. Signed-in people see it while the handyman is approved and active;
    the handyman and the administrators always do. Anything else is a 404."""
    from accounts.models import HandymanProfile

    profile = get_object_or_404(HandymanProfile.objects.select_related('user'), user_id=user_id)
    viewer, owner = request.user, profile.user
    is_admin = viewer.is_staff and (viewer.is_superuser or viewer.role == 'admin')
    listed = profile.is_approved and owner.is_active and not owner.is_suspended
    if not profile.photo or not (is_admin or viewer.pk == owner.pk or listed):
        raise Http404
    try:
        response = FileResponse(profile.photo.open('rb'), content_type='image/jpeg')
    except FileNotFoundError:
        raise Http404
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, max-age=86400'      # a new photo has a new address (photo_url)
    return response



@role_required('handyman')
def notifications(request):
    from django.db.models import Q

    items = Notification.objects.filter(
        recipient=request.user
    ).order_by('-created_at', '-pk')

    unread_count = items.filter(is_read=False).count()

    active_filter = request.GET.get('filter', 'all')

    allowed_filters = {
        'all',
        'unread',
        'appointment',
        'job',
        'complaint',
        'ticket',
    }

    if active_filter not in allowed_filters:
        active_filter = 'all'

    appointment_filter = (
        Q(title__icontains='appointment')
        | Q(notification_type='appointment')
    ) & ~Q(notification_type='ticket')

    if active_filter == 'unread':
        items = items.filter(is_read=False)

    elif active_filter == 'appointment':
        items = items.filter(appointment_filter)

    elif active_filter in {'job', 'complaint', 'ticket'}:
        items = items.filter(
            notification_type=active_filter
        ).exclude(appointment_filter)

    pagination = paginate(request, items, anchor='notification-list')

    rows = []

    for n in pagination['page'].object_list:
        kind = n.notification_type

        if kind != 'ticket' and 'appointment' in n.title.lower():
            kind = 'appointment'

        rows.append({
            'id': n.pk,
            'title': n.title,
            'message': n.message,
            'kind': kind,
            'is_read': n.is_read,
            'when': timezone.localtime(
                n.created_at,
                ZoneInfo('Indian/Mauritius')
            ).strftime('%b %d · %I:%M %p'),
            'url': n.url,
        })

    return render(
        request,
        'dashboard/handyman_notifs.html',
        {
            'notifications': rows,
            'unread_count': unread_count,
            'pagination': pagination,
            'active_filter': active_filter,
        }
    )



@role_required('customer')
def customer_dashboard(request):
    from customer_portal.views import dashboard_context
    return render(request, 'dashboard/customer_dashboard.html', dashboard_context(request.user))


@role_required('admin')
def admin_dashboard(request):
    # Recent Activities: every activity, newest first, 5 per page (?activities_page=)
    activities = admin_paginate(request, get_recent_activities(limit=None), noun='activity', order='Newest first',
                          param='activities_page', anchor='panel-activities')
    # Pending Tasks: the filter buttons are links (?tasks=<category>), the task rows are 5 per page
    # (?tasks_page=) and the Payments table is 5 per page (?pay_page=). Their links end in #panel-pending,
    # which opens the Pending Tasks tab (admin_dashboard.js).
    pending = get_admin_pending_tasks()
    chosen = request.GET.get('tasks', 'all')
    if chosen != 'all' and chosen not in {c['key'] for c in pending['categories']}:
        chosen = 'all'
    tasks = admin_paginate(request, [t for t in pending['tasks'] if chosen in ('all', t['cat'])], noun='task',
                     param='tasks_page', anchor='panel-pending')
    payments = get_admin_payment_details(limit=None)
    pay_pager = admin_paginate(request, payments['payment_actions'], noun='payment', order='Newest first',
                         param='pay_page', anchor='panel-pending')
    return render(
        request,
        'dashboard/admin_dashboard.html',
        {
            'stats': get_admin_dashboard_stats(),
            'activities': activities.rows,
            'activities_pager': activities,
            **pending,
            **payments,
            'tasks': tasks.rows,
            'tasks_pager': tasks,
            'chosen_tasks': chosen,
            'payment_actions': pay_pager.rows,
            'pay_pager': pay_pager,
        },
    )
