"""Transactional service-request and appointment workflow operations."""
from datetime import datetime, time, timedelta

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


def _require_admin(user):
    if not user or not user.is_authenticated or not user.is_staff or not (
        user.is_superuser or user.role == 'admin'
    ):
        raise ValidationError('Only an administrator can perform this action.')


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
        raise ValidationError('You can choose another handyman after the current one declines, or has not '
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
        offer.status = ServiceRequestAssignment.STATUS_WITHDRAWN
        offer.save(update_fields=['status'])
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
    _withdraw_open_offers(sr, f'{sr.reference} was declined by the administrator.')
    sr.status = ServiceRequest.STATUS_CANCELLED
    sr.save(update_fields=['status', 'updated_at'])
    cancel_unpaid_invoices(sr)         # e.g. an inspection fee already issued; money already paid is never touched
    reason = (reason or '').strip()[:300]
    _notify(
        sr.customer, 'service_request', 'Request declined',
        f'{sr.reference} was declined by the administrator.' + (f' Reason: {reason}' if reason else ''),
        reverse('customer_portal:request_submitted', args=[sr.pk]),
    )
    return sr


def _slot_start(appointment):
    start = time(8, 0) if appointment.time_slot == ServiceRequest.SLOT_MORNING else time(13, 0)
    return timezone.make_aware(datetime.combine(appointment.appointment_date, start))


@transaction.atomic
def create_appointment_proposal(*, service_request, handyman, appointment_type, day, slot, notes, actor):
    _require_admin(actor)
    service_request = ServiceRequest.objects.select_for_update().select_related('customer').get(
        pk=service_request.pk
    )
    if appointment_type not in (Appointment.TYPE_INSPECTION, Appointment.TYPE_SERVICE):
        raise ValidationError('Choose a valid appointment type.')
    if day < timezone.localdate():
        raise ValidationError('The appointment date cannot be in the past.')
    if slot not in dict(ServiceRequest.SLOT_CHOICES):
        raise ValidationError('Choose a valid appointment time slot.')
    if not ServiceRequestAssignment.objects.filter(
        service_request=service_request, handyman=handyman,
        status=ServiceRequestAssignment.STATUS_ACCEPTED,
    ).exists():
        raise ValidationError('The handyman must accept the request first.')
    if appointment_type == Appointment.TYPE_SERVICE and not service_payment_readiness(service_request)['ready']:
        raise ValidationError('The service quotation and any material quotation must be accepted and fully paid.')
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
    link = reverse('bookings:my_appointments')
    for recipient in {service_request.customer, handyman}:
        _notify(recipient, 'appointment', 'Appointment proposal',
                f'An appointment was proposed for {service_request.reference} on {day:%d %b %Y} ({slot}).', link)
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
                reverse('bookings:my_appointments'))
    return appointment


@transaction.atomic
def respond_to_appointment(appointment, customer, accept):
    appointment = Appointment.objects.select_for_update().select_related(
        'service_request', 'handyman'
    ).get(pk=appointment.pk)
    if appointment.service_request.customer_id != customer.pk:
        raise ValidationError('Only the customer who made this request can respond.')
    if appointment.status != Appointment.STATUS_PENDING:
        raise ValidationError('This appointment proposal is no longer awaiting a response.')
    if appointment.customer_response != Appointment.CUSTOMER_PENDING:
        raise ValidationError('You have already responded to this proposal.')
    appointment.customer_response = (Appointment.CUSTOMER_ACCEPTED if accept
                                     else Appointment.CUSTOMER_REJECTED)
    appointment.save(update_fields=['customer_response', 'updated_at'])
    kind = AppointmentEvent.CUSTOMER_ACCEPTED if accept else AppointmentEvent.CUSTOMER_REJECTED
    AppointmentEvent.objects.create(appointment=appointment, event_type=kind, actor=customer)
    notify_admins(
        'appointment', 'Customer responded to appointment',
        f'The customer {"accepted" if accept else "declined"} appointment APT-{1000 + appointment.pk}.',
        reverse('accounts_admin:appointment_detail', args=[appointment.pk]),
    )
    _notify(
        appointment.handyman, 'appointment', 'Customer responded to appointment',
        f'The customer {"accepted" if accept else "declined"} the appointment proposal for {appointment.service_request.reference}.',
        reverse('bookings:my_appointments'),
    )
    return appointment


@transaction.atomic
def confirm_appointment(appointment, admin_user):
    _require_admin(admin_user)
    appointment = Appointment.objects.select_for_update().select_related(
        'service_request', 'service_request__customer', 'handyman'
    ).get(pk=appointment.pk)
    if appointment.status != Appointment.STATUS_PENDING:
        raise ValidationError('Only a pending appointment can be confirmed.')
    if appointment.customer_response != Appointment.CUSTOMER_ACCEPTED:
        raise ValidationError('Wait for the customer to accept this proposal before confirming it.')
    if appointment.service_request.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        raise ValidationError('The related service request is no longer active.')
    if Appointment.objects.filter(
        handyman=appointment.handyman, appointment_date=appointment.appointment_date,
        time_slot=appointment.time_slot, status=Appointment.STATUS_CONFIRMED,
    ).exclude(pk=appointment.pk).exists():
        raise ValidationError('The handyman already has a confirmed appointment in this slot.')
    if appointment.appointment_type == Appointment.TYPE_INSPECTION and not fee_covered(appointment.service_request):
        raise ValidationError('The inspection fee must be paid in full before the visit is confirmed.')
    appointment.status = Appointment.STATUS_CONFIRMED
    appointment.confirmed_by = admin_user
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
    AppointmentEvent.objects.create(appointment=appointment, event_type=AppointmentEvent.CONFIRMED,
                                    actor=admin_user)
    for recipient in {sr.customer, appointment.handyman}:
        _notify(recipient, 'appointment', 'Appointment confirmed',
                f'Appointment APT-{1000 + appointment.pk} for {sr.reference} is confirmed.',
                reverse('bookings:my_appointments'))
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
                f'Appointment APT-{1000 + appointment.pk} for {sr.reference} was cancelled: {reason[:200]}'
                + (f'.{money}' if money and recipient == sr.customer else ''),
                reverse('bookings:my_appointments'))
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
    # A declined or expired quotation belongs to an earlier handyman, who was released
    if Quotation.objects.filter(request=sr).exclude(status__in=[Quotation.DECLINED, Quotation.EXPIRED]).exists():
        raise ValidationError('A quotation already exists for this request.')
    if sr.inspection_requests.filter(handyman=handyman).exists():
        raise ValidationError('You already requested an inspection for this request.')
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
        and not sr.quotations.exists()
        and not has_active_inspection_visit(sr)
    )


def has_active_inspection_visit(service_request):
    return service_request.appointments.filter(
        appointment_type=Appointment.TYPE_INSPECTION).exclude(status=Appointment.STATUS_CANCELLED).exists()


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
    if has_active_inspection_visit(service_request):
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
