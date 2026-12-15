import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from zoneinfo import ZoneInfo
from django.utils import timezone
from notifications.models import Notification
from accounts.paging import paginate as admin_paginate   # the handyman pages use .pagination.paginate
from .permissions import role_required
from .pagination import paginate, paginate_work, paginate_complaints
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
        selected = complaints.filter(
            submitted_by=request.user
        ).first()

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

@role_required('handyman')
def handyman_dashboard(request):
    from bookings.models import ServiceRequestAssignment
    from jobs.models import Job
    from payments.payouts import handyman_earnings
    from .handyman_work import work_for

    works = work_for(request.user)
    new_requests = (ServiceRequestAssignment.objects
                    .filter(handyman=request.user, status=ServiceRequestAssignment.STATUS_SENT)
                    .select_related('service_request').order_by('-sent_at'))
    today = timezone.localdate()
    active = [w for w in works if not w.job or w.job.is_open]
    in_progress = [w for w in works if w.job and w.job.status == Job.IN_PROGRESS]
    done_month = [w for w in works if w.job and w.job.status == Job.COMPLETED and w.job.completed_at
                  and timezone.localtime(w.job.completed_at).date().replace(day=1) == today.replace(day=1)]
    # What needs the handyman now, most urgent first
    todo = []
    for a in new_requests:
        todo.append(('New request to answer', f'{a.service_request.reference} · {a.service_request.service_category or "Service request"}',
                     reverse('dashboard:job_requests')))
    for w in works:
        if w.can_revise_estimate:
            todo.append(('Revise your labour estimate', f'{w.ref} · {w.estimate.admin_note}',
                         reverse('payments:estimate_resubmit', args=[w.estimate.pk])))
        elif w.can_send_estimate and not w.job:
            todo.append(('Send your labour estimate', f'{w.ref} · {w.title}', reverse('dashboard:assigned_jobs') + f'?job={w.key}'))
        for p in w.purchases:
            if p.can_revise:
                todo.append(('Revise a material request', f'{w.ref} · {p.obj.admin_note}',
                             reverse('payments:material_request_resubmit', args=[p.obj.pk])))
        for p in w.receipts_missing:
            todo.append(('Upload the receipt for approved materials', f'{w.ref} · MUR {p.obj.estimated_cost}',
                         reverse('payments:receipt_upload', args=[p.obj.pk])))
        if w.job and w.job.status == Job.ASSIGNED and w.job.scheduled_start and timezone.localtime(w.job.scheduled_start).date() <= today:
            todo.append(('Start the job today', f'{w.ref} · {w.address}', reverse('dashboard:assigned_jobs') + f'?job={w.key}'))
    upcoming = sorted([w for w in works if w.job and w.job.status == Job.ASSIGNED and w.job.scheduled_start],
                      key=lambda w: w.job.scheduled_start)
    return render(request, 'dashboard/handyman_dashboard.html', {
        'stats': {'new': new_requests.count(), 'active': len(active), 'in_progress': len(in_progress),
                  'done_month': len(done_month)},
        'todo': todo[:8],
        'upcoming': upcoming[:4],
        'materials': [(w, p) for w in works if not w.job or w.job.is_open for p in w.purchases][-6:],
        'earnings': handyman_earnings(request.user),
        'recent': Notification.objects.filter(recipient=request.user).order_by('-created_at')[:5],
    })


@role_required('handyman')
def job_requests(request):
    from bookings.models import ServiceRequestAssignment

    assignments = (
        ServiceRequestAssignment.objects
        .filter(handyman=request.user)
        .select_related(
            'service_request',
            'service_request__customer'
        )
        .prefetch_related('service_request__attachments')
        .order_by('-sent_at', '-pk')
    )

    new_requests = assignments.filter(
        status=ServiceRequestAssignment.STATUS_SENT
    )

    answered_requests = assignments.exclude(
        status=ServiceRequestAssignment.STATUS_SENT
    )

    new_pagination = paginate(
        request,
        new_requests,
        parameter='new_page',
        anchor='new-requests',
    )

    answered_pagination = paginate(
        request,
        answered_requests,
        parameter='answered_page',
        anchor='answered-requests',
    )

    return render(
        request,
        'dashboard/handyman_job_requests.html',
        {
            'new': list(new_pagination['page'].object_list),
            'answered': list(answered_pagination['page'].object_list),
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

    return render(
        request,
        'dashboard/handyman_assigned_jobs.html',
        context
    )



@role_required('handyman')
def job_in_progress(request):
    from jobs.forms import CompletionForm, EvidenceForm, ProgressReportForm
    from .handyman_work import job_extras, work_for

    works = work_for(
        request.user,
        statuses={'in_progress'}
    )

    ctx = paginate_work(request, works, anchor='in-progress-jobs')
    current = ctx['current']

    if current:
        extras = job_extras(current.job)
        ctx.update(extras)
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



def _handyman_profile_data(user):
    """Read-only data for the Skills and Work history tabs of My Profile (the Profile tab is profile_form.py).

    - skills: approved skills (HandymanProfile.skills)
    - requests: skill requests (bookings.HandymanProfileRequest, request_type = skill)
    - history: completed jobs (jobs.Job) with the customer's rating and comment once the review is approved
    - catalog / categories: active skills and categories for the "Request a skill" form
    """
    from django.core.exceptions import ObjectDoesNotExist
    from accounts.models import HandymanProfile
    from bookings.models import HandymanProfileRequest
    from jobs.models import Job
    from reviews.models import Review
    from services.models import ServiceCategory, Skill

    tz = ZoneInfo('Indian/Mauritius')

    def day(value):
        if not value:
            return ''
        if hasattr(value, 'hour'):
            value = timezone.localtime(value, tz)
        return value.strftime('%d %b %Y').lstrip('0')

    profile = HandymanProfile.objects.filter(user=user).first()
    skills = []
    if profile is not None:
        skills = [{'name': s.name, 'category': s.category.name if s.category else ''}
                  for s in profile.skills.select_related('category').order_by('name')]

    skill_category = dict(Skill.objects.filter(category__isnull=False).values_list('name', 'category__name'))
    status_label = {
        HandymanProfileRequest.STATUS_PENDING: 'Pending review',
        HandymanProfileRequest.STATUS_APPROVED: 'Approved',
        HandymanProfileRequest.STATUS_REJECTED: 'Rejected',
    }
    requests = []
    for r in HandymanProfileRequest.objects.filter(
            handyman=user, request_type=HandymanProfileRequest.TYPE_SKILL).order_by('-submitted_at'):
        name = r.requested_value or r.current_value
        requests.append({
            'id': f'SKR-{100 + r.pk}',   # same reference format as the admin skill pages
            'skill': name,
            'action': r.get_action_display(),
            'category': skill_category.get(name, ''),
            'why': r.reason,
            'submitted': day(r.submitted_at),
            'status': status_label.get(r.status, r.get_status_display()),
            'note': r.admin_note,
            'server': True,
        })

    jobs = Job.objects.filter(handyman=user)
    history = []
    for job in jobs.filter(status=Job.COMPLETED).select_related('customer').order_by('-completed_at', '-created_at')[:50]:
        try:
            review = job.review
        except ObjectDoesNotExist:
            review = None
        approved = review is not None and review.status == Review.APPROVED
        history.append({
            'id': job.reference,
            'title': job.service_name,
            'customer': job.customer.get_full_name() or job.customer.get_username(),
            'date': day(job.completed_at or job.updated_at),
            'stars': review.rating if approved else 0,
            'text': review.comment if approved else '',
            'reviewed': review is not None,
        })

    return {
        'skills': skills,
        'requests': requests,
        'history': history,
        'stats': {
            'assigned': jobs.filter(status__in=Job.OPEN_STATUSES).count(),
            'completed': jobs.filter(status=Job.COMPLETED).count(),
        },
        'catalog': [[s.name, s.category.name if s.category else 'Other']
                    for s in Skill.objects.filter(is_active=True).select_related('category').order_by('name')],
        'categories': list(ServiceCategory.objects.filter(is_active=True).order_by('name')
                           .values_list('name', flat=True)),
    }


@role_required('handyman')
def handyman_profile(request):
    """My profile. The Profile tab is a normal form: name and phone (User), and regions, experience, availability,
    About me and photo (HandymanProfile). Customers and the administrator see the saved details."""
    from accounts.models import HandymanProfile
    from .profile_form import HandymanProfileForm

    profile = HandymanProfile.objects.select_related('user').filter(user=request.user).first()
    form = None
    if profile is not None:
        form = HandymanProfileForm(request.POST or None, request.FILES or None, instance=profile)
        if request.method == 'POST':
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
            if request.FILES:
                form.photo_lost = True          # a browser never sends a chosen file twice
    elif request.method == 'POST':
        messages.error(request, 'Your handyman profile is not set up yet. Contact the administrator from the Help Centre.')
        return redirect('dashboard:handyman_profile')

    tab = request.GET.get('tab')
    return render(request, 'dashboard/handyman_profile.html', {
        'profile_data': _handyman_profile_data(request.user),
        'profile': HandymanProfile.objects.filter(user=request.user).prefetch_related('categories').first(),
        'form': form,
        'chosen_regions': _chosen_regions(form),
        'tab': tab if tab in PROFILE_TABS else 'profile',
    })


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
