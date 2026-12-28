"""Customer or handyman asks to move a confirmed service visit (spec 4.7).

    request_reschedule(appointment, user, day, slot, reason)  the customer or the handyman asks for another day and slot
    answer_reschedule(request, user, accept)                   the OTHER side accepts or declines
    withdraw_reschedule(request, user)                         the asker takes the request back
    open_request(appointment)                                  the request still waiting for an answer, or None
    panel_for(appointment, user)                               what a page shows this person

Rules
    - Only a confirmed service appointment, and only before the work starts: no clock-in, no job in progress, on hold
      or completed, and nobody on the way or arrived. The date must not have passed.
    - The other side must accept. When they do, the visit moves at once, with no administrator step (spec 4.7), and the
      job's date moves with it. If they decline, nothing changes. The administrator is told of every step and can still
      cancel or move the appointment (accounts admin pages); a request that no longer matches the appointment (the
      administrator moved or cancelled it, work started, the date came) is no longer open and is closed when the
      next one is made.
    - The handyman must be free in the new slot: asked when the request is made and checked again when it is accepted.
    - One open request per appointment. Either side can ask again after a decline. The spec gives no limit on how often.
Nothing here edits bookings/services.py; it uses its helpers."""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job, VisitAttempt
from notifications.services import notify_admins

from .models import Appointment, AppointmentEvent, RescheduleRequest, ServiceRequest
from .services import MAX_DAYS_AHEAD, _appointments_link, _notify, _slot_has_passed, _slot_start

REASON_MAX = 300


def _name(user):
    return user.get_full_name() or user.username


def _slot_label(slot):
    return dict(ServiceRequest.SLOT_CHOICES).get(slot, slot)


def _link(user, appointment):
    """Where a notification takes this person: the handyman's own job on the Assigned Jobs page, else Appointments."""
    if user.pk == appointment.handyman_id:
        job = _job_of(appointment)       # the page finds a booked job by j<job id>, a request without one by r<id>
        key = f'j{job.pk}' if job else f'r{appointment.service_request_id}'
        return reverse('dashboard:assigned_jobs') + f'?job={key}'
    return _appointments_link(user)


def _describe(day, slot):
    return f'{day:%d %b %Y} ({_slot_label(slot)})'


def _job_of(appointment):
    return (Job.objects.filter(service_request=appointment.service_request, handyman=appointment.handyman)
            .exclude(status=Job.CANCELLED).order_by('-created_at').first())


def work_started(appointment):
    job = _job_of(appointment)
    if job is None:
        return False
    if job.status in (Job.IN_PROGRESS, Job.ON_HOLD, Job.COMPLETED):
        return True
    return job.time_logs.exists() or job.visit_attempts.filter(
        status__in=[VisitAttempt.TRAVELLING, VisitAttempt.ARRIVED]).exists()


def _absence_waiting(appointment):
    job = _job_of(appointment)
    return job is not None and job.visit_attempts.filter(
        status=VisitAttempt.ABSENT, reviewed_at__isnull=True).exists()


def why_not(appointment):
    """'' when this appointment can be moved, otherwise the reason."""
    if appointment.appointment_type != Appointment.TYPE_SERVICE:
        return 'Only a service visit can be rescheduled here.'
    if appointment.status != Appointment.STATUS_CONFIRMED:
        return 'Only a confirmed appointment can be rescheduled.'
    if appointment.service_request.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        return 'This request is closed.'
    if appointment.appointment_date < timezone.localdate():
        return 'The date of this visit has passed.'
    if work_started(appointment):
        return 'The work has started, so the visit can no longer be moved.'
    if _absence_waiting(appointment):
        return 'A "customer not at home" report is waiting for the admin, who decides the new date.'
    return ''


def _side(appointment, user):
    """'customer' or 'handyman' when this person is part of the appointment, else ''."""
    if user.pk == appointment.service_request.customer_id:
        return 'customer'
    if user.pk == appointment.handyman_id:
        return 'handyman'
    return ''


def _still_matches(rr):
    a = rr.appointment
    return (rr.status == RescheduleRequest.PENDING and a.appointment_date == rr.old_date
            and a.time_slot == rr.old_slot and not why_not(a))


def open_request(appointment):
    for rr in appointment.reschedule_requests.filter(status=RescheduleRequest.PENDING).select_related('requested_by'):
        if _still_matches(rr):
            return rr
    return None


def _handyman_busy(appointment, day, slot):
    return Appointment.objects.filter(
        handyman=appointment.handyman, appointment_date=day, time_slot=slot,
        status__in=[Appointment.STATUS_CONFIRMED, Appointment.STATUS_PENDING],
    ).exclude(pk=appointment.pk).exclude(customer_response=Appointment.CUSTOMER_REJECTED).exists()


def _other(appointment, side):
    return appointment.handyman if side == 'customer' else appointment.service_request.customer


def _lock(appointment):
    return Appointment.objects.select_for_update().select_related(
        'service_request', 'service_request__customer', 'handyman').get(pk=appointment.pk)


@transaction.atomic
def request_reschedule(appointment, user, day, slot, reason=''):
    appointment = _lock(appointment)
    side = _side(appointment, user)
    if not side:
        raise ValidationError('Only the customer or the handyman of this visit can ask to reschedule it.')
    problem = why_not(appointment)
    if problem:
        raise ValidationError(problem)
    if slot not in dict(ServiceRequest.SLOT_CHOICES):
        raise ValidationError('Choose a valid time slot.')
    today = timezone.localdate()
    if day < today:
        raise ValidationError('The new date cannot be in the past.')
    if day > today + timedelta(days=MAX_DAYS_AHEAD):
        raise ValidationError('Choose a date within the next 3 months.')
    if _slot_has_passed(day, slot):
        raise ValidationError('That time has already passed today. Choose a later time or another day.')
    if (day, slot) == (appointment.appointment_date, appointment.time_slot):
        raise ValidationError('Choose a different day or time from the current visit.')
    reason = (reason or '').strip()
    if len(reason) > REASON_MAX:
        raise ValidationError(f'Keep the reason under {REASON_MAX} characters.')
    if open_request(appointment) is not None:
        raise ValidationError('A request to reschedule this visit is already waiting for an answer.')
    if _handyman_busy(appointment, day, slot):
        raise ValidationError('The handyman is not free in that slot. Choose another day or time.'
                              if side == 'customer' else 'You already have a booking in that slot.')
    # an older request that no longer applies makes way for this one
    appointment.reschedule_requests.filter(status=RescheduleRequest.PENDING).update(
        status=RescheduleRequest.LAPSED, responded_at=timezone.now())
    rr = RescheduleRequest.objects.create(
        appointment=appointment, requested_by=user, old_date=appointment.appointment_date,
        old_slot=appointment.time_slot, new_date=day, new_slot=slot, reason=reason)
    sr = appointment.service_request
    other = _other(appointment, side)
    text = (f'{_name(user)} asked to move the visit for {sr.reference} from '
            f'{_describe(rr.old_date, rr.old_slot)} to {_describe(day, slot)}.')
    if reason:
        text += f' Reason: {reason}'
    _notify(other, 'appointment', 'Request to reschedule', text + ' Please accept or decline it.',
            _link(other, appointment))
    notify_admins('appointment', 'Reschedule requested', text,
                  reverse('accounts_admin:appointment_detail', args=[appointment.pk]))
    return rr


def _closed_check(rr):
    if rr.status != RescheduleRequest.PENDING:
        raise ValidationError('This request has already been answered.')
    if not _still_matches(rr):
        raise _Stale('This visit has changed or can no longer be moved, so the request is closed.')


class _Stale(ValidationError):
    pass


def answer_reschedule(rr, user, accept):
    try:
        return _answer(rr, user, accept)
    except _Stale:
        # saved outside the rolled-back transaction so the request is really closed
        RescheduleRequest.objects.filter(pk=rr.pk, status=RescheduleRequest.PENDING).update(
            status=RescheduleRequest.LAPSED, responded_at=timezone.now())
        raise


@transaction.atomic
def _answer(rr, user, accept):
    rr = RescheduleRequest.objects.select_for_update().get(pk=rr.pk)
    appointment = _lock(rr.appointment)
    rr.appointment = appointment
    asker_side = _side(appointment, rr.requested_by)
    answerer_side = 'handyman' if asker_side == 'customer' else 'customer'
    if _side(appointment, user) != answerer_side:
        raise ValidationError('Only the other side of this visit can answer the request.')
    _closed_check(rr)
    sr = appointment.service_request
    asker = rr.requested_by
    now = timezone.now()
    if not accept:
        rr.status, rr.responded_at, rr.responded_by = RescheduleRequest.DECLINED, now, user
        rr.save(update_fields=['status', 'responded_at', 'responded_by'])
        AppointmentEvent.objects.create(
            appointment=appointment, event_type=AppointmentEvent.RESCHEDULE_DECLINED, actor=user,
            detail=f'Request by {_name(asker)} to move the visit to {_describe(rr.new_date, rr.new_slot)} declined.')
        text = (f'{_name(user)} declined your request to move the visit for {sr.reference}. '
                f'It stays on {_describe(rr.old_date, rr.old_slot)}.')
        _notify(asker, 'appointment', 'Reschedule declined', text, _link(asker, appointment))
        notify_admins('appointment', 'Reschedule declined', text,
                      reverse('accounts_admin:appointment_detail', args=[appointment.pk]))
        return rr
    if rr.new_date < timezone.localdate() or _slot_has_passed(rr.new_date, rr.new_slot):
        raise ValidationError('That time has passed. Ask for a new date.')
    if _handyman_busy(appointment, rr.new_date, rr.new_slot):
        raise ValidationError('The handyman has another booking in that slot, so it cannot be accepted. '
                              'Decline it and ask for another time.')
    appointment.appointment_date, appointment.time_slot = rr.new_date, rr.new_slot
    appointment.save(update_fields=['appointment_date', 'time_slot', 'updated_at'])
    job = _job_of(appointment)
    if job is not None:
        job.scheduled_start = _slot_start(appointment)
        job.due_date = appointment.appointment_date
        job.save(update_fields=['scheduled_start', 'due_date', 'updated_at'])
    rr.status, rr.responded_at, rr.responded_by = RescheduleRequest.ACCEPTED, now, user
    rr.save(update_fields=['status', 'responded_at', 'responded_by'])
    AppointmentEvent.objects.create(
        appointment=appointment, event_type=AppointmentEvent.RESCHEDULE_ACCEPTED, actor=user,
        # same text layout as a move by the admin, which the request history reads the dates from
        detail=(f'{rr.old_date:%Y-%m-%d} {rr.old_slot} -> {rr.new_date:%Y-%m-%d} {rr.new_slot}. '
                f'Asked by {_name(asker)}, accepted by {_name(user)}.'))
    text = (f'The visit for {sr.reference} moved from {_describe(rr.old_date, rr.old_slot)} to '
            f'{_describe(rr.new_date, rr.new_slot)}.')
    for person in {sr.customer, appointment.handyman}:
        _notify(person, 'appointment', 'Visit rescheduled', text, _link(person, appointment))
    notify_admins('appointment', 'Visit rescheduled', text,
                  reverse('accounts_admin:appointment_detail', args=[appointment.pk]))
    return rr


@transaction.atomic
def withdraw_reschedule(rr, user):
    rr = RescheduleRequest.objects.select_for_update().select_related('appointment').get(pk=rr.pk)
    if rr.requested_by_id != user.pk:
        raise ValidationError('Only the person who asked can take the request back.')
    if rr.status != RescheduleRequest.PENDING:
        raise ValidationError('This request has already been answered.')
    rr.status, rr.responded_at, rr.responded_by = RescheduleRequest.WITHDRAWN, timezone.now(), user
    rr.save(update_fields=['status', 'responded_at', 'responded_by'])
    appointment = rr.appointment
    side = _side(appointment, user)
    other = _other(appointment, side) if side else None
    if other is not None:
        _notify(other, 'appointment', 'Reschedule request withdrawn',
                f'{_name(user)} withdrew the request to move the visit for {appointment.service_request.reference}. '
                f'It stays on {_describe(appointment.appointment_date, appointment.time_slot)}.',
                _link(other, appointment))
    notify_admins('appointment', 'Reschedule request withdrawn',
                  f'{_name(user)} withdrew the request to move the visit for {appointment.service_request.reference}.',
                  reverse('accounts_admin:appointment_detail', args=[appointment.pk]))
    return rr


def panel_for(appointment, user):
    """What a page shows this person about rescheduling this appointment (None: nothing to show)."""
    side = _side(appointment, user)
    if not side or appointment.appointment_type != Appointment.TYPE_SERVICE:
        return None
    rr = open_request(appointment)
    problem = '' if rr else why_not(appointment)
    can_ask = rr is None and not problem and appointment.status == Appointment.STATUS_CONFIRMED
    if not (rr or can_ask):
        return None
    mine = bool(rr and rr.requested_by_id == user.pk)
    today = timezone.localdate()
    return {'appointment': appointment, 'request': rr, 'mine': mine, 'can_ask': can_ask,
            'can_answer': bool(rr and not mine), 'asker': _name(rr.requested_by) if rr else '',
            'slot_choices': ServiceRequest.SLOT_CHOICES, 'today': today.isoformat(),
            'max_date': (today + timedelta(days=MAX_DAYS_AHEAD)).isoformat(),
            'new_when': _describe(rr.new_date, rr.new_slot) if rr else '',
            'old_when': _describe(rr.old_date, rr.old_slot) if rr else '', 'reason_max': REASON_MAX}
