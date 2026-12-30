"""Transactional service-request and appointment workflow operations."""
from datetime import time, timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from jobs.models import Job
from notifications.models import Notification
from notifications.services import notify_admins
from payments.cancellation import cancel_unpaid_invoices
from payments.inspection_fee import cancel_for_visit, fee_covered, issue_for_visit, move_deadline, refund_if_held
from payments.models import Invoice, InvoicePayment, Quotation, Refund, inspection_fee

from .handymen import forward_block
from .models import Appointment, AppointmentEvent, InspectionRequest, ServiceRequest, ServiceRequestAssignment
from .slots import slot_start


def _require_admin(user):
    if not user or not user.is_authenticated or not user.is_staff or not (
        user.is_superuser or user.role == 'admin'
    ):
        raise ValidationError('Only an administrator can perform this action.')

MAX_DAYS_AHEAD = 90   # a date can be proposed up to about 3 months ahead


def _check_date_window(day):
    if day > timezone.localdate() + timedelta(days=MAX_DAYS_AHEAD):
        raise ValidationError('Choose a date within the next 3 months.')

def _is_admin(user):
    return bool(user and user.is_authenticated and user.is_staff and (user.is_superuser or user.role == 'admin'))


def _require_proposer(actor, service_request, handyman, appointment_type):
    """Admin may propose anything. The assigned handyman may propose the service appointment only."""
    if _is_admin(actor):
        return
    if (actor and actor.is_authenticated and actor.role == 'handyman' and actor.pk == handyman.pk
            and appointment_type == Appointment.TYPE_SERVICE):
        return
    raise ValidationError('Only an administrator or the assigned handyman can propose this appointment.')


def service_payment_readiness(service_request):
    """Require paid labour, accepted and paid material quotations, and no unpaid extra-materials invoice."""
    quotes = list(service_request.quotations.exclude(
        status__in=[Quotation.CANCELLED, Quotation.DECLINED, Quotation.REPLACED, Quotation.EXPIRED]
    ).select_related('payment').order_by('-created_at'))
    # A Service Quotation holds labour and materials together, so it counts as the labour quotation
    labour = next((q for q in quotes if q.quotation_type in (Quotation.SERVICE, Quotation.LABOUR)), None)
    material = next((q for q in quotes if q.quotation_type == Quotation.MATERIAL), None)

    checks = {
        'labour_exists': bool(labour),
        'labour_accepted': bool(labour and labour.status == Quotation.ACCEPTED),
        'labour_paid': bool(labour and labour.is_paid),
        'material_accepted': bool(not material or material.status == Quotation.ACCEPTED),
        'material_paid': bool(not material or material.is_paid),
        # An approved higher material cost has its own invoice: it must be paid before the service is booked
        'extra_paid': not Invoice.objects.filter(
            request=service_request, invoice_type=Invoice.ADDITIONAL, status=Invoice.ISSUED).exists(),
    }
    checks['ready'] = all(checks.values())
    checks['labour'] = labour
    checks['material'] = material
    return checks


def _notify(user, notification_type, title, message, url):
    return Notification.objects.create(
        recipient=user,
        notification_type=notification_type,
        title=title,
        message=message,
        url=url,
    )

def _appointments_link(user):
    if user.role == 'handyman':
        return reverse('dashboard:assigned_jobs')
    return reverse('customer_portal:appointments')

def _name(user):
    return user.get_full_name() or user.username


@transaction.atomic
def send_request(service_request, customer_url=''):
    """Send a request straight to the handyman the customer chose; no administrator step.
    The request stays 'submitted' until the handyman accepts."""
    sr = ServiceRequest.objects.select_for_update().select_related('chosen_handyman', 'customer').get(
        pk=service_request.pk)
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED,
                     ServiceRequest.STATUS_BOOKED):
        raise ValidationError('This request cannot be sent in its current state.')
    handyman = sr.chosen_handyman
    if forward_block(handyman):
        raise ValidationError('That handyman cannot take new requests. Choose another one.')
    if sr.handyman_responses.filter(handyman=handyman).exists():
        raise ValidationError('That handyman has already received this request. Choose another one.')
    assignment = ServiceRequestAssignment(service_request=sr, handyman=handyman,
                                          status=ServiceRequestAssignment.STATUS_SENT)
    assignment.full_clean()
    assignment.save()
    sr.status = service_request.status = ServiceRequest.STATUS_SUBMITTED
    sr.save(update_fields=['status', 'updated_at'])
    _notify(handyman, 'service_request', 'New service request',
            f'{sr.reference} is ready for your response.', reverse('dashboard:job_requests'))
    _notify(sr.customer, 'service_request', 'Your service request was sent',
            f'{sr.reference} was sent to {_name(handyman)}. You will be told when they answer.',
            customer_url or reverse('customer_portal:request_submitted', args=[sr.pk]))
    return assignment


def can_choose_another(service_request):
    """True when the customer may pick someone else: the last handyman declined, has not answered within
    HANDYMAN_RESPONSE_HOURS, or was released because their quotation was declined or expired."""
    """True when the customer may pick someone else: the last handyman declined, left the job, or has not
    answered within HANDYMAN_RESPONSE_HOURS. Never once the job is paid (bookings/cancellation.py)."""
    if service_request.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED,
                                  ServiceRequest.STATUS_BOOKED):
        return False
    latest = service_request.handyman_responses.order_by('-sent_at', '-pk').first()
    if latest is None:
        return False
    if latest.status in (ServiceRequestAssignment.STATUS_REJECTED, ServiceRequestAssignment.STATUS_RELEASED):
        return True
    if latest.status != ServiceRequestAssignment.STATUS_SENT:
        return False
    return latest.sent_at <= timezone.now() - timedelta(hours=settings.HANDYMAN_RESPONSE_HOURS)
    if latest.status == ServiceRequestAssignment.STATUS_SENT:
        free = latest.sent_at <= timezone.now() - timedelta(hours=settings.HANDYMAN_RESPONSE_HOURS)
    else:           # declined, or accepted and then left the job
        free = latest.status in (ServiceRequestAssignment.STATUS_REJECTED, ServiceRequestAssignment.STATUS_ENDED)
    from .cancellation import already_paid
    return free and not already_paid(service_request)      # already paid: the administrator finds the next one


def _released(service_request):
    """The handymen whose part ended because their quotation was declined or expired."""
    return service_request.handyman_responses.filter(
        status=ServiceRequestAssignment.STATUS_RELEASED).values('handyman')


def without_released(service_request, records, handyman='handyman'):
    """`records` of the request without those of released handymen: they are history, not the current work.
    `handyman` is the lookup from a record to its handyman."""
    return records.exclude(**{f'{handyman}__in': _released(service_request)})


def current_quotations(service_request):
    """The quotations that still count for the handyman who has the request now. Earlier versions, declined and
    expired ones, and anything from a released handyman stay saved as history."""
    closed = [Quotation.DECLINED, Quotation.EXPIRED, Quotation.REPLACED]
    return without_released(service_request, service_request.quotations.exclude(status__in=closed),
                            'labour_estimate__handyman')


def release_blocker(service_request, handyman):
    """Why this handyman cannot be released by a declined or expired quotation, or '' when nothing depends on them.
    Work, bookings and money are never undone here: an administrator sorts them out first."""
    job = Job.objects.filter(service_request=service_request).exclude(status=Job.CANCELLED).first()
    if job is not None:
        return 'the job is on hold' if job.status == Job.ON_HOLD else 'a job already exists for this request'
    appointments = Appointment.objects.filter(service_request=service_request, handyman=handyman)
    if appointments.filter(appointment_type=Appointment.TYPE_SERVICE, status=Appointment.STATUS_CONFIRMED).exists():
        return 'a service appointment is confirmed'
    if appointments.filter(appointment_type=Appointment.TYPE_INSPECTION,
                           status__in=[Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED]).exists():
        return 'an inspection visit is still open'
    if InvoicePayment.objects.filter(invoice__request=service_request, status=InvoicePayment.PENDING).exists():
        return 'a payment is waiting to be checked'
    if Refund.objects.filter(invoice__request=service_request, status=Refund.PENDING).exists():
        return 'a refund or credit is being processed'
    # A paid inspection fee for a finished visit stays where it is; job and material money does not
    work_invoices = Invoice.objects.filter(request=service_request,
                                           invoice_type__in=[Invoice.JOB, Invoice.ADDITIONAL])
    if work_invoices.filter(status__in=[Invoice.ISSUED, Invoice.PAID]).exists():
        return 'an invoice is open or paid'
    for invoice in work_invoices:
        received = sum(p.amount for p in invoice.payments.filter(status=InvoicePayment.CLEARED))
        returned = sum(r.amount for r in invoice.refunds.filter(status=Refund.COMPLETED))
        if received > returned:
            return 'money was received and has not been refunded'
    return ''


@transaction.atomic
def release_handyman(service_request, handyman):
    """The customer declined this handyman's Service Quotation, or it expired: end their part and reopen the
    request, so the customer can choose another handyman under the same reference (spec 11.5, "Close or reopen
    request"). Returns True when the request was reopened."""
    sr = ServiceRequest.objects.select_for_update().get(pk=service_request.pk)
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED, ServiceRequest.STATUS_BOOKED):
        return False
    released = ServiceRequestAssignment.objects.filter(
        service_request=sr, handyman=handyman, status=ServiceRequestAssignment.STATUS_ACCEPTED,
    ).update(status=ServiceRequestAssignment.STATUS_RELEASED)
    if not released:
        return False
    # Dates proposed but never confirmed are closed, and kept in the history
    reason = 'The quotation was not accepted.'
    for appointment in Appointment.objects.filter(service_request=sr, handyman=handyman,
                                                  status=Appointment.STATUS_PENDING):
        appointment.status, appointment.cancellation_reason = Appointment.STATUS_CANCELLED, reason
        appointment.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
        AppointmentEvent.objects.create(appointment=appointment, event_type=AppointmentEvent.CANCELLED, detail=reason)
    sr.status = service_request.status = ServiceRequest.STATUS_REVIEWING
    # The next handyman's quotation is confirmed afresh; the customer's answer itself is kept
    sr.materials_confirmed_by = service_request.materials_confirmed_by = None
    sr.materials_confirmed_at = service_request.materials_confirmed_at = None
    sr.save(update_fields=['status', 'materials_confirmed_by', 'materials_confirmed_at', 'updated_at'])
    return True


@transaction.atomic
def change_handyman(service_request, handyman):
    """The customer picks another handyman. An unanswered offer is withdrawn and the new one is sent at once."""
    sr = ServiceRequest.objects.select_for_update().get(pk=service_request.pk)
    if not can_choose_another(sr):
        raise ValidationError('You can choose another handyman after the current one declines or leaves, or has not '
                              f'answered within {settings.HANDYMAN_RESPONSE_HOURS} hours.')
    if sr.handyman_responses.filter(handyman=handyman).exists():
        raise ValidationError('That handyman has already received this request. Choose another one.')
    _withdraw_open_offers(sr, f'The customer chose another handyman for {sr.reference}.')
    sr.chosen_handyman = handyman
    sr.save(update_fields=['chosen_handyman', 'updated_at'])
    assignment = send_request(sr)
    notify_admins('service_request', 'Customer chose another handyman',
                  f'{sr.reference} was sent to {_name(handyman)}.',
                  reverse('bookings:admin_request_detail', args=[sr.pk]))
    return assignment


def _withdraw_open_offers(sr, message):
    """Withdraw every unanswered offer on this request and tell those handymen."""
    for offer in sr.handyman_responses.select_related('handyman').filter(status=ServiceRequestAssignment.STATUS_SENT):
        offer.status, offer.ended_at = ServiceRequestAssignment.STATUS_WITHDRAWN, timezone.now()
        offer.save(update_fields=['status', 'ended_at'])
        _notify(offer.handyman, 'service_request', 'Request withdrawn', message,
                reverse('dashboard:job_requests'))


@transaction.atomic
def forward_request(service_request, admin_user):
    _require_admin(admin_user)
    service_request = ServiceRequest.objects.select_for_update().select_related(
        'chosen_handyman'
    ).get(pk=service_request.pk)
    if service_request.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED,
                                  ServiceRequest.STATUS_BOOKED):
        raise ValidationError('This request cannot be forwarded in its current state.')
    handyman = service_request.chosen_handyman
    if not handyman or handyman.role != 'handyman' or not handyman.is_active:
        raise ValidationError('The customer must choose an active handyman before forwarding.')
    existing = ServiceRequestAssignment.objects.filter(
        service_request=service_request, handyman=handyman,
    ).first()
    if existing:
        raise ValidationError('This request has already been sent to the chosen handyman.')

    assignment = ServiceRequestAssignment(
        service_request=service_request,
        handyman=handyman,
        status=ServiceRequestAssignment.STATUS_SENT,
        sent_by=admin_user,
    )
    assignment.full_clean()
    assignment.save()
    service_request.status = ServiceRequest.STATUS_ASSIGNED
    service_request.save(update_fields=['status', 'updated_at'])
    _notify(
        handyman, 'service_request', 'New service request',
        f'{service_request.reference} is ready for your response.',
        reverse('dashboard:job_requests'),
    )
    return assignment


@transaction.atomic
def respond_to_assignment(assignment, handyman, accept, note=''):
    assignment = ServiceRequestAssignment.objects.select_for_update().select_related(
        'service_request', 'service_request__customer'
    ).get(pk=assignment.pk)
    if assignment.handyman_id != handyman.pk:
        raise ValidationError('You can only respond to a request sent to you.')
    if assignment.status != ServiceRequestAssignment.STATUS_SENT:
        raise ValidationError('This request has already been answered.')
    if assignment.service_request.status == ServiceRequest.STATUS_CANCELLED:
        raise ValidationError('This request was cancelled.')
    assignment.status = (ServiceRequestAssignment.STATUS_ACCEPTED if accept
                         else ServiceRequestAssignment.STATUS_REJECTED)
    assignment.responded_at = timezone.now()
    assignment.response_note = note.strip()
    assignment.save(update_fields=['status', 'responded_at', 'response_note'])
    sr = assignment.service_request
    sr.status = ServiceRequest.STATUS_ASSIGNED if accept else ServiceRequest.STATUS_REVIEWING
    sr.save(update_fields=['status', 'updated_at'])
    from .cancellation import declined_paid_offer, take_over
    if (take_over if accept else declined_paid_offer)(sr, assignment):
        return assignment                        # the job was already paid: a new handyman with his own price
    if accept:
        _notify(
            sr.customer, 'service_request', 'Handyman accepted your request',
            f'{handyman.get_full_name() or handyman.username} accepted {sr.reference}.',
            reverse('customer_portal:request_submitted', args=[sr.pk]),
        )
    else:
        notify_admins(
            'service_request', 'Handyman declined a request',
            f'{handyman.get_full_name() or handyman.username} declined {sr.reference}.',
            reverse('bookings:admin_request_detail', args=[sr.pk]) + '?response=1',
        )
        _notify(
            sr.customer, 'service_request', 'Choose another handyman',
            f'The handyman declined {sr.reference}. Please choose another handyman.',
            reverse('customer_portal:request_submitted', args=[sr.pk]),
        )
    return assignment


@transaction.atomic
def notify_customer_rejection(service_request):
    latest = service_request.handyman_responses.select_related('handyman').order_by('-sent_at', '-pk').first()
    if not latest or latest.status != ServiceRequestAssignment.STATUS_REJECTED:
        raise ValidationError('There is no declined handyman response to notify about.')
    from .cancellation import already_paid
    if already_paid(service_request):
        raise ValidationError('The customer already paid, so you choose the new handyman. Use Reassign handyman.')
    _notify(
        service_request.customer, 'service_request', 'Choose another handyman',
        f'The handyman declined {service_request.reference}. Please choose another handyman.',
        reverse('customer_portal:request_submitted', args=[service_request.pk]),
    )


@transaction.atomic
def decline_request(service_request, admin_user, reason=''):
    """The admin declines a request before a handyman accepts it (spam, duplicate, service not offered...).
    Any offer still waiting for an answer is withdrawn, so no handyman can accept the declined request."""
    _require_admin(admin_user)
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=service_request.pk)
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED, ServiceRequest.STATUS_BOOKED) \
            or sr.handyman_responses.filter(status=ServiceRequestAssignment.STATUS_ACCEPTED).exists():
        raise ValidationError('This request can only be declined before a handyman accepts it.')
    from .cancellation import already_paid
    if already_paid(sr):
        raise ValidationError('The customer already paid. Use Cancel and refund, so the money goes back.')
    _withdraw_open_offers(sr, f'{sr.reference} was declined by the administrator.')
    reason = (reason or '').strip()[:300]
    sr.status, sr.cancelled_by, sr.cancel_reason = ServiceRequest.STATUS_CANCELLED, admin_user, reason
    sr.save(update_fields=['status', 'cancelled_by', 'cancel_reason', 'updated_at'])
    cancel_unpaid_invoices(sr)         # e.g. an inspection fee already issued; money already paid is never touched
    _notify(
        sr.customer, 'service_request', 'Request declined',
        f'{sr.reference} was declined by the administrator.' + (f' Reason: {reason}' if reason else ''),
        reverse('customer_portal:request_submitted', args=[sr.pk]),
    )
    return sr


def _slot_start(appointment):
    return slot_start(appointment.appointment_date, appointment.time_slot)

def _slot_has_passed(day, slot):
    """Today only: the morning is over at 13:00 and the afternoon at 18:00."""
    if day != timezone.localdate():
        return False
    end = time(13, 0) if slot == ServiceRequest.SLOT_MORNING else time(18, 0)
    return timezone.localtime().time() >= end

@transaction.atomic
def create_appointment_proposal(*, service_request, handyman, appointment_type, day, slot, notes, actor):
    _require_proposer(actor, service_request, handyman, appointment_type)
    service_request = ServiceRequest.objects.select_for_update().select_related('customer').get(
        pk=service_request.pk
    )
    if service_request.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        raise ValidationError('This request is closed, so no date can be proposed.')
    if appointment_type not in (Appointment.TYPE_INSPECTION, Appointment.TYPE_SERVICE):
        raise ValidationError('Choose a valid appointment type.')
    if day < timezone.localdate():
        raise ValidationError('The appointment date cannot be in the past.')
    _check_date_window(day)
    if slot not in dict(ServiceRequest.SLOT_CHOICES):
        raise ValidationError('Choose a valid appointment time slot.')
    if not _is_admin(actor) and _slot_has_passed(day, slot):
        raise ValidationError('That time has already passed today. Choose a later time or another day.')
    if not _is_admin(actor) and Appointment.objects.filter(
        handyman=handyman, appointment_date=day, time_slot=slot,
        status__in=[Appointment.STATUS_CONFIRMED, Appointment.STATUS_PENDING],
    ).exclude(customer_response=Appointment.CUSTOMER_REJECTED).exists():
        raise ValidationError('You already have a booking in this slot.')
    if not ServiceRequestAssignment.objects.filter(
        service_request=service_request, handyman=handyman,
        status=ServiceRequestAssignment.STATUS_ACCEPTED,
    ).exists():
        raise ValidationError('The handyman must accept the request first.')
    if appointment_type == Appointment.TYPE_SERVICE and not service_payment_readiness(service_request)['ready']:
        raise ValidationError('The service quotation and any material quotation must be accepted and fully paid.')

    # A date the customer declined is replaced by the new proposal
    for declined in Appointment.objects.select_for_update().filter(
        service_request=service_request, appointment_type=appointment_type,
        status=Appointment.STATUS_PENDING, customer_response=Appointment.CUSTOMER_REJECTED,
    ):
        declined.status = Appointment.STATUS_CANCELLED
        declined.cancellation_reason = 'Declined by the customer; a new date was proposed.'
        declined.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
        AppointmentEvent.objects.create(
            appointment=declined, event_type=AppointmentEvent.CANCELLED, actor=actor,
            detail=declined.cancellation_reason,
        )
    if Appointment.objects.filter(
        service_request=service_request, appointment_type=appointment_type,
        status__in=[Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED],
    ).exists():
        raise ValidationError('An active appointment of this type already exists for this request.')
    if appointment_type == Appointment.TYPE_INSPECTION:
        inspection = service_request.inspection_requests.filter(
            handyman=handyman, status=InspectionRequest.ACCEPTED).first()
        if inspection is None:
            raise ValidationError('The handyman must ask for the inspection and the customer must accept it first.')

    appointment = Appointment(
        service_request=service_request, handyman=handyman,
        appointment_type=appointment_type, appointment_date=day,
        time_slot=slot, status=Appointment.STATUS_PENDING,
        customer_response=Appointment.CUSTOMER_PENDING, notes=notes,
    )
    appointment.full_clean()
    appointment.save()
    AppointmentEvent.objects.create(
        appointment=appointment, event_type=AppointmentEvent.CREATED, actor=actor,
        detail=f'{day:%Y-%m-%d} {slot}',
    )
    for recipient in {service_request.customer, handyman} - {actor}:
        _notify(recipient, 'appointment', 'Appointment proposal',
                f'An appointment was proposed for {service_request.reference} on {day:%d %b %Y} ({slot}).',
                _appointments_link(recipient))
    if not _is_admin(actor):
        notify_admins(
            'appointment', 'Handyman proposed a date',
            f'The handyman proposed {day:%d %b %Y} ({slot}) for {service_request.reference}.',
            reverse('accounts_admin:appointment_detail', args=[appointment.pk]),
        )
    if appointment_type == Appointment.TYPE_INSPECTION:
        issue_for_visit(service_request, inspection, day)
    return appointment

@transaction.atomic
def propose_reschedule(appointment, *, day, slot, notes, actor):
    _require_admin(actor)
    appointment = Appointment.objects.select_for_update().select_related(
        'service_request', 'handyman', 'service_request__customer'
    ).get(pk=appointment.pk)
    if appointment.status not in (Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED):
        raise ValidationError('This appointment can no longer be changed.')
    if appointment.status == Appointment.STATUS_CONFIRMED and appointment.appointment_type == Appointment.TYPE_SERVICE:
        job = Job.objects.select_for_update().filter(
            service_request=appointment.service_request, handyman=appointment.handyman,
        ).exclude(status=Job.CANCELLED).order_by('-created_at').first()
        if job and job.status in (Job.IN_PROGRESS, Job.ON_HOLD, Job.COMPLETED):
            raise ValidationError('This appointment cannot be rescheduled after work has started or completed.')
        if job:
            job.status = Job.CANCELLED
            job.save(update_fields=['status', 'updated_at'])
    if day < timezone.localdate() or slot not in dict(ServiceRequest.SLOT_CHOICES):
        raise ValidationError('Choose a valid future date and time slot.')
    _check_date_window(day)
    old = f'{appointment.appointment_date:%Y-%m-%d} {appointment.time_slot}'
    appointment.appointment_date = day
    appointment.time_slot = slot
    appointment.notes = notes
    appointment.status = Appointment.STATUS_PENDING
    appointment.customer_response = Appointment.CUSTOMER_PENDING
    appointment.confirmed_at = None
    appointment.confirmed_by = None
    appointment.full_clean()
    appointment.save()
    AppointmentEvent.objects.create(
        appointment=appointment, event_type=AppointmentEvent.RESCHEDULED, actor=actor,
        detail=f'{old} -> {day:%Y-%m-%d} {slot}. {notes}'.strip(),
    )
    sr = appointment.service_request
    if appointment.appointment_type == Appointment.TYPE_SERVICE and sr.status == ServiceRequest.STATUS_BOOKED:
        sr.status = ServiceRequest.STATUS_ASSIGNED
        sr.save(update_fields=['status', 'updated_at'])
    if appointment.appointment_type == Appointment.TYPE_INSPECTION:
        move_deadline(sr, day)
    for recipient in {sr.customer, appointment.handyman}:
        _notify(recipient, 'appointment', 'Appointment time changed',
                f'A new time was proposed for {sr.reference}: {day:%d %b %Y} ({slot}).',
                _appointments_link(recipient))
    return appointment


def _has_slot_clash(appointment):
    return Appointment.objects.filter(
        handyman=appointment.handyman, appointment_date=appointment.appointment_date,
        time_slot=appointment.time_slot, status=Appointment.STATUS_CONFIRMED,
    ).exclude(pk=appointment.pk).exists()


def _check_can_confirm(appointment):
    if appointment.status != Appointment.STATUS_PENDING:
        raise ValidationError('Only a pending appointment can be confirmed.')
    if appointment.customer_response != Appointment.CUSTOMER_ACCEPTED:
        raise ValidationError('Wait for the customer to accept this proposal before confirming it.')
    if appointment.service_request.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        raise ValidationError('The related service request is no longer active.')
    if appointment.appointment_date < timezone.localdate():
        raise ValidationError('This date has already passed. Ask for a new date.')
    if _has_slot_clash(appointment):
        raise ValidationError('The handyman already has a confirmed appointment in this slot.')


def _apply_confirmation(appointment, *, confirmed_by, actor):
    """Confirm, book the request and create the Job. confirmed_by is None when automatic."""
    if appointment.appointment_type == Appointment.TYPE_INSPECTION and not fee_covered(appointment.service_request):
        raise ValidationError('The inspection fee must be paid in full before the visit is confirmed.')
    appointment.status = Appointment.STATUS_CONFIRMED
    appointment.confirmed_by = confirmed_by
    appointment.confirmed_at = timezone.now()
    appointment.full_clean()
    appointment.save()
    sr = appointment.service_request
    if appointment.appointment_type == Appointment.TYPE_SERVICE:
        sr.status = ServiceRequest.STATUS_BOOKED
        sr.save(update_fields=['status', 'updated_at'])
        active_job = Job.objects.filter(
            service_request=sr, status__in=[Job.ASSIGNED, Job.IN_PROGRESS, Job.ON_HOLD, Job.COMPLETED],
        ).first()
        if not active_job:
            job = Job(
                service_request=sr, customer=sr.customer, handyman=appointment.handyman,
                service_name=sr.service_category or 'Service request',
                description=sr.problem_description or 'Service requested by customer.',
                address=sr.service_address, scheduled_start=_slot_start(appointment),
                due_date=appointment.appointment_date,
            )
            job.full_clean()
            job.save()
        else:
            active_job.scheduled_start = _slot_start(appointment)
            active_job.due_date = appointment.appointment_date
            active_job.save(update_fields=['scheduled_start', 'due_date', 'updated_at'])
    AppointmentEvent.objects.create(
        appointment=appointment, event_type=AppointmentEvent.CONFIRMED, actor=actor,
        detail='Confirmed automatically: the customer accepted and there is no clash.' if confirmed_by is None else '',
    )
    for recipient in {sr.customer, appointment.handyman}:
        _notify(recipient, 'appointment', 'Appointment confirmed',
                f'Appointment {appointment.reference} for {sr.reference} is confirmed for '
                f'{appointment.appointment_date:%d %b %Y} ({appointment.time_slot}).',
                _appointments_link(recipient))


@transaction.atomic
def respond_to_appointment(appointment, customer, accept):
    appointment = Appointment.objects.select_for_update().select_related(
        'service_request', 'service_request__customer', 'handyman'
    ).get(pk=appointment.pk)
    if appointment.service_request.customer_id != customer.pk:
        raise ValidationError('Only the customer who made this request can respond.')
    if appointment.status != Appointment.STATUS_PENDING:
        raise ValidationError('This appointment proposal is no longer awaiting a response.')
    if appointment.customer_response != Appointment.CUSTOMER_PENDING:
        raise ValidationError('You have already responded to this proposal.')        
    if accept and appointment.appointment_date < timezone.localdate():
        raise ValidationError('This date has already passed. Ask for a new date.')
    appointment.customer_response = (Appointment.CUSTOMER_ACCEPTED if accept
                                     else Appointment.CUSTOMER_REJECTED)
    appointment.save(update_fields=['customer_response', 'updated_at'])
    kind = AppointmentEvent.CUSTOMER_ACCEPTED if accept else AppointmentEvent.CUSTOMER_REJECTED
    AppointmentEvent.objects.create(appointment=appointment, event_type=kind, actor=customer)

    # A service appointment is confirmed at once when there is no clash
    auto_confirmed = False
    if accept and appointment.appointment_type == Appointment.TYPE_SERVICE:
        try:
            with transaction.atomic():
                _check_can_confirm(appointment)
                _apply_confirmation(appointment, confirmed_by=None, actor=customer)
            auto_confirmed = True
        except ValidationError:
            auto_confirmed = False   # stays pending for the administrator
            appointment.refresh_from_db()

    detail_url = reverse('accounts_admin:appointment_detail', args=[appointment.pk])
    if auto_confirmed:
        admin_text = f'The customer accepted appointment {appointment.reference}. It was confirmed automatically.'
    elif accept:
        admin_text = f'The customer accepted appointment {appointment.reference}. It needs your confirmation.'
    else:
        admin_text = f'The customer declined appointment {appointment.reference}.'
    notify_admins('appointment', 'Customer responded to appointment', admin_text, detail_url)
    if not auto_confirmed:
        _notify(
            appointment.handyman, 'appointment', 'Customer responded to appointment',
            f'The customer {"accepted" if accept else "declined"} the appointment proposal for '
            f'{appointment.service_request.reference}.' +('' if accept else (' You can propose another date.' if appointment.appointment_type == Appointment.TYPE_SERVICE else ' The administrator will arrange another date.')),
            _appointments_link(appointment.handyman),
        )
    return appointment


@transaction.atomic
def confirm_appointment(appointment, admin_user):
    _require_admin(admin_user)
    appointment = Appointment.objects.select_for_update().select_related(
        'service_request', 'service_request__customer', 'handyman'
    ).get(pk=appointment.pk)
    _check_can_confirm(appointment)
    _apply_confirmation(appointment, confirmed_by=admin_user, actor=admin_user)
    return appointment


@transaction.atomic
def cancel_appointment(appointment, admin_user, reason):
    _require_admin(admin_user)
    appointment = Appointment.objects.select_for_update().select_related(
        'service_request', 'service_request__customer', 'handyman'
    ).get(pk=appointment.pk)
    reason = (reason or '').strip()
    if appointment.status not in (Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED):
        raise ValidationError('This appointment can no longer be cancelled.')
    if not reason:
        raise ValidationError('Give a reason for cancelling this appointment.')
    related_job = None
    if appointment.appointment_type == Appointment.TYPE_SERVICE:
        related_job = Job.objects.select_for_update().filter(
            service_request=appointment.service_request,
        ).exclude(status=Job.CANCELLED).order_by('-created_at').first()
    if related_job and related_job.status in (Job.IN_PROGRESS, Job.ON_HOLD, Job.COMPLETED):
        raise ValidationError('An appointment cannot be cancelled after work has started or completed.')
    appointment.status = Appointment.STATUS_CANCELLED
    appointment.cancellation_reason = reason[:300]
    appointment.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
    if related_job:
        related_job.status = Job.CANCELLED
        related_job.save(update_fields=['status', 'updated_at'])
    sr = appointment.service_request
    if appointment.appointment_type == Appointment.TYPE_SERVICE and sr.status == ServiceRequest.STATUS_BOOKED:
        sr.status = ServiceRequest.STATUS_ASSIGNED
        sr.save(update_fields=['status', 'updated_at'])
    AppointmentEvent.objects.create(appointment=appointment, event_type=AppointmentEvent.CANCELLED,
                                    actor=admin_user, detail=reason[:300])
    money = cancel_for_visit(sr) if appointment.appointment_type == Appointment.TYPE_INSPECTION else ''
    for recipient in {sr.customer, appointment.handyman}:
        _notify(recipient, 'appointment', 'Appointment cancelled',
                f'Appointment {appointment.reference} for {sr.reference} was cancelled: {reason[:200]}'
                + (f'.{money}' if money and recipient == sr.customer else ''),
                _appointments_link(recipient))
    return appointment



INSPECTION_REASON_MAX = 500


@transaction.atomic
def request_inspection(service_request, handyman, reason):
    """The handyman who accepted the request asks for a site visit before quoting."""
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=service_request.pk)
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError('Say why you need to inspect the job.')
    if len(reason) > INSPECTION_REASON_MAX:
        raise ValidationError(f'Keep the reason under {INSPECTION_REASON_MAX} characters.')
    if sr.status != ServiceRequest.STATUS_ASSIGNED or not sr.handyman_responses.filter(
            handyman=handyman, status=ServiceRequestAssignment.STATUS_ACCEPTED).exists():
        raise ValidationError('You can request an inspection only for a request you accepted and have not booked.')
    if current_quotations(sr).exists():
    if Quotation.objects.filter(request=sr).exclude(status=Quotation.CANCELLED).exists():
        raise ValidationError('A quotation already exists for this request.')
    if sr.inspection_requests.filter(handyman=handyman).exists():
        raise ValidationError('You already requested an inspection for this request.')
    if has_active_inspection_visit(sr):              # an earlier handyman's visit: the customer pays for one only
        raise ValidationError('An inspection visit already took place for this request. Quote from the details and photos.')
    try:
        with transaction.atomic():
            inspection = InspectionRequest.objects.create(
                service_request=sr, handyman=handyman, reason=reason, fee=inspection_fee())
    except IntegrityError:
        raise ValidationError('You already requested an inspection for this request.')
    notify_admins('service_request', 'Inspection requested',
                  f'{_name(handyman)} asked to inspect {sr.reference}: {reason} Waiting for the customer to answer.',
                  reverse('bookings:admin_request_detail', args=[sr.pk]))
    _notify(sr.customer, 'service_request', 'The handyman needs to inspect your job',
            f'{_name(handyman)} needs to see the job for {sr.reference} before quoting. '
            f'The visit costs MUR {inspection.fee:,.2f}. Please accept or decline it.',
            reverse('customer_portal:request_submitted', args=[sr.pk]) + '#inspection')
    return inspection


def latest_inspection(service_request):
    """The inspection asked for by the handyman who has the request now, or None."""
    accepted = service_request.handyman_responses.filter(
        status=ServiceRequestAssignment.STATUS_ACCEPTED).values('handyman')
    return service_request.inspection_requests.select_related('handyman').filter(handyman__in=accepted).first()


def can_answer_inspection(inspection):
    """The customer can still accept or decline: no answer, no quotation and no visit yet, request still open."""
    sr = inspection.service_request
    return (
        inspection.status == InspectionRequest.REQUESTED
        and sr.status == ServiceRequest.STATUS_ASSIGNED
        and sr.handyman_responses.filter(handyman=inspection.handyman_id,
                                         status=ServiceRequestAssignment.STATUS_ACCEPTED).exists()
        and not current_quotations(sr).exists()
        and not has_active_inspection_visit(sr, inspection.handyman_id)
        and not sr.quotations.exclude(status=Quotation.CANCELLED).exists()     # an earlier handyman's price
        and not has_active_inspection_visit(sr)
    )


def has_active_inspection_visit(service_request, handyman=None):
    """A visit that is proposed, confirmed or done. `handyman` (or their id): only that handyman's visits."""
    visits = service_request.appointments.filter(
        appointment_type=Appointment.TYPE_INSPECTION).exclude(status=Appointment.STATUS_CANCELLED)
    if handyman is not None:
        visits = visits.filter(handyman=handyman)
    return visits.exists()


@transaction.atomic
def answer_inspection(inspection, customer, accept):
    """The customer accepts or declines the visit and its fee. The handyman and the admins are told."""
    sr = ServiceRequest.objects.select_for_update().get(pk=inspection.service_request_id)
    inspection = InspectionRequest.objects.select_for_update().select_related('handyman').get(pk=inspection.pk)
    inspection.service_request = sr
    if sr.customer_id != customer.pk:
        raise ValidationError('Only the customer who made this request can answer.')
    if inspection.status in (InspectionRequest.ACCEPTED, InspectionRequest.DECLINED):
        raise ValidationError('You already answered this inspection request.')
    if not can_answer_inspection(inspection):
        raise ValidationError('This inspection request is no longer waiting for an answer.')
    inspection.status = InspectionRequest.ACCEPTED if accept else InspectionRequest.DECLINED
    inspection.responded_at = timezone.now()
    if inspection.fee is None:                    # asked for before the fee was saved on the inspection
        inspection.fee = inspection_fee()
    inspection.save(update_fields=['status', 'responded_at', 'fee'])
    if accept:
        title = 'Customer accepted the inspection'
        admin_text = f'The customer accepted the inspection for {sr.reference}. You can schedule the visit.'
        handyman_text = f'The customer accepted your inspection for {sr.reference}. The administrator will schedule the visit.'
    else:
        title = 'Customer declined the inspection'
        admin_text = f'The customer declined the inspection for {sr.reference}. The handyman can still quote without a visit.'
        handyman_text = f'The customer declined your inspection for {sr.reference}. You can still quote from the description and photos.'
    notify_admins('service_request', title, admin_text, reverse('bookings:admin_request_detail', args=[sr.pk]))
    _notify(inspection.handyman, 'service_request', title, handyman_text, reverse('dashboard:job_requests'))
    return inspection


def can_complete_inspection(visit):
    """A confirmed inspection visit can be marked as done once its time slot has started."""
    return (visit.appointment_type == Appointment.TYPE_INSPECTION and visit.status == Appointment.STATUS_CONFIRMED
            and _slot_start(visit) <= timezone.now()
            and visit.service_request.status not in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED))


@transaction.atomic
def complete_inspection(visit, actor):
    """The handyman (or an admin for them) marks the visit as done, so the quotation can be sent."""
    visit = Appointment.objects.select_for_update().select_related(
        'service_request', 'service_request__customer', 'handyman').get(pk=visit.pk)
    by_handyman = actor.pk == visit.handyman_id
    if not by_handyman:
        _require_admin(actor)
    elif not visit.service_request.handyman_responses.filter(
            handyman=actor, status=ServiceRequestAssignment.STATUS_ACCEPTED).exists():
        # A handyman who withdrew or was replaced keeps a read-only history (bookings/cancellation.py)
        raise ValidationError('You are no longer on this request. An administrator can mark the visit.')
    if visit.status == Appointment.STATUS_COMPLETED:
        raise ValidationError('This visit is already marked as done.')
    if visit.status == Appointment.STATUS_CONFIRMED and _slot_start(visit) > timezone.now():
        start = timezone.localtime(_slot_start(visit))
        raise ValidationError(f'This visit can be marked as done from {start:%H:%M} on {start.day} {start:%b %Y}.')
    if not can_complete_inspection(visit):
        raise ValidationError('Only a confirmed inspection visit can be marked as done.')
    visit.status = Appointment.STATUS_COMPLETED
    visit.save(update_fields=['status', 'updated_at'])
    AppointmentEvent.objects.create(appointment=visit, event_type=AppointmentEvent.COMPLETED, actor=actor)
    sr = visit.service_request
    _notify(sr.customer, 'appointment', 'Inspection visit done',
            f'The inspection for {sr.reference} is done. {_name(visit.handyman)} will send you a quotation next.',
            reverse('customer_portal:request_submitted', args=[sr.pk]))
    if by_handyman:
        notify_admins('appointment', 'Inspection visit done',
                      f'{_name(visit.handyman)} marked the inspection for {sr.reference} as done.',
                      reverse('accounts_admin:appointment_detail', args=[visit.pk]))
    else:
        _notify(visit.handyman, 'appointment', 'Inspection visit done',
                f'The inspection for {sr.reference} was marked as done. You can send your quotation.',
                reverse('dashboard:assigned_jobs') + f'?job=r{sr.pk}')
    return visit


def close_inspection(service_request, handyman):
    """The handyman quoted without waiting for the visit: an inspection that is not scheduled is not needed any more."""
    if has_active_inspection_visit(service_request, handyman):
        return
    accepted = service_request.inspection_requests.filter(handyman=handyman, status=InspectionRequest.ACCEPTED).exists()
    closed = service_request.inspection_requests.filter(
        handyman=handyman, status__in=[InspectionRequest.REQUESTED, InspectionRequest.ACCEPTED],
    ).update(status=InspectionRequest.CLOSED)
    if not closed:
        return
    held = refund_if_held(service_request)          # a paid visit was cancelled: the money goes back
    if accepted and not held:
        _notify(service_request.customer, 'service_request', 'Inspection not needed',
                f'{_name(handyman)} priced {service_request.reference} without the inspection visit, '
                'so there is no visit and nothing to pay for it.',
                reverse('customer_portal:request_submitted', args=[service_request.pk]))
