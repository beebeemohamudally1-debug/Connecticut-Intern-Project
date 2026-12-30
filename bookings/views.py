"""Service request and appointment workflows."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError, PermissionDenied
from django.db import transaction
from django.db.models import Prefetch
from django.http import FileResponse, Http404, JsonResponse
from django.utils.http import url_has_allowed_host_and_scheme
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from accounts.models import HandymanProfile, User
from accounts.paging import filter_by_age, filter_rows, paginate
from archive.services import in_lists, is_archived
from dashboard.permissions import role_required
from jobs.models import Job
from notifications.services import notify_admins
from payments.inspection_fee import fee_refunded
from payments.models import LabourEstimate, Quotation, request_payment_state
from services.models import Service

from . import stages
from .forms import ServiceRequestForm
from .cancellation import (already_paid, cancel_plan, cancelled_summary, materials_left_open, open_money,
                           reassign_issue)
from .handymen import forward_block as _forward_block, one_pool, other_handymen as _other_handymen
from .models import (Appointment, HandymanProfileRequest, InspectionRequest, ServiceRequest, ServiceRequestAssignment, ServiceRequestAttachment)
from .stages import early_estimates, stage_of, timeline_of
from .waiting import is_watching, only_other_days, watch_for_handyman, what_is_needed
from .services import (
    can_choose_another, cancel_appointment, change_handyman, confirm_appointment, create_appointment_proposal,
    decline_request, forward_request, notify_customer_rejection, propose_reschedule,
    respond_to_appointment, respond_to_assignment, send_request, request_inspection, answer_inspection, latest_inspection, complete_inspection
)

# Page state -> label shown in the list and on the details page
STATES = {
    'review': 'Needs review',      # not sent to a handyman yet (or the last one was withdrawn)
    'forwarded': 'Forwarded',      # sent, waiting for the handyman's answer
    'accepted': 'Accepted',
    'rejected': 'Rejected',
    'left': 'Handyman left',             # nothing paid: the customer chooses another one
    'reassign': 'Needs a new handyman',  # already paid: the administrator finds one
    'booked': 'Booked',
    'completed': 'Completed',
    'cancelled': 'Cancelled',
}


def _name(user):
    return (user.get_full_name() or user.username) if user else ''


def _latest(sr):
    """The handyman the request was last sent to (prefetched, newest first), or None."""
    return sr.responses[0] if sr.responses else None


def _state(sr, latest):
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED, ServiceRequest.STATUS_BOOKED):
        return sr.status
    if sr.status == ServiceRequest.STATUS_REVIEWING and latest and sr.chosen_handyman_id != latest.handyman_id:
        return 'review'
    if latest is None or latest.status == ServiceRequestAssignment.STATUS_WITHDRAWN:
        return 'review'
    if latest.status in (ServiceRequestAssignment.STATUS_ENDED, ServiceRequestAssignment.STATUS_REJECTED) and already_paid(sr):
        return 'reassign'
    return {ServiceRequestAssignment.STATUS_ENDED: 'left',
            ServiceRequestAssignment.STATUS_SENT: 'forwarded',
            ServiceRequestAssignment.STATUS_ACCEPTED: 'accepted',
            ServiceRequestAssignment.STATUS_REJECTED: 'rejected'}[latest.status]


def _chosen(sr, latest):
    """Show the persisted customer choice or the latest forwarded handyman."""
    if latest and sr.chosen_handyman_id == latest.handyman_id:
        return latest.handyman, False
    if latest and sr.status != ServiceRequest.STATUS_REVIEWING:
        return latest.handyman, False
    return sr.chosen_handyman, False


def _asked(sr):
    """Every handyman this request was sent to, newest first, with the answer and how it ended. Shown when there is
    more than one, or when somebody left."""
    tones = {'accepted': 'ok', 'sent': 'wait', 'rejected': 'bad', 'ended': 'bad'}
    rows = [{
        'name': _name(a.handyman), 'pk': a.handyman_id, 'label': a.get_status_display(), 'tone': tones.get(a.status, ''),
        'sent': a.sent_at, 'answered': a.responded_at, 'ended': a.ended_at,
        'note': a.end_note or a.response_note, 'no_show': a.end_reason == a.END_NO_SHOW,
        'why': f'{a.get_end_reason_display()} ({a.get_ended_by_role_display().lower()})' if a.end_reason else '',
    } for a in sr.responses]
    return rows if len(rows) > 1 or any(r['ended'] for r in rows) else []


def _cancelled_money(sr):
    """The money of a cancelled request: refunds, what is kept and why, and what the administrator still decides."""
    from payments.models import Refund
    return {
        **cancelled_summary(sr), 'open_rows': open_money(sr),
        'refunds': Refund.objects.filter(invoice__request=sr).exclude(status=Refund.CANCELLED).select_related('invoice').order_by('pk'),
    }


def _preferred(sr):
    if not sr.preferred_date:
        return 'Not given'
    slot = f' · {sr.get_preferred_slot_display()}' if sr.preferred_slot else ''
    return f'{sr.preferred_date:%d %b %Y}{slot}'


def _quotation_step(sr):
    """After the handyman accepts: where the labour estimate / service quotation stands (FR-A-9 part A).

    Returns (text, button label, url, stage); no button while the admin can only wait. Estimates open
    their own pop-up on the Labour estimates tab (#est-<id>). stage is the short label on the list page.
    """
    quote = (sr.quotations.filter(quotation_type__in=[Quotation.SERVICE, Quotation.LABOUR])
             .exclude(status__in=[Quotation.CANCELLED, Quotation.REPLACED]).order_by('-created_at').first())
    if quote:
        quote_url = reverse('payments:quotation_detail_admin', args=[quote.pk])
        if quote.status == Quotation.ACCEPTED:
            # Before buying, the handyman sent a higher material cost: the customer answers it first
            higher = quote.extra_costs.filter(status__in=[Quotation.SENT, Quotation.REVISION_REQUESTED]).first()
            if higher:
                return ('The materials cost more than quoted. The handyman sent the new cost; waiting for the customer.',
                        'View Quotation', quote_url + '#higher-cost', 'Higher cost sent')
            # After the customer accepts: payment (Payment Status), then the service appointment
            if request_payment_state(sr) != 'paid':
                return ('The customer accepted the quotation. Check the payment status: materials, invoice and payment.',
                        'Check Payment Status', reverse('accounts_admin:payment_status', args=[sr.pk]), 'Awaiting payment')
            service = sr.appointments.filter(appointment_type=Appointment.TYPE_SERVICE).exclude(
                status=Appointment.STATUS_CANCELLED).first()
            if service:
                return ('Fully paid. The service appointment is ' + service.get_status_display().lower() + '.',
                        'View Appointment', reverse('accounts_admin:appointment_detail', args=[service.pk]), 'Service booked')
            return ('Fully paid. Schedule the service appointment.', 'Schedule Service',
                    reverse('accounts_admin:appointment_schedule', args=['service']) + f'?request={sr.pk}', 'Ready to schedule')
        if quote.status == Quotation.HELD:
            return ('A quotation check failed, so the customer has not seen it. Approve it or return it to the handyman.',
                    'Review Quotation', quote_url, 'Quote held')
        text = {
            Quotation.RETURNED: "The quotation was returned to the handyman. Waiting for the new version.",
            Quotation.DRAFT: 'The service quotation is saved as a draft. Send it to the customer.',
            Quotation.REVISION_REQUESTED: ("The customer asked for changes. Waiting for the handyman's new version."
                                           if quote.is_service else 'The customer asked for changes to the quotation.'),
            Quotation.DECLINED: 'The customer declined the quotation.',
        }.get(quote.status, "The quotation is with the customer. Waiting for their answer.")
        stage = {Quotation.DRAFT: 'Quote draft', Quotation.REVISION_REQUESTED: 'Quote changes asked',
                 Quotation.RETURNED: 'Quote returned',
                 Quotation.DECLINED: 'Quote declined'}.get(quote.status, 'Quote sent')
        return (text, 'View Quotation', quote_url, stage)
    est = next(reversed(early_estimates(sr.labour_estimates.order_by('created_at', 'pk'), sr.handyman_responses.all(),
                                        sr.quotations.all())), None)
    if est is None:
        # The handyman may need to visit first: the inspection (with its fee) is scheduled here
        inspection = sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION).exclude(
            status=Appointment.STATUS_CANCELLED).first()
        if inspection and inspection.status == Appointment.STATUS_COMPLETED:
            return ("The inspection is done. Waiting for the handyman's quotation.",
                    'View Inspection', reverse('accounts_admin:appointment_detail', args=[inspection.pk]), 'Awaiting estimate')
        if inspection:
            return ('Inspection ' + inspection.get_status_display().lower() + ". The handyman sends the quotation after the visit.",
                    'View Inspection', reverse('accounts_admin:appointment_detail', args=[inspection.pk]), 'Inspection')
        ask = latest_inspection(sr)
        if ask and ask.status == InspectionRequest.REQUESTED:
            return ('The handyman asked for an inspection. Waiting for the customer to accept or decline it.', '', '', 'Inspection')
        if ask and ask.status == InspectionRequest.ACCEPTED and fee_refunded(sr):
            return ('The inspection fee was refunded, so a new visit cannot be scheduled. The handyman can quote without a visit.', '', '', 'Awaiting estimate')
        if ask and ask.status == InspectionRequest.ACCEPTED:
            return ('The customer accepted the inspection. Schedule the visit; the fee invoice is issued by itself.',
                    'Schedule Inspection', reverse('accounts_admin:appointment_schedule', args=['inspection']) + f'?request={sr.pk}',
                    'Inspection')
        if ask and ask.status == InspectionRequest.DECLINED:
            return ("The customer declined the inspection. Waiting for the handyman's quotation.", '', '', 'Awaiting estimate')
        return ("Waiting for the handyman's quotation. If they need to see the job first, they ask for an inspection.",
                '', '', 'Awaiting estimate')
    estimate_url = reverse('payments:estimate_list') + f'#est-{est.pk}'
    if est.status == LabourEstimate.SUBMITTED:
        return ('The handyman sent a labour estimate. Review it.', 'Review Estimate', estimate_url, 'Estimate to review')
    if est.status == LabourEstimate.APPROVED:
        return ('The labour estimate is approved. Prepare the service quotation.', 'Prepare Quotation',
                reverse('payments:quotation_create', args=[sr.pk]) + f'?estimate={est.pk}', 'Quote to prepare')
    if est.status == LabourEstimate.REVISION_REQUESTED:
        return ("Waiting for the handyman's revised labour estimate.", 'View Estimate', estimate_url, 'Estimate revising')
    return ("The labour estimate was rejected. Wait for the handyman's new estimate, or forward the request to another handyman.",
            'View Estimate', estimate_url, 'Estimate rejected')


def _requests():
    return (ServiceRequest.objects.select_related('customer', 'chosen_handyman')
            .prefetch_related(Prefetch('handyman_responses', to_attr='responses',
                                       queryset=ServiceRequestAssignment.objects.select_related('handyman').order_by('-sent_at', '-pk')))
            .order_by('-created_at'))


@role_required('admin')
@one_pool()
def admin_requests(request):
    """Request History - list page: every request, newest first, with its stage (bookings/stages.py)."""
    rows = []
    # Every stage record is loaded in one go; the archived requests are on the Archive page
    for sr in stages.with_records(in_lists(_requests(), 'requests', request.user)):
        latest = _latest(sr)
        chosen, sample = _chosen(sr, latest)
        stage = stage_of(sr)
        rows.append({
            'record': sr, 'ref': sr.reference, 'customer': _name(sr.customer), 'service': sr.service_category or 'Service request',
            'handyman': _name(chosen), 'handyman_id': str(chosen.pk) if chosen and not sample else '', 'sample': sample,
            'stage': stage.key, 'stage_label': stage.label, 'stage_short': stage.short, 'tone': stage.tone,
            'waiting': stage.waiting_on,
            'created': timezone.localdate(sr.created_at).isoformat(), 'created_label': f'{timezone.localtime(sr.created_at):%d %b %Y}',
            'url': reverse('bookings:admin_request_detail', args=[sr.pk]),
        })
    stats = {
        'all': len(rows),
        'admin': sum(r['waiting'] == 'Admin' for r in rows),
        'hold': sum(r['stage'] == stages.ON_HOLD for r in rows),
        'closed': sum(r['stage'] in (stages.CLOSED, stages.ARCHIVED) for r in rows),
    }
    services = sorted({r['service'] for r in rows})
    # The Handyman filter uses each handyman's id, so two handymen with the same name never mix
    handymen = sorted({(r['handyman_id'], r['handyman']) for r in rows if r['handyman_id']}, key=lambda h: (h[1].lower(), h[0]))
    shown = filter_rows(request, rows, search=('ref', 'customer', 'handyman', 'service', 'stage_label'),
                        exact={'service': 'service', 'stage': 'stage', 'handyman': 'handyman_id'})
    pager = paginate(request, filter_by_age(request, shown, lambda r: r['created']), noun='request',
                     order='Newest first')
    for r in pager.rows:
        r['actions'] = _decline_action(r['record'])          # Decline (section 6.12)
    return render(request, 'bookings/admin_service_requests.html',
                  {'page': {'rows': pager.rows, 'stats': stats, 'services': services, 'handymen': handymen,
                            'stages': [c for c in stages.STAGE_CHOICES if c[0] != stages.ARCHIVED]},
                   'pager': pager, 'any_rows': bool(rows)})


def can_decline(sr):
    """The same rule as services.decline_request: only before a handyman accepts, and not once it is
    booked, completed or cancelled."""
    responses = getattr(sr, 'responses', None)
    if responses is None:
        responses = list(sr.handyman_responses.all())
    return (sr.status not in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED,
                              ServiceRequest.STATUS_BOOKED)
            and not any(a.status == ServiceRequestAssignment.STATUS_ACCEPTED for a in responses))


def _decline_action(sr):
    if not can_decline(sr):
        return []
    responses = getattr(sr, 'responses', None) or list(sr.handyman_responses.all())
    waiting = sum(a.status == ServiceRequestAssignment.STATUS_SENT for a in responses)
    notes = [f'The offer waiting for {"the handyman" if waiting == 1 else f"{waiting} handymen"} is withdrawn, '
             'so nobody can accept it.'] if waiting else []
    from accounts.row_actions import invoice_notes
    notes += invoice_notes(sr.invoices.all())
    return [{'label': 'Decline', 'tone': 'bad', 'url': reverse('bookings:admin_decline_request', args=[sr.pk]),
             'title': f'Decline {sr.reference}?', 'confirm': 'Decline request', 'notes': notes,
             'reason': 'optional', 'reason_label': 'Reason for the customer', 'reason_max': 300,
             'text': f'The request is cancelled and {_name(sr.customer)} is told. This cannot be undone.'}]


@role_required('admin')
def admin_request_detail(request, pk):
    """Service Request Details: the request, the handyman's answer and the next action."""
    sr = get_object_or_404(_requests(), pk=pk)
    latest = _latest(sr)
    state = _state(sr, latest)
    handyman, sample = _chosen(sr, latest)
    details = {
        'review': 'Not sent to a handyman yet.',
        'forwarded': "Waiting for the handyman's answer.",
        'accepted': 'Accepted the request.',
        'rejected': 'No reason given.',
        'left': latest.end_note if latest else '', 'reassign': latest.end_note if latest else '',
        'cancelled': 'The request was cancelled.',
    }
    appointment = sr.appointments.exclude(status=Appointment.STATUS_CANCELLED).order_by('-appointment_date').first()
    job = Job.objects.filter(service_request=sr).exclude(status=Job.CANCELLED).first()
    can_reassign = not reassign_issue(sr)
    sr.is_archived = is_archived('requests', sr, request.user)          # each portal has its own archive
    stage = stage_of(sr)
    page = {
        'stage': stage, 'unanswered': stage.unanswered, 'no_other_handyman': stage.no_other, 'timeline': timeline_of(sr),
        'photos': sr.attachments.all(),
        'inspections': sr.inspection_requests.select_related('handyman'),
        # Nobody can take it (bookings/waiting.py): what is missing, and whether only the preferred day is the reason
        'nobody': {'need': what_is_needed(sr), 'other_days': only_other_days(sr), 'watching': is_watching(sr)}
                  if stage.no_other and not stage.unanswered else None,
        'pk': sr.pk, 'ref': sr.reference, 'service': sr.service_category or 'Service request',
        'state': state, 'label': STATES[state],
        'customer': _name(sr.customer),
        'customer_url': reverse('accounts_admin:customer_detail', args=[sr.customer.pk]),
        'handyman': _name(handyman), 'sample': sample, 'preferred': _preferred(sr),
        'address': sr.service_address or 'Not given',
        'phone': sr.contact_phone or getattr(sr.customer, 'phone', '') or 'Not given',
        'contact': sr.contact_name or _name(sr.customer), 'email': sr.contact_email or sr.customer.email,
        'description': sr.problem_description or 'No description given.',
        'response': {
            'label': {'review': 'Not yet forwarded', 'forwarded': 'Waiting for answer', 'cancelled': 'Cancelled'}.get(state)
                     or (latest.get_status_display() if latest else 'Not yet forwarded'),
            'tone': 'bad' if state == 'cancelled' else {'accepted': 'ok', 'rejected': 'bad', 'ended': 'bad'}.get(latest.status if latest else '', 'wait'),
            # A cancelled request shows that instead of the handyman's last answer
            'details': (sr.cancel_reason or details['cancelled']) if state == 'cancelled' else (
                latest.response_note if latest and latest.response_note and state not in ('left', 'reassign') else details.get(state, '')),
            'on': f'{timezone.localtime(latest.responded_at):%d %b %Y}' if latest and latest.responded_at and state != 'cancelled' else '',
        },
        'handyman_pk': handyman.pk if handyman else '',
        # Only an approved, active handyman with a paid subscription can receive the request
        'handyman_block': _forward_block(handyman) if state == 'review' else '',
        'subscriptions_url': reverse('payments:subscription_list'),
        'forward_url': reverse('bookings:admin_forward_request', args=[sr.pk]),
        'notify_url': reverse('bookings:admin_notify_rejection', args=[sr.pk]),
        # Decline: any time before a handyman accepts
        'decline_url': reverse('bookings:admin_decline_request', args=[sr.pk]) if state in ('review', 'forwarded', 'rejected') and not can_reassign else '',
        # Somebody accepted it before: give it to another handyman, or cancel it and refund
        'reassign_url': reverse('bookings:admin_reassign', args=[sr.pk]) if can_reassign else '',
        'cancel_url': reverse('bookings:admin_cancel_request', args=[sr.pk]) if can_reassign and cancel_plan(sr).allowed else '',
        'asked': _asked(sr),
        'materials': materials_left_open(sr),
        'cancelled': sr if sr.status == ServiceRequest.STATUS_CANCELLED else None,
        'money': _cancelled_money(sr) if sr.status == ServiceRequest.STATUS_CANCELLED else None,
        # Accepted: the next step is the labour estimate / service quotation
        'quotation_step': _quotation_step(sr) if state == 'accepted' else None,
        'appointment_url': reverse('accounts_admin:appointment_detail', args=[appointment.pk]) if appointment else '',
        'job_url': reverse('accounts_admin:work_progress_job', args=[job.pk]) if job else '',
        'show_response': request.GET.get('response') == '1' and state in ('accepted', 'rejected'),
        'list_url': reverse('bookings:admin_requests'),
    }
    return render(request, 'bookings/admin_service_request_detail.html', {'page': page, 'record': sr})


@require_POST
@role_required('admin')
def admin_forward_request(request, pk):
    sr = get_object_or_404(ServiceRequest, pk=pk)
    block = _forward_block(sr.chosen_handyman)
    if block in ('approval', 'subscription'):
        messages.error(request, f"{_name(sr.chosen_handyman)} cannot receive new requests: "
                       + ('they are not an approved handyman.' if block == 'approval' else 'their subscription is not active.'))
        return redirect('bookings:admin_request_detail', pk=pk)
    try:
        forward_request(sr, request.user)
        messages.success(request, f'{sr.reference} was forwarded to the selected handyman.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect('bookings:admin_request_detail', pk=pk)


@require_POST
@role_required('admin')
def admin_decline_request(request, pk):
    sr = get_object_or_404(ServiceRequest, pk=pk)
    try:
        decline_request(sr, request.user, request.POST.get('reason', ''))
        messages.success(request, f'{sr.reference} was declined. The customer has been notified.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    from accounts.row_actions import back
    return back(request, 'bookings:admin_request_detail', pk)


@require_POST
@role_required('admin')
def admin_notify_rejection(request, pk):
    sr = get_object_or_404(ServiceRequest, pk=pk)
    try:
        notify_customer_rejection(sr)
        messages.success(request, 'The customer has been notified to choose another handyman.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect('bookings:admin_request_detail', pk=pk)


@login_required
def my_requests(request):
    if request.user.role != 'customer':
        raise PermissionDenied
    pager = paginate(request, _requests().filter(customer=request.user).order_by('-created_at', '-pk'),
                     noun='request', order='Newest first')
    return render(request, 'bookings/my_requests.html', {'requests': pager.rows, 'pager': pager})


@login_required
def create_request(request):
    if request.user.role != 'customer':
        raise PermissionDenied
    form = ServiceRequestForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        service_request = form.save(commit=False)
        service_request.customer = request.user
        service_request.status = ServiceRequest.STATUS_SUBMITTED
        service_request.contact_email = service_request.contact_email or request.user.email
        try:
            with transaction.atomic():
                service_request.full_clean()
                service_request.save()
                send_request(service_request)
        except ValidationError as error:
            form.add_error(None, ' '.join(error.messages))
        else:
            messages.success(request, f'Request {service_request.reference} was sent to your chosen handyman.')
            return redirect(reverse('customer_portal:request_submitted', args=[service_request.pk]) + '?sent=1')
    return render(request, 'bookings/request_form.html', {'form': form})


@login_required
def my_request_detail(request, pk):
    """Old address of a customer's request: the request page lives in the customer portal now."""
    if request.user.role != 'customer':
        raise PermissionDenied
    get_object_or_404(ServiceRequest, pk=pk, customer=request.user)
    return redirect('customer_portal:request_submitted', pk=pk)


@require_POST
@login_required
def choose_another_handyman(request, pk):
    if request.user.role != 'customer':
        raise PermissionDenied
    sr = get_object_or_404(ServiceRequest, pk=pk, customer=request.user)
    region = request.POST.get('region', '')
    chosen = next((c for c in _other_handymen(sr)
                   if c['id'] == request.POST.get('handyman') and region in c['regions']), None)
    if chosen is None:
        messages.error(request, 'Choose a region and one of the handymen listed for it.')
    else:
        try:
            change_handyman(sr, chosen['user'])
            messages.success(request, f"{sr.reference} was sent to {chosen['name']}.")
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
    return redirect(reverse('customer_portal:request_submitted', args=[pk]) + '#choose')


@require_POST
@role_required('customer')
def customer_watch(request, pk):
    """Nobody is left to choose: the customer asks to be told when somebody is available."""
    sr = get_object_or_404(ServiceRequest, pk=pk, customer=request.user)
    try:
        watch_for_handyman(sr, request.user)                      # the page itself then says that we will tell him
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect(reverse('customer_portal:request_submitted', args=[pk]) + '#choose')


@login_required
def handyman_requests(request):
    if request.user.role != 'handyman':
        raise PermissionDenied
    return redirect('dashboard:job_requests')   # old links and notifications land on the sidebar page


@require_http_methods(['GET', 'POST'])
@login_required
@transaction.atomic
def handyman_service_change_requests(request):
    """Read the signed-in handyman's services/requests or submit a service change.

    Values may be service names or primary keys. The request model stores names, so
    reject ambiguous names instead of creating a request the admin cannot apply safely.
    """
    if request.user.role != 'handyman':
        raise PermissionDenied

    profile = HandymanProfile.objects.filter(user=request.user).first()
    if profile is None:
        return JsonResponse({'error': 'A handyman profile is required.'}, status=400)

    if request.method == 'GET':
        changes = HandymanProfileRequest.objects.filter(
            handyman=request.user,
            request_type=HandymanProfileRequest.TYPE_SERVICE,
        ).order_by('-submitted_at')
        return JsonResponse({
            'services': [
                {'id': service.pk, 'name': service.name, 'category': service.category.name}
                for service in profile.services.select_related('category').order_by('name')
            ],
            'available_services': [
                {'id': service.pk, 'name': service.name, 'category': service.category.name}
                for service in Service.objects.active().select_related('category').order_by('name')
            ],
            'requests': [{
                'id': change.pk,
                'action': change.action,
                'current_service': change.current_value,
                'requested_service': change.requested_value,
                'reason': change.reason,
                'status': change.status,
                'admin_note': change.admin_note,
                'submitted_at': change.submitted_at.isoformat(),
                'reviewed_at': change.reviewed_at.isoformat() if change.reviewed_at else None,
            } for change in changes],
        })

    action = (request.POST.get('action') or '').strip().lower()
    allowed_actions = {value for value, _label in HandymanProfileRequest.ACTION_CHOICES}
    if action not in allowed_actions:
        return JsonResponse({'error': 'Choose add, modify, or remove.'}, status=400)

    def resolve_service(raw_value, queryset, label):
        raw_value = (raw_value or '').strip()
        if not raw_value:
            return None, f'Choose the {label} service.'
        matches = queryset.filter(pk=raw_value) if raw_value.isdecimal() else queryset.filter(name__iexact=raw_value)
        services = list(matches[:2])
        if len(services) != 1:
            return None, f'The {label} service is missing or ambiguous. Choose it by ID.'
        if queryset.filter(name__iexact=services[0].name).count() != 1:
            return None, f'The {label} service name is ambiguous in the catalog.'
        return services[0], ''

    current = None
    requested = None
    current_value = ''
    requested_value = ''
    if action in (HandymanProfileRequest.ACTION_MODIFY, HandymanProfileRequest.ACTION_REMOVE):
        current, error = resolve_service(
            request.POST.get('current_service'), profile.services.all(), 'current'
        )
        if error:
            return JsonResponse({'error': error}, status=400)
        current_value = current.name

    if action in (HandymanProfileRequest.ACTION_ADD, HandymanProfileRequest.ACTION_MODIFY):
        requested, error = resolve_service(
            request.POST.get('requested_service'), Service.objects.active(), 'requested'
        )
        if error:
            return JsonResponse({'error': error}, status=400)
        requested_value = requested.name
        if profile.services.filter(pk=requested.pk).exists():
            return JsonResponse({'error': 'That service is already on your profile.'}, status=400)

    reason = (request.POST.get('reason') or '').strip()
    if not reason:
        return JsonResponse({'error': 'Explain why you are requesting this change.'}, status=400)
    if len(reason) > 1000:
        return JsonResponse({'error': 'Keep the reason under 1000 characters.'}, status=400)

    pending = HandymanProfileRequest.objects.filter(
        handyman=request.user,
        request_type=HandymanProfileRequest.TYPE_SERVICE,
        action=action,
        current_value=current_value,
        requested_value=requested_value,
        status=HandymanProfileRequest.STATUS_PENDING,
    ).exists()
    if pending:
        return JsonResponse({'error': 'You already have a matching request awaiting review.'}, status=409)

    change = HandymanProfileRequest(
        handyman=request.user,
        request_type=HandymanProfileRequest.TYPE_SERVICE,
        action=action,
        current_value=current_value,
        requested_value=requested_value,
        reason=reason,
    )
    try:
        change.full_clean()
        change.save()
    except ValidationError as error:
        return JsonResponse({'error': ' '.join(error.messages)}, status=400)

    notify_admins(
        'service_request',
        'Handyman service change request',
        f'{request.user.get_full_name() or request.user.username} requested to {action} {requested_value or current_value}.',
        reverse('accounts_admin:handyman_requests'),
    )
    return JsonResponse({
        'success': True,
        'id': change.pk,
        'status': change.status,
        'message': 'Your service change request was sent for administrator review.',
    }, status=201)


@require_POST
@login_required
def handyman_respond(request, pk):
    if request.user.role != 'handyman':
        raise PermissionDenied
    assignment = get_object_or_404(ServiceRequestAssignment, pk=pk, handyman=request.user)
    action = request.POST.get('action')
    if action not in ('accept', 'reject'):
        messages.error(request, 'Choose accept or decline.')
    elif action == 'accept' and _forward_block(request.user):
        messages.error(request, 'You cannot take new requests until your profile is approved and your '
                       'subscription is active. You can still decline.')
    else:
        try:
            respond_to_assignment(assignment, request.user, action == 'accept', request.POST.get('note', ''))
            messages.success(request, 'Your response was sent.')
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
    nxt = request.POST.get('next', '')   # back to the handyman dashboard page the form came from
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect('dashboard:job_requests')

@require_POST
@role_required('handyman')
def handyman_request_inspection(request, pk):
    assignment = get_object_or_404(ServiceRequestAssignment, pk=pk, handyman=request.user)
    try:
        request_inspection(assignment.service_request, request.user, request.POST.get('reason', ''))
        messages.success(request, 'Inspection requested. The customer has been asked to accept or decline it.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    nxt = request.POST.get('next', '')   # back to the page (and page number) the form came from
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect('dashboard:job_requests')


@require_POST
@role_required('handyman')
def handyman_inspection_done(request, pk):
    visit = get_object_or_404(Appointment, pk=pk, handyman=request.user, appointment_type=Appointment.TYPE_INSPECTION)
    try:
        complete_inspection(visit, request.user)
        messages.success(request, 'Visit marked as done. You can now send your quotation.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    nxt = request.POST.get('next', '')   # back to the page (and page number) the form came from
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect('dashboard:job_requests')


@require_POST
@role_required('customer')
def customer_answer_inspection(request, pk):
    """The customer accepts or declines the inspection the handyman asked for (request page)."""
    inspection = get_object_or_404(InspectionRequest, pk=pk, service_request__customer=request.user)
    action = request.POST.get('action')
    if action not in ('accept', 'decline'):
        messages.error(request, 'Choose accept or decline.')
    else:
        try:
            answer_inspection(inspection, request.user, action == 'accept')
            messages.success(request, 'Inspection accepted. We will propose a date for the visit.' if action == 'accept'
                             else 'Inspection declined. The handyman can still quote without a visit.')
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
    return redirect(reverse('customer_portal:request_submitted', args=[inspection.service_request_id]) + '#inspection')


@login_required
def my_appointments(request):
    if request.user.role == 'handyman':
        return redirect('dashboard:assigned_jobs')   # appointment notifications link here for both sides
    if request.user.role != 'customer':
        raise PermissionDenied
    appointments = in_lists(Appointment.objects.filter(
        service_request__customer=request.user,
    ), 'appointments', request.user).select_related('service_request', 'handyman').order_by('-created_at', '-pk')
    pager = paginate(request, appointments, noun='appointment', order='Newest first')
    return render(request, 'bookings/my_appointments.html', {'appointments': pager.rows, 'pager': pager})


@require_POST
@login_required
def appointment_respond(request, pk):
    if request.user.role != 'customer':
        raise PermissionDenied
    appointment = get_object_or_404(Appointment, pk=pk, service_request__customer=request.user)
    action = request.POST.get('action')
    if action not in ('accept', 'reject'):
        messages.error(request, 'Choose accept or decline.')
    else:
        try:
            respond_to_appointment(appointment, request.user, action == 'accept')
            messages.success(request, 'Your response was sent to HandyConnect.')
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
    return redirect('bookings:my_appointments')

@login_required
def attachment_file(request, pk):
    """A photo attached to a service request. Only the customer who sent it, an administrator,
    or a handyman who was sent the request may open it. Everyone else gets a 404."""
    attachment = get_object_or_404(ServiceRequestAttachment.objects.select_related('service_request'), pk=pk)
    sr, user = attachment.service_request, request.user
    is_admin = user.is_staff and (user.is_superuser or user.role == 'admin')
    allowed = (
        is_admin
        or (user.role == 'customer' and sr.customer_id == user.pk)
        or (user.role == 'handyman' and sr.handyman_responses.filter(handyman=user).exists())
    )
    if not allowed:
        raise Http404
    try:
        response = FileResponse(attachment.image.open('rb'))
    except (FileNotFoundError, ValueError):
        raise Http404
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response

@require_POST
@login_required
def thread_post(request, pk):
    """Send a message in a request's question-and-reply thread (customer or handyman)."""
    from .thread import post_message
    sr = get_object_or_404(ServiceRequest, pk=pk)
    if request.user.role == 'customer' and sr.customer_id != request.user.pk:
        raise PermissionDenied
    handyman = None
    if request.user.role == 'customer':
        handyman_id = request.POST.get('handyman', '')
        if handyman_id.isdigit():
            handyman = User.objects.filter(pk=int(handyman_id), role='handyman').first()
    try:
        post_message(request.user, sr, request.POST.get('body', ''), handyman=handyman)
        messages.success(request, 'Message sent.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    target = request.POST.get('next', '')
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        target = reverse('customer_portal:request_submitted', args=[pk]) if request.user.role == 'customer' \
            else reverse('dashboard:job_requests')
    return redirect(target)
