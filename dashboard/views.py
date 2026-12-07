from django.shortcuts import render
from zoneinfo import ZoneInfo
from django.utils import timezone
from notifications.models import Notification
from .permissions import role_required
from .services import (
    get_admin_dashboard_stats,
    get_recent_activities,
    get_admin_pending_tasks,
    get_admin_payment_details,
)


def _handyman_page(name, template):
    @role_required('handyman')
    def view(request):
        return render(request, template)
    view.__name__ = name
    return view


handyman_dashboard = _handyman_page('handyman_dashboard', 'dashboard/handyman_dashboard.html')


@role_required('handyman')
def assigned_jobs(request):
    """Assigned Jobs: every request this handyman accepted, from acceptance until the job is completed,
    with its stage and the next thing to do. Finished jobs move to Job Completion."""
    from bookings.models import ServiceRequestAssignment
    offers = (ServiceRequestAssignment.objects
              .filter(handyman=request.user, status=ServiceRequestAssignment.STATUS_ACCEPTED)
              .exclude(service_request__status='cancelled')
              .select_related('service_request', 'service_request__customer').order_by('-responded_at', '-sent_at'))
    rows = [r for r in (_assigned_row(o.service_request, request.user) for o in offers) if r]
    return render(request, 'dashboard/handyman_assigned_jobs.html', {'rows': rows})


def _assigned_row(sr, handyman):
    """One accepted request: stage pill, filter group ('action', 'waiting', 'scheduled', 'in_progress'), next step."""
    from django.urls import reverse
    from jobs.models import Job
    from payments.models import Invoice, LabourEstimate, Quotation

    job = sr.jobs.filter(handyman=handyman).exclude(status=Job.CANCELLED).order_by('-created_at').first()
    if job and job.status == Job.COMPLETED:
        return None
    quote = (sr.quotations.filter(quotation_type=Quotation.LABOUR)
             .exclude(status__in=[Quotation.DRAFT, Quotation.CANCELLED]).order_by('-created_at').first())
    estimate = sr.labour_estimates.filter(handyman=handyman).order_by('-created_at').first()
    open_job = reverse('jobs:detail', args=[job.pk]) if job else ''
    new_estimate = reverse('payments:estimate_submit', args=[sr.pk])
    if job and job.status == Job.IN_PROGRESS:
        stage = ('in_progress', 'In progress', 'in_progress', 'Continue', open_job, False)
    elif job:
        stage = ('scheduled', 'Scheduled', 'scheduled', 'Open job', open_job, False)
    elif quote and quote.status == Quotation.ACCEPTED:
        paid = sr.invoices.filter(invoice_type=Invoice.JOB, status=Invoice.PAID).exists()
        stage = (('approved', 'Paid · ready to schedule', 'waiting', '', '', False) if paid else
                 ('pending', 'Awaiting customer payment', 'waiting', '', '', False))
    elif quote and quote.status == Quotation.REVISION_REQUESTED:
        stage = ('pending', 'Customer asked for a revision', 'waiting', '', '', False)
    elif quote and quote.status == Quotation.DECLINED:
        stage = ('declined', 'Customer declined the quotation', 'waiting', '', '', False)
    elif quote:
        stage = ('pending', 'Quotation sent · waiting for customer', 'waiting', '', '', False)
    elif estimate and estimate.status == LabourEstimate.REVISION_REQUESTED:
        stage = ('pending', 'Admin asked you to revise the estimate', 'action', 'Revise estimate',
                 reverse('payments:estimate_resubmit', args=[estimate.pk]), True)
    elif estimate and estimate.status == LabourEstimate.REJECTED:
        stage = ('declined', 'Estimate rejected', 'action', 'Submit new estimate', new_estimate, True)
    elif estimate and estimate.status == LabourEstimate.APPROVED:
        stage = ('approved', 'Estimate approved · quotation being prepared', 'waiting', '', '', False)
    elif estimate:
        stage = ('pending', 'Estimate with admin for review', 'waiting', '', '', False)
    else:
        stage = ('pending', 'Accepted · estimate needed', 'action', 'Submit estimate', new_estimate, True)
    tone, label, group, action, url, primary = stage

    if job and job.scheduled_start:
        from django.utils import timezone
        when = timezone.localtime(job.scheduled_start).strftime('%b %d · %H:%M')
    elif sr.preferred_date:
        when = f"Preferred {sr.preferred_date:%b %d}" + (f" · {sr.get_preferred_slot_display()}" if sr.preferred_slot else '')
    else:
        when = 'Not scheduled yet'
    title = (sr.problem_description or '').split('\n\n', 1)
    customer = sr.contact_name or sr.customer.get_full_name() or sr.customer.username
    return {'reference': sr.reference, 'customer': customer,
            'service': title[0][:60] if len(title) > 1 else (sr.service_category or 'Service request'),
            'category': sr.service_category, 'address': sr.service_address, 'when': when,
            'amount': f'MUR {quote.total_amount:,.0f}' if quote else '—',
            'tone': tone, 'label': label, 'group': group, 'action': action, 'url': url, 'primary': primary}



@role_required('handyman')
def job_requests(request):
    """Job Requests: the requests customers sent to this handyman, with Accept and Decline."""
    from bookings.handymen import forward_block
    from bookings.models import ServiceRequestAssignment
    from jobs.models import Job

    offers = (ServiceRequestAssignment.objects.filter(handyman=request.user)
              .select_related('service_request', 'service_request__customer')
              .prefetch_related('service_request__attachments').order_by('-sent_at'))
    cards = [_request_card(o, request.user, Job) for o in offers]
    waiting = [c for c in cards if c['open']]
    return render(request, 'dashboard/handyman_job_requests.html', {
        'waiting': waiting, 'answered': [c for c in cards if not c['open']][:10],
        'can_accept': not forward_block(request.user)})


_SLOTS = {'morning': 'Morning · 09:00–12:00', 'afternoon': 'Afternoon · 13:00–17:00'}
_ANSWER = {'accepted': ('approved', 'Accepted'), 'rejected': ('declined', 'Declined'),
           'withdrawn': ('declined', 'Withdrawn')}


def _request_card(offer, handyman, Job):
    sr = offer.service_request
    parts = (sr.problem_description or '').split('\n\n', 1)
    title, body = (parts[0], parts[1]) if len(parts) > 1 else ('', parts[0])
    notes = ''
    if '\nAccess notes: ' in body:
        body, notes = body.split('\nAccess notes: ', 1)
    tone, label = _ANSWER.get(offer.status, ('pending', 'Waiting for your answer'))
    customer = sr.contact_name or sr.customer.get_full_name() or sr.customer.username
    history = Job.objects.filter(customer=sr.customer, handyman=handyman, status=Job.COMPLETED).order_by('-completed_at')
    when = 'No preferred date'
    if sr.preferred_date:
        when = f"{sr.preferred_date:%a, %d %b %Y}" + (f" · {_SLOTS[sr.preferred_slot]}" if sr.preferred_slot in _SLOTS else '')
    return {'pk': offer.pk, 'open': offer.status == 'sent', 'tone': tone, 'label': label,
            'title': title or sr.service_category or 'Service request', 'category': sr.service_category,
            'reference': sr.reference, 'sent_at': offer.sent_at, 'customer': customer,
            'initials': ''.join(w[0] for w in customer.split()[:2]).upper(),
            'phone': sr.contact_phone, 'address': sr.service_address or 'No address given',
            'description': body.strip(), 'access_notes': notes.strip(), 'when': when,
            'photos': sr.attachments.all(), 'note': offer.response_note,
            'history': [{'name': j.service_name, 'date': j.completed_at} for j in history[:3]],
            'history_count': history.count()}

job_in_progress = _handyman_page('job_in_progress', 'dashboard/handyman_job_in_progress.html')
job_completed = _handyman_page('job_completed', 'dashboard/handyman_job_completed.html')
report_customer = _handyman_page('report_customer', 'dashboard/handyman_report_customer.html')
handyman_profile = _handyman_page('handyman_profile', 'dashboard/handyman_profile.html')


@role_required('handyman')
def notifications(request):
    items = Notification.objects.filter(
        recipient=request.user
    ).order_by('-created_at')

    rows = []

    for n in items:
        kind = n.notification_type

        if 'appointment' in n.title.lower():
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
            'unread_count': items.filter(is_read=False).count(),
        }
    )


@role_required('customer')
def customer_dashboard(request):
    from customer_portal.views import dashboard_context
    return render(request, 'dashboard/customer_dashboard.html', dashboard_context(request.user))


@role_required('admin')
def admin_dashboard(request):
    return render(
        request,
        'dashboard/admin_dashboard.html',
        {
            'stats': get_admin_dashboard_stats(),
            'activities': get_recent_activities(),
            **get_admin_pending_tasks(),
            **get_admin_payment_details(),
        },
    )
