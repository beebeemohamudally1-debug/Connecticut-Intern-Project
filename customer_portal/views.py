"""Customer portal pages: requests, appointments, notifications, profile, history.
Every view is customer-only (role_required) and only ever reads or writes the signed-in customer's own data."""
import re
from datetime import date
from zoneinfo import ZoneInfo
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Case, F, Q, When
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import User
from accounts.paging import paginate
from archive.services import in_lists
from bookings.models import Appointment, ServiceRequest
from dashboard.permissions import role_required
from jobs.models import Job
from notifications.models import Notification
from payments.history import customer_payment_rows
from payments.inspection_fee import fee_refunded
from payments.models import Quotation, Refund, inspection_fee
from services.models import ServiceArea, ServiceCategory
from django.db import transaction
from bookings.attachments import check_photos, save_photos
from bookings.handymen import available_on, handyman_choices, is_paused, job_limit_reached, one_pool, other_handymen
from bookings.unanswered import no_other_handyman
from bookings.waiting import is_watching, only_other_days, region_of
from bookings.models import ServiceRequestAssignment as Offer
from django.conf import settings
from bookings.services import (
    can_answer_inspection, can_choose_another, latest_inspection, respond_to_appointment, send_request,
)
from bookings.services import can_answer_inspection, can_choose_another, latest_inspection, send_request
from bookings.slots import SLOT_OPTIONS
from bookings.cancel_views import cancel_help_url
from bookings.cancellation import already_paid, cancel_plan, cancelled_summary
from bookings.stages import CUSTOMER_STAGE_CHOICES, DECLINED, customer_stage, with_records as stage_records

# ---------------------------------------------------------------- helpers
_APPT = {'pending': ('Pending', 'warn'), 'confirmed': ('Scheduled', 'info'),
         'cancelled': ('Cancelled', 'bad'), 'completed': ('Completed', 'ok')}
_SLOT = dict(SLOT_OPTIONS)


def _latest_offer(sr):
    return sr.handyman_responses.select_related('handyman').order_by('-sent_at', '-pk').first()


def _shown_quote(sr):
    """The latest quotation the customer was sent: held or returned ones (quotation checks) stay hidden."""
    return (sr.quotations.exclude(status__in=['draft', 'held', 'returned'])
            .exclude(quotation_type__in=['final', 'extra'])
            .exclude(status='replaced', sent_at__isnull=True).order_by('-created_at').first())


# Request stage tone (bookings/stages.py) -> the customer portal's badge tone
_STAGE_TONE = {'ok': 'ok', 'bad': 'bad', 'wait': 'warn', 'info': 'info'}


def _progress(sr, offer=None):
    """Stage label and tone (bookings/stages.py, the same stages the admin and handyman see).
    offer is not needed any more; it stays so the existing calls keep working."""
    stage = customer_stage(sr)
    if stage.key == DECLINED and stage.waiting_on == 'Admin' and 'administrator finds' in stage.note:
        return 'Finding a new handyman', 'warn'                       # paid: we find the next one (stages._handyman_left)
    if stage.key == DECLINED and stage.left:
        return 'Handyman left · choose another', 'bad'
    return stage.short, _STAGE_TONE[stage.tone]


def _title(req):
    first = (req.problem_description or '').strip().split('\n')[0]
    return first[:60] or req.service_category or 'Service request'


def _fmt(d):
    return d.strftime('%b %d, %Y') if d else ''


def _initials(user):
    name = user.get_full_name() or user.username
    parts = name.split()
    return ''.join(p[0] for p in (parts[:1] + parts[-1:]))[:2].upper() if parts else '?'


def _row(req):
    label, tone = _progress(req, _latest_offer(req))
    q = _shown_quote(req)
    preparing = q is None and req.quotations.filter(status__in=['held', 'returned']).exists()
    higher = req.quotations.filter(quotation_type='extra', status='sent').first()   # higher material cost to answer
    job = req.jobs.exclude(status=Job.CANCELLED).first()
    inspection = latest_inspection(req) if q is None else None
    waiting = bool(inspection and can_answer_inspection(inspection))
    if can_choose_another(req) and not no_other_handyman(req):
        next_label, next_url = 'Choose another handyman', reverse('customer_portal:request_submitted', args=[req.pk]) + '#choose'
    elif higher:
        next_label, next_url = 'Review higher cost', reverse('payments:quotation_detail', args=[higher.pk])
    elif q and q.status == 'sent' and req.status != 'cancelled':
        next_label, next_url = 'Review quotation', reverse('payments:quotation_detail', args=[q.pk])
    elif waiting:
        next_label, next_url = 'Answer inspection', reverse('customer_portal:request_submitted', args=[req.pk]) + '#inspection'
    elif job:
        next_label, next_url = 'View job', reverse('jobs:detail', args=[job.pk])
    else:
        next_label, next_url = 'View request', reverse('customer_portal:request_submitted', args=[req.pk])
    return {'record': req, 'reference': req.reference, 'service': _title(req), 'title': _title(req), 'requested_at': _fmt(req.created_at),
            'status_label': label, 'status_tone': tone, 'next_label': next_label, 'next_url': next_url, 'url': next_url,
            'quote_label': f'{q.number} · {q.get_status_display()}' if q else ('Being prepared' if preparing else 'Not issued'),
            'amount': f'MUR {q.total_amount:,.0f}' if q and q.status == 'accepted' else ''}


def _appt_row(a):
    label, tone = _APPT.get(a.status, (a.get_status_display(), 'info'))
    req = a.service_request
    job = req.jobs.first()
    waiting = a.status == 'pending' and a.customer_response == 'pending'
    declined = a.status == 'pending' and a.customer_response == 'rejected'
    if declined:
        label, tone = 'You declined this date', 'bad'
    elif waiting:
        label, tone = 'Waiting for your answer', 'warn'
    return {'pk': a.pk, 'record': a, 'can_respond': waiting,
            'respond_url': reverse('customer_portal:appointment_respond', args=[a.pk]),
            'reference': a.reference, 'service': _title(req), 'title': _title(req),
            'date': a.appointment_date.strftime('%a, %b %d'),
            'session': _SLOT.get(a.time_slot, a.get_time_slot_display()), 'address': req.service_address,
            'provider_name': a.handyman.get_full_name() or a.handyman.username,
            'provider_initials': _initials(a.handyman), 'note': (a.notes or '').strip(),
            'status_label': label, 'status_tone': tone, 'status': a.status,
            'url': reverse('jobs:detail', args=[job.pk]) if job else '',
            'is_inspection': a.appointment_type == Appointment.TYPE_INSPECTION}

def _kind(n):
    if n.notification_type == 'ticket':
        return 'ticket'

    t = (n.title + ' ' + n.notification_type).lower()

    if 'appointment' in t or 'visit' in t:
        return 'appointment'

    if 'payment' in t:
        return 'payment'

    return {
        'service_request': 'request',
        'quotation': 'quotation',
        'job': 'job',
        'complaint': 'complaint',
        'feedback': 'feedback',
    }.get(n.notification_type, 'other')


# ---------------------------------------------------------------- requests
@role_required('customer')
@one_pool()
def requests_list(request):
    qs = in_lists(ServiceRequest.objects.filter(customer=request.user), 'requests', request.user)     # the others: the Archive page
    q = request.GET.get('q', '').strip()
    status = request.GET.get('status', '')                 # a request stage (bookings/stages.py)
    if q:
        qs = qs.filter(Q(reference__icontains=q) | Q(service_category__icontains=q) | Q(problem_description__icontains=q))
    rows = list(stage_records(qs.order_by('-created_at', '-pk')))     # every stage record loaded in one go
    if status:
        rows = [r for r in rows if customer_stage(r).key == status]
    pager = paginate(request, rows, noun='request', order='Newest first')
    return render(request, 'customer/requests.html', {
        'requests': [_row(r) for r in pager.rows], 'pager': pager, 'f': request.GET, 'filtered': bool(q or status),
        'status_choices': CUSTOMER_STAGE_CHOICES})


@role_required('customer')
def new_request(request):
    cats = list(ServiceCategory.objects.filter(is_active=True).values_list('name', flat=True))
    areas = list(ServiceArea.objects.filter(is_active=True).values_list('name', flat=True))
    handymen = handyman_choices()
    ctx = {'slots': SLOT_OPTIONS, 'categories': cats, 'values': {}, 'errors': {}, 'service_areas': areas, 'handymen': handymen}
    if request.method == 'POST':
        v = {k: request.POST.get(k, '').strip() for k in (
            'service_category', 'region', 'handyman', 'title', 'problem_description', 'service_address',
            'contact_name', 'contact_phone', 'preferred_date', 'preferred_slot', 'access_notes',
            'materials_provider')}
        err = {}
        for k, msg in (('service_category', 'Choose a category.'), ('region', 'Choose your region.'),
                       ('title', 'Give your request a short title.'),
                       ('problem_description', 'Describe the issue.'), ('service_address', 'Enter the service address.'),
                       ('contact_name', 'Enter a contact name.'), ('contact_phone', 'Enter a contact number.'),
                       ('preferred_slot', 'Choose a session.')):
            if not v[k]:
                err[k] = msg
        if v['contact_phone'] and len(re.sub(r'\D', '', v['contact_phone'])) < 8:
            err['contact_phone'] = 'Enter a valid phone number.'
        if v['materials_provider'] not in dict(ServiceRequest.MATERIALS_CHOICES):
            err['materials_provider'] = 'Tell us who will provide the materials.'
        if v['preferred_slot'] and v['preferred_slot'] not in _SLOT:
            err['preferred_slot'] = 'Choose a session.'
        pd = None
        try:
            pd = date.fromisoformat(v['preferred_date'])
            if pd < date.today():
                err['preferred_date'] = 'Choose a date from today onwards.'
        except ValueError:
            err['preferred_date'] = 'Choose a preferred date.'
        chosen = next((h for h in handymen if h['id'] == v['handyman']), None)
        if not v['handyman']:
            err['handyman'] = 'Choose a handyman.'
        elif chosen is None and v['handyman'].isdigit() and job_limit_reached(User(pk=int(v['handyman']))):
            err['handyman'] = 'That handyman is fully booked right now. Choose another.'
        elif chosen is None and v['handyman'].isdigit() and is_paused(v['handyman']):
            err['handyman'] = 'That handyman is not taking new jobs right now. Choose another.'
        elif (chosen is None or v['service_category'] not in chosen['categories']
                or v['region'] not in chosen['regions']):
            err['handyman'] = 'That handyman is not available for this category and region. Choose another.'
        elif pd and not available_on(chosen['availability_code'], pd):
            err['handyman'] = (f"{chosen['name']} usually works {chosen['availability'].lower()}, so cannot "
                               f"take a {pd:%A}. Choose another date or handyman.")
        files = request.FILES.getlist('attachments')                      # NEW
        photo_error = check_photos(files)                                 # NEW
        if photo_error:                                                   # NEW
            err['attachments'] = photo_error + ' Please choose your photos again.'   # NEW
        if err:
            ctx.update(values=v, errors=err, form_error='Please fix the highlighted fields.')
            return render(request, 'customer/new_request.html', ctx)
        desc = v['title'] + '\n\n' + v['problem_description']
        if v['access_notes']:
            desc += f"\nAccess notes: {v['access_notes']}"
        try:                                                              # NEW: the request and its photos together
            with transaction.atomic():
                sr = ServiceRequest.objects.create(
                    customer=request.user, chosen_handyman=chosen['user'],
                    service_category=v['service_category'], problem_description=desc,
                    service_address=v['service_address'], contact_name=v['contact_name'], contact_phone=v['contact_phone'],
                    contact_email=request.user.email, preferred_date=pd, preferred_slot=v['preferred_slot'],
                    materials_provider=v['materials_provider'])
                send_request(sr, customer_url=reverse('customer_portal:request_submitted', args=[sr.pk]))
                save_photos(sr, files)
        except ValidationError as error:          # e.g. the handyman became fully booked while the form was open
            ctx.update(values=v, errors={'handyman': ' '.join(error.messages)},
                       form_error='Please fix the highlighted fields.')
            return render(request, 'customer/new_request.html', ctx)
        except OSError:                                                   # NEW
            ctx.update(values=v, form_error='Your request was not sent.',
                       errors={'attachments': 'Your photos could not be saved. Please choose them again and try again.'})
            return render(request, 'customer/new_request.html', ctx)
        return redirect(reverse('customer_portal:request_submitted', args=[sr.pk]) + '?sent=1')
    ctx['initial_category'] = request.GET.get('category', '')
    ctx['values'] = {'contact_name': request.user.get_full_name(), 'contact_phone': request.user.phone, 'service_address': request.user.address,
                     'region': request.user.region.name if request.user.region else '',
                     'handyman': request.GET.get('handyman', '')}
    return render(request, 'customer/new_request.html', ctx)

@role_required('customer')
@one_pool()
def request_submitted(request, pk):
    """The customer's request page: details, where it stands, and choosing another handyman when allowed."""
    sr = get_object_or_404(ServiceRequest, pk=pk, customer=request.user)
    offer = _latest_offer(sr)
    label, tone = _progress(sr, offer)
    body = (sr.problem_description or '').split('\n\n', 1)
    text = body[1] if len(body) > 1 else body[0]
    notes = re.search(r'\nAccess notes: (.*)\Z', text, re.S)
    plan = cancel_plan(sr)
    replacing = bool(offer and offer.status in (Offer.STATUS_REJECTED, Offer.STATUS_ENDED)
                     and sr.status != 'cancelled' and already_paid(sr))
    chosen = sr.chosen_handyman
    name = (chosen.get_full_name() or chosen.username) if chosen else 'your handyman'
    choose = can_choose_another(sr)
    stuck = bool(choose and no_other_handyman(sr))        # nobody else can be offered it (bookings/waiting.py)
    submitted = timezone.localtime(sr.created_at).strftime('%B %d, %Y at %I:%M %p')
    req = { 'pk': sr.pk, 'photos': sr.attachments.all(), 'handyman': name if chosen else '',
            'access_notes': notes.group(1) if notes else '',
            'reference': sr.reference, 'title': _title(sr), 'status_label': label, 'status_tone': tone,
            'description': re.split(r'\n+(?=Service type: |Access notes: )', text)[0], 'category': sr.service_category,
            'address': sr.service_address, 'submitted_at': submitted,
            'answer_note': offer.response_note if offer and offer.status == Offer.STATUS_REJECTED else '',
            'preferred_visit': f"{_fmt(sr.preferred_date)} · {_SLOT.get(sr.preferred_slot, '')}" if sr.preferred_date else ''}
    others = ServiceRequest.objects.filter(customer=request.user).exclude(pk=sr.pk)[:5]
    inspection = _inspection(sr)
    handymen = other_handymen(sr) if choose and not stuck else []
    region, covered = region_of(sr), sorted({r for h in handymen for r in h['regions']})
    elsewhere = covered if handymen and region and region not in covered else []       # only other regions have somebody
    return render(request, 'customer/request_submitted.html', {
        'req': req, 'record': sr, 'requests': [_row(r) for r in others],
        'heading': _heading(sr, offer, replacing),
        'banner': _banner(sr, offer, name, choose, request.GET.get('sent') == '1', replacing, inspection, stuck),
        'inspection': inspection,
        'steps': _steps(sr, offer, name, submitted, replacing, stuck),
        'can_cancel': plan.allowed, 'cancel_help_url': cancel_help_url(plan),
        'can_choose': choose and not stuck, 'no_other': stuck, 'waited': bool(choose and offer and offer.status == Offer.STATUS_SENT),
        'watching': stuck and is_watching(sr), 'other_days': stuck and only_other_days(sr),
        'handymen': handymen, 'own_region': region, 'elsewhere': elsewhere, 'category': sr.service_category or 'Any',
        'regions': ServiceArea.objects.filter(is_active=True).values_list('name', flat=True), 'region': '' if elsewhere else region,
        'response_hours': settings.HANDYMAN_RESPONSE_HOURS})


def _heading(sr, offer, replacing=False):
    """The page heading, matching where the request stands."""
    if sr.status == 'cancelled':
        return 'This request was cancelled.'
    if sr.status == 'completed':
        return 'This job is complete.'
    if replacing:
        return 'We are finding you another handyman.'
    if offer and offer.status == Offer.STATUS_REJECTED:
        return 'This handyman declined your request.'
    if offer and offer.status == Offer.STATUS_ENDED:
        return 'Your request needs another handyman.'
    return 'Your request is in good hands.'


def _inspection(sr):
    """The Inspection box: what the handyman asked for, and the customer's answer. None when there is nothing to show."""
    ask = latest_inspection(sr)
    if ask is None:
        return None
    name = ask.handyman.get_full_name() or ask.handyman.username
    can_answer = can_answer_inspection(ask)
    if ask.status == ask.REQUESTED and not can_answer:
        return None                                  # cancelled or already quoted before the customer answered
    visited = sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION, status=Appointment.STATUS_COMPLETED).exists()
    tone, note = {
        ask.REQUESTED: ('warn', f'{name} needs to see the job before giving you a price.'),
        ask.ACCEPTED: ('ok', 'You accepted this visit and its fee.' + (' The visit is done.' if visited else
                       ' The fee was refunded, so there will be no visit.' if fee_refunded(sr) else '')),
        ask.DECLINED: ('info', 'You declined this visit.' + (f' {name} can still send you a quotation without it.' if not _shown_quote(sr) else '')),
        ask.CLOSED: ('info', f'The visit is not needed any more: {name} can price the job without it.'),
    }[ask.status]
    return {'pk': ask.pk, 'reason': ask.reason, 'can_answer': can_answer, 'status': ask.status,
            'fee': inspection_fee() if ask.fee is None else ask.fee, 'tone': tone, 'note': note,
            'label': 'Waiting for your answer' if can_answer else
                     {ask.ACCEPTED: 'Accepted', ask.DECLINED: 'Declined'}.get(ask.status, ask.get_status_display())}


def _banner(sr, offer, name, choose, just_sent, replacing=False, inspection=None, stuck=False):
    """The top message: tone ('ok' green, 'warn' amber, 'bad' red), icon, title, text."""
    if sr.status == 'cancelled':
        refunds = Refund.objects.filter(invoice__request=sr, reason=Refund.CANCELLED_JOB).exclude(status=Refund.CANCELLED)
        text = 'Start a new request whenever you are ready.'
        if refunds:
            total = sum(r.amount for r in refunds)
            sent = all(r.status == Refund.COMPLETED for r in refunds)
            text = f'MUR {total:,.2f} was refunded to you.' if sent else f'Your refund of MUR {total:,.2f} is being processed.'
        money = cancelled_summary(sr)
        if money['waits']:
            text = 'We are checking the material receipts. Your refund is worked out right after.'
        elif money['open'] and not refunds:
            text = f"We are checking what happens to the MUR {money['open']:,.2f} you paid. We will tell you."
        for label, amount, note in money['kept']:
            text += f' MUR {amount:,.2f} is not refunded: {label[0].lower() + label[1:]}.' + (f' {note}' if note else '')
        return {'tone': 'bad', 'icon': 'i-x-circle', 'title': 'This request was cancelled', 'text': text,
                **({'action': ('See my refund', reverse('payments:payment_history'))} if refunds else {})}
    if sr.status == 'completed':
        return {'tone': 'ok', 'icon': 'i-check', 'title': 'Job completed', 'text': 'Thanks for using HandyConnect.'}
    if replacing:
        why = (f'You declined the price of {name}.' if offer.end_reason == Offer.END_PRICE else
               f'{name} did not send a price in time.' if offer.end_reason == Offer.END_NO_QUOTATION else f'{name} cannot do this job.')
        return {'tone': 'warn', 'icon': 'i-clock', 'title': 'We are finding you another handyman',
                'text': f'{why} Your payment is safe. The next handyman sends you his own price: what you paid counts '
                        'towards it, so you pay only the difference or get it back.'}
    if sr.status == 'booked':
        return {'tone': 'ok', 'icon': 'i-calendar', 'title': 'Your service is booked', 'text': 'See Appointments for the date and time.'}
    if offer and offer.status == Offer.STATUS_ACCEPTED:
        q = _shown_quote(sr)
        if q and q.status == 'sent' and already_paid(sr):
            return {'tone': 'warn', 'icon': 'i-alert', 'title': 'Your new price is ready',
                    'text': f'{name} has sent his price. What you already paid counts towards it. Review it to see what changes.',
                    'action': ('Review the new price', reverse('payments:quotation_detail', args=[q.pk]))}
        if q and q.status == 'cancelled' and already_paid(sr):
            return {'tone': 'ok', 'icon': 'i-check', 'title': f'{name} accepted your request',
                    'text': 'He sends you his own price next. What you already paid counts towards it: you pay only the '
                            'difference, or get it back.'}
        if q and q.status == 'sent':
            return {'tone': 'warn', 'icon': 'i-alert', 'title': 'Your quotation is ready',
                    'text': f'{name} has sent a fixed MUR price. Review it and accept it to book your visit.',
                    'action': ('Review quotation', reverse('payments:quotation_detail', args=[q.pk]))}
        if q and q.status == 'accepted':
            return {'tone': 'ok', 'icon': 'i-check', 'title': 'Quotation accepted',
                    'text': 'Next, pay offline and we will confirm your appointment.',
                    'action': ('View quotation', reverse('payments:quotation_detail', args=[q.pk]))}
        if inspection and inspection['can_answer']:
            return {'tone': 'warn', 'icon': 'i-alert', 'title': f'{name} asks for an inspection visit',
                    'text': 'Accept or decline it below.', 'action': ('Answer now', '#inspection')}
        return {'tone': 'ok', 'icon': 'i-check', 'title': f'{name} accepted your request',
                'text': 'Your fixed MUR quotation comes next. We will alert you when it is ready.'}
    nobody = 'No other handyman covers this service now. Our team has been told. See below what you can do.'
    if offer and offer.status == Offer.STATUS_REJECTED:
        return {'tone': 'bad', 'icon': 'i-alert', 'title': f'{name} declined your request',
                'text': nobody if stuck else 'Choose another handyman below and we will send it to them straight away.'}
    if offer and offer.status == Offer.STATUS_ENDED:
        return {'tone': 'warn', 'icon': 'i-alert', 'title': f'{name} did not send a quotation in time' if offer.end_reason == Offer.END_NO_QUOTATION
                else f'{name} can no longer do this job',
                'text': f'You have paid nothing for the job. {nobody}' if stuck else
                        'You have paid nothing for the job. Choose another handyman below and we will send it to them straight away.'}
    if stuck:
        return {'tone': 'warn', 'icon': 'i-clock', 'title': f'No answer from {name} yet',
                'text': f'No other handyman is available for this request yet, so it stays with {name}, who can still '
                        'answer it. The office has been told.'}
    if choose:
        return {'tone': 'warn', 'icon': 'i-clock', 'title': f'No answer from {name} yet',
                'text': 'You can wait, or choose another handyman below.'}
    if just_sent:
        return {'tone': 'ok', 'icon': 'i-check', 'title': 'Request submitted successfully',
                'text': f'It has been sent to {name}. Your quotation follows after the handyman accepts.'}
    return {'tone': 'warn', 'icon': 'i-clock', 'title': f'Waiting for {name} to answer',
            'text': 'We will alert you as soon as they accept or decline.'}


def _steps(sr, offer, name, submitted, replacing=False, stuck=False):
    """The timeline. Each step: state 'done' | 'now' | 'todo' | 'bad', title, text."""
    accepted = (bool(offer and offer.status == Offer.STATUS_ACCEPTED) or sr.status in ('booked', 'completed')
                or bool(offer and offer.status == Offer.STATUS_ENDED and sr.status == 'cancelled'))
    q = _shown_quote(sr)
    choose = ('We are asking another handyman.' if replacing else
              'No other handyman is available now.' if stuck else 'Choose another handyman.')
    quoted = bool(q and q.status == 'accepted' and not replacing)          # the next handyman sends his own price
    if accepted:
        answer = ('done', f'{name} accepted', timezone.localtime(offer.responded_at).strftime('%B %d, %Y') if offer and offer.responded_at else 'Accepted')
    elif offer and offer.status == Offer.STATUS_REJECTED:
        answer = ('bad', f'{name} declined', choose)
    elif offer and offer.status == Offer.STATUS_ENDED:
        answer = ('bad', f'You declined the price of {name}' if offer.end_reason == Offer.END_PRICE else
                  f'{name} sent no quotation in time' if offer.end_reason == Offer.END_NO_QUOTATION else f'{name} left the job',
                  choose)
    else:
        answer = ('now', 'Handyman response', f'Waiting for {name} to accept or decline.')
    received = {'state': 'done', 'title': 'Request received', 'text': f'{submitted} · Your details are saved'}
    if sr.status == 'cancelled':
        # Only what already happened, then the cancellation: nothing further is coming
        steps = [received]
        if accepted or (offer and offer.status == Offer.STATUS_REJECTED):
            steps.append({'state': 'done' if accepted else 'bad', 'title': answer[1], 'text': answer[2] if accepted else 'Declined.'})
        if quoted:
            steps.append({'state': 'done', 'title': 'Quotation accepted', 'text': 'Accepted.'})
        steps.append({'state': 'bad', 'title': 'Request cancelled',
                      'text': f"{timezone.localtime(sr.cancelled_at or sr.updated_at).strftime('%B %d, %Y')} · "
                              + (sr.cancel_reason or 'No further steps.')})
        return steps
    return [
        received,
        {'state': answer[0], 'title': answer[1], 'text': answer[2]},
        {'state': 'done' if quoted else ('now' if accepted else 'todo'), 'title': 'Review your quotation',
         'text': 'Accepted.' if quoted else ('Your quotation is ready to review.' if q and q.status == 'sent' else
                                               'Your new handyman sends you his own price.' if replacing else 'You’ll receive an alert when pricing is ready.')},
        {'state': 'done' if sr.status in ('booked', 'completed') else ('now' if quoted else 'todo'),
         'title': 'Confirm your appointment', 'text': 'Accept, pay offline, then await admin confirmation.'},
    ]


# ---------------------------------------------------------------- appointments
@role_required('customer')
def appointments(request):
    """Visits to come first (the next one on top), then past and cancelled ones (the latest on top)."""
    upcoming = Q(appointment_date__gte=timezone.localdate(), status__in=['pending', 'confirmed'])
    qs = in_lists(Appointment.objects.filter(service_request__customer=request.user).select_related('service_request', 'handyman'),
                  'appointments', request.user)
    show = request.GET.get('show')
    if show == 'upcoming':
        qs = qs.filter(upcoming)
    elif show == 'past':
        qs = qs.exclude(upcoming)
    else:
        show = 'all'
    # time_slot sorts by name, so "morning" comes first when it is descending
    qs = (qs.annotate(next_date=Case(When(upcoming, then='appointment_date')), next_slot=Case(When(upcoming, then='time_slot')))
          .order_by(F('next_date').asc(nulls_last=True), F('next_slot').desc(nulls_last=True),
                    '-appointment_date', 'time_slot', '-pk'))
    pager = paginate(request, qs, noun='appointment')
    return render(request, 'customer/appointments.html', {
        'appointments': [_appt_row(a) for a in pager.rows], 'pager': pager, 'show': show,
        'tabs': [('all', 'All'), ('upcoming', 'Upcoming'), ('past', 'Past')]})

@role_required('customer')
@require_POST
def appointment_respond(request, pk):
    appointment = get_object_or_404(Appointment, pk=pk, service_request__customer=request.user)
    action = request.POST.get('action')
    if action not in ('accept', 'reject'):
        messages.error(request, 'Choose accept or decline.')
    else:
        try:
            done = respond_to_appointment(appointment, request.user, action == 'accept')
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            inspection = done.appointment_type == Appointment.TYPE_INSPECTION
            if action == 'reject':
                messages.success(request, 'You declined this date. The administrator will arrange another one.'
                                 if inspection else 'You declined this date. The handyman can propose another one.')
            elif done.status == 'confirmed':
                messages.success(request, 'Date accepted. Your appointment is confirmed.')
            elif inspection:
                messages.success(request, 'Date accepted. Pay the inspection fee to confirm the visit.')
            else:
                messages.success(request, 'Date accepted. HandyConnect will confirm it shortly.')
    return redirect('customer_portal:appointments')


# ---------------------------------------------------------------- notifications
# The tabs of the page. They choose the same rows as _kind() above, but in the database, so a tab covers every page.
_VISIT = (Q(title__icontains='appointment') | Q(title__icontains='visit') | Q(notification_type='appointment')) & ~Q(notification_type='ticket')
_NOTIFICATION_TABS = {
    'all': ('All notifications', Q()),
    'unread': ('Unread', Q(is_read=False)),
    'appointment': ('Appointments', _VISIT),
    'complaint': ('Complaints', Q(notification_type='complaint') & ~_VISIT & ~Q(title__icontains='payment')),
    'ticket': ('Help Centre', Q(notification_type='ticket')),
}


@role_required('customer')
def notifications(request):
    show = request.GET.get('show')
    if show not in _NOTIFICATION_TABS:
        show = 'all'
    pager = paginate(request, request.user.notifications.filter(_NOTIFICATION_TABS[show][1]).order_by('-created_at', '-pk'),
                     noun='notification')
    rows = [{'id': n.pk, 'title': n.title, 'detail': n.message, 'unread': not n.is_read, 'kind': _kind(n),
             'when': timezone.localtime(n.created_at, ZoneInfo('Indian/Mauritius')).strftime('%b %d · %I:%M %p'),
             'url': reverse('customer_portal:notification_open', args=[n.pk]),
             'destination_url': n.url} for n in pager.rows]
    prefs = request.session.get('cp_prefs', {})
    return render(request, 'customer/notifications.html', {
        'notifications': rows, 'prefs': prefs, 'pager': pager, 'show': show,
        'tabs': [(key, label) for key, (label, _) in _NOTIFICATION_TABS.items()]})


@role_required('customer')
@require_POST
def notifications_read_all(request):
    request.user.notifications.filter(is_read=False).update(is_read=True)
    return redirect('customer_portal:notifications')


@role_required('customer')
def notification_open(request, pk):
    n = get_object_or_404(Notification, pk=pk, recipient=request.user)
    if not n.is_read:
        n.is_read = True
        n.save(update_fields=['is_read'])
    return redirect(n.url if n.url.startswith('/') else 'customer_portal:notifications')


# ---------------------------------------------------------------- profile
@role_required('customer')
def profile(request):
    u = request.user
    ctx = {'errors': {}, 'service_areas': list(ServiceArea.objects.filter(is_active=True).values_list('name', flat=True)),
           'prefs': request.session.get('cp_prefs', {})}
    if request.method == 'POST':
        action = request.POST.get('action')
        p = request.POST
        if action == 'profile':
            fn, ln, em, ph = (p.get(k, '').strip() for k in ('first_name', 'last_name', 'email', 'phone'))
            addr, area = p.get('default_address', '').strip(), p.get('service_area', '').strip()
            err = {}
            if not fn:
                err['first_name'] = 'Enter your first name.'
            if not ln:
                err['last_name'] = 'Enter your last name.'
            try:
                validate_email(em)
                if User.objects.filter(email__iexact=em).exclude(pk=u.pk).exists():
                    err['email'] = 'That email is already in use.'
            except ValidationError:
                err['email'] = 'Enter a valid email address.'
            if len(re.sub(r'\D', '', ph)) < 8:
                err['phone'] = 'Enter a valid phone number.'
            if not addr:
                err['default_address'] = 'Enter your default address.'
            if err:
                ctx.update(errors=err, profile=dict(first_name=fn, last_name=ln, email=em, phone=ph, default_address=addr, service_area=area))
            else:
                u.first_name, u.last_name, u.email, u.phone, u.address = fn, ln, em, ph, addr
                u.region = ServiceArea.objects.filter(name=area).first() or u.region
                u.save()
                messages.success(request, 'Profile saved.')
                return redirect('customer_portal:profile')
        elif action == 'password':
            cur, new, conf = p.get('current_password', ''), p.get('new_password', ''), p.get('confirm_password', '')
            err = {}
            if not u.check_password(cur):
                err['current_password'] = 'Your current password is not correct.'
            if len(new) < 8:
                err['new_password'] = 'Use at least 8 characters.'
            if new != conf:
                err['confirm_password'] = 'The passwords do not match.'
            if err:
                ctx['errors'] = err
            else:
                u.set_password(new)
                u.save()
                update_session_auth_hash(request, u)
                messages.success(request, 'Password updated.')
                return redirect('customer_portal:profile')
        elif action == 'preferences':
            request.session['cp_prefs'] = {k: bool(p.get('pref_' + k)) for k in ('requests', 'payments', 'progress', 'email', 'sms', 'news')}
            messages.success(request, 'Preferences saved.')
            return redirect('customer_portal:profile')
    if 'profile' not in ctx:
        ctx['profile'] = dict(first_name=u.first_name, last_name=u.last_name, email=u.email, phone=u.phone,
                              default_address=u.address, service_area=u.region.name if u.region else '')
    return render(request, 'customer/profile.html', ctx)


# ---------------------------------------------------------------- history
def _id_in(text, *prefixes):
    """The number in an ID typed by the customer: "AP-12" or "ap 12" gives 12 for the prefix AP. Else None."""
    found = re.fullmatch(r'(?:%s)[-\s]?(\d{1,9})' % '|'.join(prefixes), text, re.I)
    return int(found.group(1)) if found else None


def _quotation_number(text):
    """A quotation number as it is saved: "qt 1029-2" gives "QT-1029-2". Anything else gives None."""
    found = re.fullmatch(r'QT[-\s]?(\d{1,20}(?:-\d{1,9})?)', text, re.I)
    return f'QT-{found.group(1)}' if found else None

def _appointment_ids(text):
    """Appointment ids a search text points to: the card reference (APT-1024) or the older AP-24."""
    ids = []
    old = _id_in(text, 'AP')
    new = _id_in(text, 'APT')
    if old:
        ids.append(old)
    if new and new > 1000:
        ids.append(new - 1000)
    return ids

def _requests_about(user, text):
    """The customer's requests that a search is about: its words, a quotation number, or an appointment or job ID."""
    quotations = (Quotation.objects.filter(number=_quotation_number(text), request__customer=user)
                  .exclude(status__in=['draft', 'held', 'returned']))          # not sent to the customer yet
    return (Q(reference__icontains=text) | Q(service_category__icontains=text) | Q(problem_description__icontains=text)
            | Q(pk__in=quotations.values('request'))
            | Q(pk__in=Appointment.objects.filter(pk__in=_appointment_ids(text)).values('service_request'))
            | Q(pk__in=Job.objects.filter(reference__iexact=text, service_request__isnull=False).values('service_request')))


@role_required('customer')
def history(request):
    """Three lists, each with its own pages. The search, service and dates apply to all three."""
    user, f = request.user, request.GET
    text, service = ' '.join(f.get('q', '').split()), f.get('service', '')
    services = sorted(set(ServiceCategory.objects.filter(is_active=True).values_list('name', flat=True))
                      | set(user.service_requests.exclude(service_category='').values_list('service_category', flat=True)))
    if service not in services:
        service = ''
    days = {}
    for key in ('from', 'to'):
        try:
            days[key] = date.fromisoformat(f.get(key, ''))
        except ValueError:
            days[key] = None
    start, end = days['from'], days['to']

    reqs = ServiceRequest.objects.filter(customer=user)
    rows = customer_payment_rows(user)
    jobs = Job.objects.filter(customer=user, status=Job.COMPLETED).select_related('review')
    if service:
        reqs = reqs.filter(service_category=service)
        jobs = jobs.filter(Q(service_request__service_category=service) | Q(service_request=None, service_name=service))
        of_service = set(reqs.values_list('reference', flat=True))
        rows = [r for r in rows if r.request_reference in of_service]
    if text:
        # A payment is found by its own ID or bank reference, or by the request it paid for
        about = set(reqs.filter(_requests_about(user, text)).values_list('reference', flat=True))
        direct = [r for r in rows if r.code.lower() == text.lower() or text.lower() in r.reference.lower()]
        reqs = reqs.filter(reference__in=about | {r.request_reference for r in direct})
        rows = [r for r in rows if r in direct or r.request_reference in about]
        jobs = jobs.filter(Q(reference__icontains=text) | Q(service_name__icontains=text) | Q(service_request__in=reqs))
    if start:
        reqs, jobs = reqs.filter(created_at__date__gte=start), jobs.filter(completed_at__date__gte=start)
        rows = [r for r in rows if r.date >= start]
    if end:
        reqs, jobs = reqs.filter(created_at__date__lte=end), jobs.filter(completed_at__date__lte=end)
        rows = [r for r in rows if r.date <= end]

    records_pager = paginate(request, reqs.order_by('-created_at', '-pk'), noun='request', order='Newest first',
                             param='records_page', anchor='history-requests')
    payments_pager = paginate(request, rows, noun='payment', order='Newest first', param='payments_page',
                              anchor='history-payments')
    feedback_pager = paginate(request, jobs.order_by(F('completed_at').desc(nulls_last=True), '-pk'), noun='job',
                              order='Newest first', param='feedback_page', anchor='history-feedback')
    records = []
    for r in records_pager.rows:
        visits = r.appointments.order_by('-appointment_date', '-pk')
        a = visits.exclude(status='cancelled').first() or visits.first()
        row = _row(r)
        records.append({'request_ref': r.reference, 'service': _title(r), 'url': row['url'], 'quotation_label': row['quote_label'],
                        'appointment_label': f"{a.reference} · {a.appointment_date.strftime('%b %d')} {'AM' if a.time_slot == 'morning' else 'PM'}" if a else 'Not confirmed',
                        'progress_label': row['status_label']})

    payments = [{'job_ref': f'{r.request_reference} · {r.code}', 'amount': f'{r.amount:,.0f}',
                 'paid_label': f"{r.date.strftime('%b %d')} · {r.method}",
                 'status_label': 'Paid · Verified' if r.confirmed else 'Awaiting verification',
                 'status_tone': 'ok' if r.confirmed else 'wait'}
                for r in payments_pager.rows]
    feedback = []
    for j in feedback_pager.rows:
        rv = getattr(j, 'review', None)
        feedback.append({'job_ref': j.reference, 'eligibility': f"Completed {j.completed_at.strftime('%b %d')}" if j.completed_at else 'Completed',
                         'feedback_label': 'Submitted privately' if rv else 'Share feedback',
                         'url': '' if rv else reverse('reviews:submit_review', args=[j.pk])})
    return render(request, 'customer/history.html', {
        'slots': SLOT_OPTIONS, 'f': f, 'service': service, 'services': services, 'filtered': bool(text or service or start or end),
        'wrong_dates': bool(start and end and end < start),
        'records': records, 'payments': payments, 'feedback': feedback,
        'records_pager': records_pager, 'payments_pager': payments_pager, 'feedback_pager': feedback_pager})


# ---------------------------------------------------------------- dashboard data (used by dashboard.views.customer_dashboard)
def dashboard_context(user):
    reqs = ServiceRequest.objects.filter(customer=user)
    open_reqs = reqs.exclude(status__in=['completed', 'cancelled'])
    appts = Appointment.objects.filter(service_request__customer=user, status__in=['pending', 'confirmed'],
                                       appointment_date__gte=date.today()).select_related('service_request', 'handyman')
    nxt = appts.first()
    next_appt = None
    if nxt:
        r = _appt_row(nxt)
        next_appt = {'title': r['title'], 'status_label': r['status_label'], 'status_tone': r['status_tone'],
                     'provider_name': r['provider_name'], 'provider_initials': r['provider_initials'],
                     'date': r['date'], 'session': r['session'], 'address': r['address'],
                     'url': reverse('customer_portal:appointments')}
    updates = [{'title': n.title, 'detail': n.message, 'status_label': '', 'status_tone': 'info'}
               for n in user.notifications.all()[:3]]
    return {
        'first_name': user.first_name,
        'active_count': open_reqs.count(),
        'quote_ready_count': sum(1 for r in open_reqs if r.quotations.filter(status='sent').exists()),
        'upcoming_count': appts.count(),
        'next_visit': f"{nxt.appointment_date.strftime('%b %d')} · {nxt.get_time_slot_display()}" if nxt else '',
        'completed_count': reqs.filter(status='completed').count(),
        'feedback_count': user.submitted_reviews.count(),
        'recent_requests': [_row(r) for r in reqs[:4]],
        'updates': updates,
        'next_appointment': next_appt,
        'categories': list(ServiceCategory.objects.filter(is_active=True).values_list('name', flat=True)),
        'regions': list(ServiceArea.objects.filter(is_active=True).values_list('name', flat=True)),
    }
