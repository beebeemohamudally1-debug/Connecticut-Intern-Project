"""Admin appointment pages and actions backed by bookings.Appointment."""
import calendar
from datetime import date, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from archive.services import in_lists
from bookings.models import Appointment, AppointmentEvent, ServiceRequest, ServiceRequestAssignment
from bookings.services import (
    can_complete_inspection, cancel_appointment, complete_inspection, confirm_appointment,
    create_appointment_proposal, latest_inspection,
    propose_reschedule, service_payment_readiness,
)
from bookings.slots import SLOT_HOURS, slot_text
from dashboard.permissions import role_required
from jobs.models import Job
from payments.inspection_fee import covers_fee, fee_refunded, live_invoice
from payments.models import Invoice, Quotation, inspection_fee

from .admin_views import _initials, _person_name
from .paging import filter_rows, paginate
from .row_actions import back, invoice_notes

SLOT_TIMES = {slot: slot_text(slot, ' - ') for slot in SLOT_HOURS}
TYPE_LABEL = {Appointment.TYPE_INSPECTION: 'Inspection', Appointment.TYPE_SERVICE: 'Service'}


def _ref(a):
    return a.reference


def _when(a):
    return f'{a.appointment_date:%d %b %Y} · {a.get_time_slot_display()}'


def _conflict(handyman, day, slot, exclude=None):
    """A confirmed appointment of the same handyman in the same date and slot (the model's rule)."""
    qs = Appointment.objects.filter(handyman=handyman, appointment_date=day, time_slot=slot,
                                    status=Appointment.STATUS_CONFIRMED)
    if exclude:
        qs = qs.exclude(pk=exclude.pk)
    return qs.select_related('service_request').first()


def _payment_checks(sr):
    """Quotation and payment checks for a service appointment (FR-A-9 part C).

    The labour quotation must be accepted and paid; a material quotation, if there is one,
    must be accepted and paid too. The quotations are the ones bookings.services.service_payment_readiness
    checks, so a Service Quotation (labour and materials together) counts as the service quotation here too.
    """
    quotes = list(sr.quotations.exclude(status__in=[Quotation.CANCELLED, Quotation.DECLINED, Quotation.EXPIRED,
                                                Quotation.REPLACED])
                  .select_related('payment').order_by('-created_at')) if sr else []
    labour = next((q for q in quotes if q.quotation_type == Quotation.LABOUR), None)
    material = next((q for q in quotes if q.quotation_type == Quotation.MATERIAL), None)
    readiness = service_payment_readiness(sr) if sr else {'labour': None, 'material': None, 'ready': False}
    labour, material = readiness['labour'], readiness['material']

    def state(q, needed):
        if not q:
            return ('Not issued', False) if needed else ('Not needed', True)
        if q.status != Quotation.ACCEPTED:
            return (q.get_status_display(), False)
        return ('Accepted', True)

    def paid(q, needed):
        if not q:
            return ('-', not needed)
        return ('Received', True) if q.is_paid else ('Not yet received', False)

    rows = [
        ('Service quotation', *state(labour, True)),
        ('Material quotation', *state(material, False)),
        ('Labour payment', *paid(labour, True)),
        ('Material payment', *paid(material, False)),
    ]
    ready = readiness['ready']
    rows.append(('Full payment', 'Received' if ready else 'Not received', ready))
    return {'rows': [{'label': l, 'value': v, 'ok': ok} for l, v, ok in rows], 'ready': ready,
            'labour': labour, 'material': material}


def _row(a):
    sr = a.service_request
    return {
        'record': a, 'pk': a.pk, 'ref': _ref(a), 'request_ref': sr.reference, 'service': sr.service_category,
        'type': a.appointment_type, 'type_label': TYPE_LABEL[a.appointment_type],
        'customer': _person_name(sr.customer), 'handyman': _person_name(a.handyman),
        'date': a.appointment_date, 'slot': a.get_time_slot_display(), 'slot_key': a.time_slot,
        'status': a.status, 'status_label': a.get_status_display(),
        # pending and the date has passed: it was never confirmed
        'overdue': a.status == Appointment.STATUS_PENDING and a.appointment_date < timezone.localdate(),
        'url': reverse('accounts_admin:appointment_detail', args=[a.pk]),
    }


def _row_actions(row):
    """Reschedule and Cancel from the list, with the same rules as the appointment page: only a pending or
    confirmed appointment, and a service visit cannot be moved or cancelled once work started
    (propose_reschedule, cancel_appointment)."""
    a = row['record']
    if a.status not in (Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED):
        return []
    notes, blocked, fixed = [], '', ''
    if a.appointment_type == Appointment.TYPE_SERVICE:
        job = (Job.objects.filter(service_request=a.service_request).exclude(status=Job.CANCELLED)
               .order_by('-created_at').first())
        if job and job.status in (Job.IN_PROGRESS, Job.ON_HOLD, Job.COMPLETED):
            blocked = 'Work on this job has already started, so the appointment cannot be cancelled.'
            if a.status == Appointment.STATUS_CONFIRMED and job.handyman_id == a.handyman_id:
                fixed = 'Work on this job has already started, so the appointment cannot be rescheduled.'
        elif job:
            notes = [f'Job {job.reference} is cancelled too, and the request goes back to scheduling.',
                     'Money already paid is not refunded automatically: record a refund on the invoice if needed.']
    else:
        fee = live_invoice(a.service_request)
        notes = invoice_notes([fee] if fee else [], visit=True)
    acts = [{'label': 'Reschedule', 'tone': 'warn', 'title': f'Reschedule {row["ref"]}?', 'blocked': fixed,
             'link': row['url'], 'link_label': 'Open appointment'} if fixed else
            {'label': 'Reschedule', 'tone': 'warn', 'href': reverse('accounts_admin:appointment_reschedule', args=[a.pk])}]
    acts.append({'label': 'Cancel', 'tone': 'bad', 'url': reverse('accounts_admin:appointment_cancel', args=[a.pk]),
                 'title': f'Cancel {row["ref"]}?', 'confirm': 'Cancel appointment', 'cancel_label': 'Keep appointment', 'notes': notes,
                 'blocked': blocked, 'link': row['url'] if blocked else '', 'link_label': 'Open appointment',
                 'reason': 'required', 'reason_label': 'Reason (sent to the customer and handyman)', 'reason_max': 300,
                 'text': f'{row["type_label"]} on {a.appointment_date:%d %b %Y} ({row["slot"]}) is cancelled.'})
    return acts


def _all():
    return (Appointment.objects.select_related('service_request', 'service_request__customer', 'handyman')
            .order_by('-appointment_date', 'time_slot'))


@role_required('admin')
def appointments(request):
    """Manage Appointments: every appointment, newest date first."""
    rows = [_row(a) for a in in_lists(_all(), 'appointments', request.user)]      # the archived ones are on the Archive page
    shown = filter_rows(request, rows, search=('ref', 'request_ref', 'customer', 'handyman', 'service'),
                        exact={'type': 'type', 'status': 'status', 'handyman': 'handyman'})
    today, when = timezone.localdate(), request.GET.get('date', '')
    keep = {'today': lambda d: d == today, 'week': lambda d: today <= d <= today + timedelta(days=7),
            'upcoming': lambda d: d >= today, 'past': lambda d: d < today}.get(when)
    if keep:
        shown = [r for r in shown if keep(r['date'])]
    pager = paginate(request, shown, noun='appointment', order='Newest date first')
    for r in pager.rows:
        r['actions'] = _row_actions(r)                   # Reschedule / Cancel (section 6.12)
    page = {
        'rows': pager.rows,
        'counts': {'all': len(rows),
                   'inspection': sum(1 for r in rows if r['type'] == Appointment.TYPE_INSPECTION),
                   'service': sum(1 for r in rows if r['type'] == Appointment.TYPE_SERVICE)},
        'handymen': sorted({r['handyman'] for r in rows}),
        'schedule_inspection': reverse('accounts_admin:appointment_schedule', args=['inspection']),
        'schedule_service': reverse('accounts_admin:appointment_schedule', args=['service']),
    }
    return render(request, 'bookings/admin_appointments.html', {'page': page, 'pager': pager, 'any_rows': bool(rows)})


@role_required('admin')
def appointment_calendar(request):
    """Appointment Calendar: month, week or day (?view=month|week|day&date=YYYY-MM-DD)."""
    view = request.GET.get('view', 'month')
    if view not in ('month', 'week', 'day'):
        view = 'month'
    try:
        focus = date.fromisoformat(request.GET.get('date', ''))
    except ValueError:
        focus = timezone.localdate()

    if view == 'month':
        weeks = calendar.Calendar(firstweekday=0).monthdatescalendar(focus.year, focus.month)
        start, end = weeks[0][0], weeks[-1][-1]
        prev_day = (focus.replace(day=1) - timedelta(days=1)).replace(day=1)
        next_day = (focus.replace(day=28) + timedelta(days=4)).replace(day=1)
        title = f'{focus:%B %Y}'
    elif view == 'week':
        start = focus - timedelta(days=focus.weekday())
        end = start + timedelta(days=6)
        weeks = [[start + timedelta(days=i) for i in range(7)]]
        prev_day, next_day = start - timedelta(days=7), start + timedelta(days=7)
        title = f'{start:%d %b} – {end:%d %b %Y}'
    else:
        start = end = focus
        weeks = [[focus]]
        prev_day, next_day = focus - timedelta(days=1), focus + timedelta(days=1)
        title = f'{focus:%A %d %B %Y}'

    by_day = {}
    for a in _all().filter(appointment_date__range=(start, end)).exclude(status=Appointment.STATUS_CANCELLED):
        by_day.setdefault(a.appointment_date, []).append(_row(a))
    for items in by_day.values():
        items.sort(key=lambda r: r['slot_key'] != 'morning')

    today = timezone.localdate()
    grid = [[{'date': d, 'in_month': view != 'month' or d.month == focus.month, 'today': d == today,
              'items': by_day.get(d, [])} for d in week] for week in weeks]
    base = reverse('accounts_admin:appointment_calendar')
    page = {
        'view': view, 'title': title, 'grid': grid, 'focus': focus,
        'prev_url': f'{base}?view={view}&date={prev_day.isoformat()}',
        'next_url': f'{base}?view={view}&date={next_day.isoformat()}',
        'today_url': f'{base}?view={view}',
        'view_urls': {v: f'{base}?view={v}&date={focus.isoformat()}' for v in ('month', 'week', 'day')},
        'list_url': reverse('accounts_admin:appointments'),
        'slots': [('morning', 'Morning'), ('afternoon', 'Afternoon')],
    }
    return render(request, 'bookings/admin_appointment_calendar.html', {'page': page})


def _history(a):
    events = list(a.events.select_related('actor'))
    if events:
        labels = dict(AppointmentEvent.EVENT_CHOICES)
        return [{'label': labels[event.event_type] + (f' by {_person_name(event.actor)}' if event.actor else ''),
                 'when': event.created_at, 'done': True,
                 'stop': event.event_type == AppointmentEvent.CANCELLED,
                 'detail': event.detail} for event in events]
    steps = [{'label': 'Appointment created', 'when': a.created_at, 'done': True}]
    if a.confirmed_at:
        steps.append({'label': f'Confirmed by {_person_name(a.confirmed_by)}', 'when': a.confirmed_at, 'done': True})
    elif a.status == Appointment.STATUS_PENDING:
        steps.append({'label': 'Waiting for the customer to agree, then confirm', 'when': None, 'done': False})
    if a.status == Appointment.STATUS_CANCELLED:
        steps.append({'label': 'Cancelled', 'when': a.updated_at, 'done': True, 'stop': True,
                      'detail': a.cancellation_reason})
    if a.status == Appointment.STATUS_COMPLETED:
        steps.append({'label': 'Completed', 'when': a.updated_at, 'done': True})
    return steps


def _inspection_fee(sr, back):
    """The inspection fee invoice (payments team) of a request: one check row plus the buttons.
    back = the page the invoice pages return to after saving (?next=)."""
    ask = latest_inspection(sr) if sr else None
    fee = ask.fee if ask and ask.fee is not None else inspection_fee()       # the fee the customer agreed to
    inv = (Invoice.objects.filter(request=sr, invoice_type=Invoice.INSPECTION).exclude(status=Invoice.CANCELLED)
           .prefetch_related('receipts').order_by('-pk').first()) if sr else None
    nxt = '?' + urlencode({'next': back})
    row = {'label': f'Inspection fee (MUR {inv.total_amount if inv else fee:,.2f})', 'ok': False, 'value': 'No invoice yet'}
    out = {'row': row, 'issue_url': '', 'pay_url': ''}
    if not inv:
        out['issue_url'] = reverse('payments:inspection_invoice_issue', args=[sr.pk]) + nxt if sr else ''
    elif inv.status == Invoice.PAID and not covers_fee(inv):
        row['value'] = f'{inv.number} partly refunded'
    elif inv.status == Invoice.PAID:
        receipt = getattr(inv, 'receipt', None)
        row.update(ok=True, value=f'Paid · {receipt.number}' if receipt else 'Paid')
    else:
        row['value'] = (f'{inv.number} · {inv.status_label}' if inv.nothing_due       # a cancelled job: nothing is owed
                        else f'{inv.number} issued · due {inv.due_date:%d %b %Y}')
        if not inv.refuses_payments:
            out['pay_url'] = reverse('payments:invoice_record_payment', args=[inv.pk]) + nxt
    return out


def _fee_paid(a):
    """An inspection is confirmed only once its fee invoice is paid (payments team's rule: "Your appointment
    is set once the administrator records your payment as cleared")."""
    return a.appointment_type != Appointment.TYPE_INSPECTION or _inspection_fee(a.service_request, '')['row']['ok']


@role_required('admin')
def appointment_detail(request, pk):
    """Appointment Details, with the Confirm, Reschedule and Cancel pop-ups."""
    a = get_object_or_404(_all(), pk=pk)
    sr = a.service_request
    conflict = _conflict(a.handyman, a.appointment_date, a.time_slot, exclude=a)
    checks = _payment_checks(sr) if a.appointment_type == Appointment.TYPE_SERVICE else None
    fee = _inspection_fee(sr, request.get_full_path()) if a.appointment_type == Appointment.TYPE_INSPECTION else None
    # Confirmed or completed service appointment: its job on Work Progress
    job = (Job.objects.filter(service_request=sr).order_by('-pk').first()
           if a.appointment_type == Appointment.TYPE_SERVICE
           and a.status in (Appointment.STATUS_CONFIRMED, Appointment.STATUS_COMPLETED) else None)
    page = {
        **_row(a),
        'service_address': sr.service_address or '-', 'notes': a.notes,
        'customer_email': sr.customer.email or sr.contact_email or '-',
        'customer_phone': sr.contact_phone or getattr(sr.customer, 'phone', '') or '-',
        'customer_initials': _initials(sr.customer), 'handyman_initials': _initials(a.handyman),
        'preferred': f'{sr.preferred_date:%d %b %Y} · {sr.get_preferred_slot_display()}' if sr.preferred_date else '-',
        'when': _when(a), 'slot_time': SLOT_TIMES.get(a.time_slot, ''),
        'checks': checks,
        'fee': fee,
        'job_url': reverse('accounts_admin:work_progress_job', args=[job.pk]) if job else '',
        'customer_response': a.customer_response,
        'customer_response_label': a.get_customer_response_display(),
        'cancellation_reason': a.cancellation_reason,
        'quotation_url': reverse('payments:quotation_detail_admin', args=[checks['labour'].pk]) if checks and checks['labour'] else '',
        'history': _history(a),
        'conflict': {'ref': _ref(conflict), 'request_ref': conflict.service_request.reference} if conflict else None,
        'can_change': a.status in (Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED),
        'can_confirm': (a.status == Appointment.STATUS_PENDING
                        and a.customer_response == Appointment.CUSTOMER_ACCEPTED
                        and not conflict and (not checks or checks['ready'])
                        and (not fee or fee['row']['ok'])),
        'show_confirmed': request.GET.get('confirmed') == '1' and a.status == Appointment.STATUS_CONFIRMED,
        'done_url': reverse('accounts_admin:appointment_done', args=[a.pk]) if can_complete_inspection(a) else '',
        'confirm_url': reverse('accounts_admin:appointment_confirm', args=[a.pk]),
        'cancel_url': reverse('accounts_admin:appointment_cancel', args=[a.pk]),
        'reschedule_url': reverse('accounts_admin:appointment_reschedule', args=[a.pk]),
        'list_url': reverse('accounts_admin:appointments'),
    }
    history_pager = paginate(request, page['history'], noun='step', param='history_page', anchor='history')
    page['history'] = history_pager.rows
    return render(request, 'bookings/admin_appointment_detail.html', {'page': page, 'history_pager': history_pager})


def _eligible_requests(kind):
    """Requests that can get this kind of appointment: a handyman has accepted the request; for a
    service appointment, the service quotation is accepted (ready = both quotations fully paid)."""
    taken = _scheduled(kind)
    accepted = (ServiceRequestAssignment.objects.filter(status=ServiceRequestAssignment.STATUS_ACCEPTED)
                .values_list('service_request_id', flat=True))
    qs = (ServiceRequest.objects.filter(pk__in=accepted).exclude(status__in=['cancelled', 'completed'])
          .select_related('customer').order_by('-created_at'))
    out = []
    for sr in qs:
        if sr.pk in taken:
            continue              # already has a pending or confirmed appointment of this kind
        if kind == Appointment.TYPE_SERVICE:
            checks = _payment_checks(sr)
            if not checks['labour'] or checks['labour'].status != Quotation.ACCEPTED:
                continue          # no accepted service quotation yet
            out.append((sr, checks['ready']))
        else:
            ask = latest_inspection(sr)
            if ask and ask.status == ask.ACCEPTED and not fee_refunded(sr):   # asked for and accepted, fee not refunded
                out.append((sr, True))
    return out


def _scheduled(kind):
    """Requests that already have a pending or confirmed appointment of this kind (request id -> appointment)."""
    active = Appointment.objects.filter(appointment_type=kind,
                                        status__in=[Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED])
    return {a.service_request_id: a for a in active}


def _handymen(sr):
    return [a.handyman for a in sr.handyman_responses.filter(status=ServiceRequestAssignment.STATUS_ACCEPTED)
            .select_related('handyman')] if sr else []


def _busy(handymen):
    """Confirmed bookings of these handymen from today on (for the conflict check in the browser)."""
    return [{'handyman': a.handyman_id, 'date': a.appointment_date.isoformat(), 'slot': a.time_slot, 'ref': _ref(a)}
            for a in Appointment.objects.filter(handyman__in=handymen, status=Appointment.STATUS_CONFIRMED,
                                                appointment_date__gte=timezone.localdate())]


@role_required('admin')
def appointment_schedule(request, kind):
    """Schedule Inspection / Service Appointment (?request=<id> picks the service request)."""
    if kind not in (Appointment.TYPE_INSPECTION, Appointment.TYPE_SERVICE):
        return redirect('accounts_admin:appointments')
    sr = ServiceRequest.objects.filter(pk=request.GET.get('request') or request.POST.get('request')).select_related('customer').first()
    handymen = _handymen(sr)
    checks = _payment_checks(sr) if sr and kind == Appointment.TYPE_SERVICE else None
    existing = _scheduled(kind).get(sr.pk) if sr else None
    blocked = bool(checks and not checks['ready'])
    # Inspection: the visit can be proposed now; it is confirmed once the fee invoice is paid (payments team's rule)
    fee = _inspection_fee(sr, request.get_full_path()) if sr and kind == Appointment.TYPE_INSPECTION else None
    ask = latest_inspection(sr) if fee else None
    # Why this request cannot have an inspection now ('' = it can)
    not_ready = ''
    if fee and not existing and ask and ask.status == ask.ACCEPTED and fee_refunded(sr):
        not_ready = 'The inspection fee was refunded, so a new visit cannot be scheduled. The handyman can quote without a visit.'
    elif fee and not existing and not (ask and ask.status == ask.ACCEPTED):
        not_ready = (
            'This request is closed.' if sr.status in ('cancelled', 'completed') else
            'The handyman has not asked for an inspection.' if ask is None else
            'Waiting for the customer to accept or decline the inspection.' if ask.status == ask.REQUESTED else
            'The customer declined the inspection. The handyman can quote without a visit.' if ask.status == ask.DECLINED else
            'The handyman sent a quotation without waiting for the visit.')
    form = {'handyman': '', 'date': '', 'slot': '', 'notes': ''}
    conflict = None

    if request.method == 'POST' and not_ready:
        messages.error(request, not_ready)
    elif request.method == 'POST' and sr and not blocked and not existing:
        form = {k: request.POST.get(k, '').strip() for k in form}
        handyman = next((h for h in handymen if str(h.pk) == form['handyman']), None)
        try:
            day = date.fromisoformat(form['date'])
        except ValueError:
            day = None
        if not handyman or not day or form['slot'] not in SLOT_TIMES:
            messages.error(request, 'Choose the handyman, the date and the time slot.')
        elif day < timezone.localdate():
            messages.error(request, 'The date cannot be in the past.')
        else:
            clash = _conflict(handyman, day, form['slot'])
            if clash:
                conflict = {'handyman': _person_name(handyman), 'requested': f'{day:%d %b %Y} · {form["slot"].title()}',
                            'ref': _ref(clash), 'booked': _when(clash), 'request_ref': clash.service_request.reference}
            else:
                try:
                    appointment = create_appointment_proposal(
                        service_request=sr, handyman=handyman, appointment_type=kind,
                        day=day, slot=form['slot'], notes=form['notes'], actor=request.user,
                    )
                except ValidationError as error:
                    messages.error(request, ' '.join(error.messages))
                else:
                    invoice = live_invoice(sr) if kind == Appointment.TYPE_INSPECTION else None
                    messages.success(request, f'Visit sent. Fee invoice {invoice.number}: {invoice.get_status_display().lower()}.' if invoice
                                     else 'Appointment proposal sent to the customer and handyman.')
                    return redirect('accounts_admin:appointment_detail', pk=appointment.pk)

    page = {
        'kind': kind, 'kind_label': TYPE_LABEL[kind],
        'requests': [{'pk': r.pk, 'label': f'{r.reference} · {_person_name(r.customer)} · {r.service_category}'
                               + ('' if ready else ' (not fully paid)')}
                     for r, ready in _eligible_requests(kind)],
        'request': {
            'pk': sr.pk, 'ref': sr.reference, 'customer': _person_name(sr.customer), 'service': sr.service_category,
            'address': sr.service_address or '-',
            'preferred': f'{sr.preferred_date:%d %b %Y} · {sr.get_preferred_slot_display()}' if sr.preferred_date else '-',
            'preferred_date': sr.preferred_date.isoformat() if sr.preferred_date else '',
            'preferred_slot': sr.preferred_slot,
        } if sr else None,
        'handymen': [{'pk': h.pk, 'name': _person_name(h)} for h in handymen],
        'busy': _busy(handymen),
        'existing': {'ref': _ref(existing), 'status': existing.get_status_display(),
                     'url': reverse('accounts_admin:appointment_detail', args=[existing.pk])} if existing else None,
        'checks': checks, 'blocked': blocked and not existing, 'locked': blocked or bool(existing) or bool(not_ready), 'form': form, 'conflict': conflict,
        'fee': fee, 'inspection': ask, 'not_ready': not_ready,
        'slots': [(k, f'{k.title()} ({v})') for k, v in SLOT_TIMES.items()],
        'today': timezone.localdate().isoformat(),
        'list_url': reverse('accounts_admin:appointments'),
    }
    return render(request, 'bookings/admin_appointment_schedule.html', {'page': page})


@role_required('admin')
def appointment_reschedule(request, pk):
    """Propose Alternative Appointment: a new date and slot, back to Pending until the customer agrees."""
    a = get_object_or_404(_all(), pk=pk)
    if a.status not in (Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED):
        messages.error(request, 'This appointment can no longer be changed.')
        return redirect('accounts_admin:appointment_detail', pk=pk)
    sr = a.service_request
    form = {'date': '', 'slot': '', 'notes': 'Original slot unavailable; alternative proposed.'}
    conflict = None
    if request.method == 'POST':
        form = {k: request.POST.get(k, '').strip() for k in form}
        try:
            day = date.fromisoformat(form['date'])
        except ValueError:
            day = None
        if not day or form['slot'] not in SLOT_TIMES:
            messages.error(request, 'Choose the new date and time slot.')
        elif day < timezone.localdate():
            messages.error(request, 'The date cannot be in the past.')
        else:
            clash = _conflict(a.handyman, day, form['slot'], exclude=a)
            if clash:
                conflict = {'handyman': _person_name(a.handyman), 'requested': f'{day:%d %b %Y} · {form["slot"].title()}',
                            'ref': _ref(clash), 'booked': _when(clash), 'request_ref': clash.service_request.reference}
            else:
                try:
                    propose_reschedule(a, day=day, slot=form['slot'], notes=form['notes'], actor=request.user)
                except ValidationError as error:
                    messages.error(request, ' '.join(error.messages))
                else:
                    messages.success(request, 'The alternative appointment time was sent to the customer and handyman.')
                    return redirect('accounts_admin:appointment_detail', pk=a.pk)
    page = {
        **_row(a), 'when': _when(a), 'form': form, 'conflict': conflict,
        'preferred': f'{sr.preferred_date:%d %b %Y} · {sr.get_preferred_slot_display()}' if sr.preferred_date else '-',
        'customer_email': sr.customer.email or sr.contact_email or '-',
        'customer_phone': sr.contact_phone or getattr(sr.customer, 'phone', '') or '-',
        'busy': _busy([a.handyman]), 'handyman_pk': a.handyman_id,
        'slots': [(k, f'{k.title()} ({v})') for k, v in SLOT_TIMES.items()],
        'today': timezone.localdate().isoformat(),
        'detail_url': reverse('accounts_admin:appointment_detail', args=[a.pk]),
    }
    return render(request, 'bookings/admin_appointment_reschedule.html', {'page': page})


@role_required('admin')
@require_POST
def appointment_confirm(request, pk):
    appointment = get_object_or_404(Appointment, pk=pk)
    if not _fee_paid(appointment):
        messages.error(request, 'The inspection fee must be paid before the inspection is confirmed.')
        return redirect('accounts_admin:appointment_detail', pk=pk)
    try:
        confirm_appointment(appointment, request.user)
        messages.success(request, 'Appointment confirmed.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
        return redirect('accounts_admin:appointment_detail', pk=pk)
    return redirect(reverse('accounts_admin:appointment_detail', args=[pk]) + '?confirmed=1')


@role_required('admin')
@require_POST
def appointment_done(request, pk):
    """Mark an inspection visit as done when the handyman has not (services use the job's own completion)."""
    try:
        complete_inspection(get_object_or_404(Appointment, pk=pk), request.user)
        messages.success(request, 'Visit marked as done.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect('accounts_admin:appointment_detail', pk=pk)


@role_required('admin')
@require_POST
def appointment_cancel(request, pk):
    appointment = get_object_or_404(Appointment, pk=pk)
    try:
        cancel_appointment(appointment, request.user, request.POST.get('reason', ''))
        messages.success(request, 'Appointment cancelled.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return back(request, 'accounts_admin:appointment_detail', pk)
