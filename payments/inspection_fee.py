"""The inspection fee invoice, kept in step with the inspection visit.

* issue_for_visit: when the admin schedules the visit, the system issues the fee the customer agreed to.
* move_deadline: a new visit date gives a new payment deadline. It never makes a second invoice.
* cancel_for_visit: when the visit is cancelled, the unpaid invoice is cancelled. Money is never touched.
* fee_covered: the visit can be confirmed only when the money kept on the invoice covers the whole fee.
* refund_if_held: the visit will not happen (the handyman quoted after it was cancelled), so held money is refunded."""
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from notifications.services import notify_admins, notify_user

from .models import Invoice, InvoicePayment, default_due_date


def live_invoice(service_request):
    """The request's inspection fee invoice that is awaiting payment or paid, or None."""
    return Invoice.objects.filter(request=service_request, invoice_type=Invoice.INSPECTION,
                                  status__in=[Invoice.ISSUED, Invoice.PAID]).first()


def deadline_for(day):
    """The usual deadline, but never after the visit."""
    return max(min(default_due_date(), day), timezone.localdate())


_deadline = deadline_for


def covers_fee(invoice):
    """Paid, and the money kept after any refund is still the whole fee."""
    return invoice is not None and invoice.status == Invoice.PAID and invoice.refundable >= invoice.total_amount


def fee_covered(service_request):
    return covers_fee(live_invoice(service_request))


def fee_refunded(service_request):
    """The fee was paid, then part or all of it refunded: no new visit can use it (issue_for_visit refuses)."""
    invoice = live_invoice(service_request)
    return invoice is not None and invoice.status == Invoice.PAID and not covers_fee(invoice)


def has_open_visit(service_request):
    from bookings.models import Appointment
    return Appointment.objects.filter(service_request=service_request, appointment_type=Appointment.TYPE_INSPECTION,
                                      status__in=[Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED]).exists()


def fee_used(service_request):
    """A visit was made on this request, so a paid fee has been earned: it is never offered back, even when a
    later visit (for example a replacement handyman's) is cancelled or not needed."""
    from bookings.models import Appointment
    return Appointment.objects.filter(service_request=service_request, appointment_type=Appointment.TYPE_INSPECTION,
                                      status=Appointment.STATUS_COMPLETED).exists()


def _money_held(invoice):
    """Confirmed money not refunded yet, or a transfer the customer reported that is not checked yet."""
    return invoice.refundable > 0 or invoice.payments.filter(status=InvoicePayment.PENDING).exists()


def issue_for_visit(service_request, inspection, day):
    """Issue the fee for a visit on `day` and tell the customer. An invoice that is still live is used again
    (the first visit was cancelled after the customer paid or reported a transfer)."""
    invoice = live_invoice(service_request)
    if invoice is not None:
        if invoice.status == Invoice.PAID and not covers_fee(invoice):
            raise ValidationError('Part or all of the inspection fee was refunded, so a new visit cannot be scheduled. '
                                  'The handyman can quote without a visit.')
        move_deadline(service_request, day)
        return invoice
    invoice = Invoice.issue_inspection(None, service_request, _deadline(day), inspection.reason, fee=inspection.fee)
    notify_user(
        service_request.customer, 'other', 'Inspection fee ready to pay',
        f'{service_request.reference} \u00b7 Invoice {invoice.number} for MUR {invoice.total_amount:,.2f} is ready. '
        f'Accept the visit date, then pay by bank transfer by {invoice.due_date:%d/%m/%Y}. '
        'The visit is confirmed once your payment is confirmed.',
        url=reverse('payments:invoice_detail', args=[invoice.pk]))
    return invoice


def move_deadline(service_request, day):
    invoice = live_invoice(service_request)
    if invoice is not None and invoice.status == Invoice.ISSUED:
        invoice.due_date = _deadline(day)
        invoice.save(update_fields=['due_date'])


def cancel_for_visit(service_request):
    """Cancel the unpaid fee of a cancelled visit. Returns a sentence for the customer ('' without an invoice)."""
    invoice = (Invoice.objects.select_for_update().filter(
        request=service_request, invoice_type=Invoice.INSPECTION,
        status__in=[Invoice.ISSUED, Invoice.PAID]).first())
    if invoice is None:
        return ''
    has_money = invoice.payments.filter(status__in=[InvoicePayment.CLEARED, InvoicePayment.PENDING]).exists()
    if invoice.status == Invoice.ISSUED and not has_money:
        invoice.status = Invoice.CANCELLED
        invoice.save(update_fields=['status'])
        return f' Invoice {invoice.number} was cancelled too, so there is nothing to pay.'
    if invoice.status == Invoice.PAID and (invoice.refundable <= 0 or fee_used(service_request)):
        return ''                                         # already refunded, or used by an earlier visit
    notify_admins(
        'other', 'Inspection cancelled after payment',
        f'{service_request.reference} \u00b7 The visit was cancelled, but {invoice.number} has money confirmed or '
        'reported on it. Schedule a new visit (the same payment covers it) or record a refund.',
        url=reverse('bookings:admin_request_detail', args=[service_request.pk]))
    return f' Your payment on {invoice.number} is kept: we will arrange a new visit or a refund.'


def refund_if_held(service_request):
    """The inspection is not needed any more and no visit is scheduled: money held on its fee goes back to the
    customer. Confirmed money: the admin records the refund. A transfer only reported: the admin first checks it
    arrived, so the customer is not promised a refund of money not received. Returns True if money is held."""
    invoice = live_invoice(service_request)
    if invoice is None or not _money_held(invoice) or (invoice.status == Invoice.PAID and fee_used(service_request)):
        return False
    ref, url = service_request.reference, reverse('payments:invoice_detail', args=[invoice.pk])
    if invoice.refundable > 0:
        notify_admins(
            'other', 'Refund the inspection fee',
            f'{ref} \u00b7 The inspection is not needed any more and no visit will take place. '
            f'Record a refund of the money held on {invoice.number}.',
            url=reverse('payments:refund_create', args=[invoice.pk]))
        notify_user(service_request.customer, 'other', 'Inspection fee refund',
                    f'{ref} \u00b7 The inspection visit will not take place, so your payment on {invoice.number} '
                    'will be refunded.', url=url)
        return True
    report = invoice.payments.filter(status=InvoicePayment.PENDING).order_by('pk').first()
    notify_admins(
        'other', 'Check the inspection fee transfer',
        f'{ref} \u00b7 The inspection is not needed any more and no visit will take place. The customer reported a '
        f'transfer on {invoice.number}: check it reached the bank account, confirm it, then record a refund.',
        url=reverse('payments:invoice_record_payment', args=[invoice.pk]) + f'?submission={report.pk}')
    notify_user(service_request.customer, 'other', 'Inspection fee transfer',
                f'{ref} \u00b7 The inspection visit will not take place. We are checking the transfer you reported '
                f'on {invoice.number}; once it is confirmed, it will be refunded.', url=url)
    return True


def money_summary(invoice):
    """What the customer's Payment box shows once nothing is left to pay: paid, refunded, refund being processed and
    a reported transfer still being checked. None while the fee is still to be paid for an open visit."""
    from .models import Refund
    if invoice.status == Invoice.ISSUED and has_open_visit(invoice.request):
        return None
    refunds = invoice.refunds.exclude(status=Refund.CANCELLED)
    return {
        'paid': invoice.confirmed_total,
        'reported': sum(p.amount for p in invoice.payments.filter(status=InvoicePayment.PENDING)),
        'refunded': sum(r.amount for r in refunds if r.status == Refund.COMPLETED),
        'processing': sum(r.amount for r in refunds if r.status == Refund.PENDING),
    }


def customer_status(invoice):
    """(badge, sentence) for the customer's inspection fee page, from the visit and any refunds."""
    from bookings.models import Appointment, InspectionRequest
    from .models import Refund
    if invoice.status == Invoice.ISSUED and not has_open_visit(invoice.request):
        return 'Checking transfer', ('The visit was cancelled. We are checking the transfer you reported; once it is '
                                     'confirmed, it is kept for a new visit or refunded.')
    if invoice.status != Invoice.PAID:
        return invoice.status_label, ('The inspection fee is paid in one transfer. The visit is confirmed once the '
                                      'administrator confirms your payment.')
    visits = Appointment.objects.filter(service_request=invoice.request_id, appointment_type=Appointment.TYPE_INSPECTION)
    if visits.filter(status=Appointment.STATUS_COMPLETED).exists():
        return 'Paid', 'Paid. The visit is done. Your receipt is listed below.'
    if visits.filter(status=Appointment.STATUS_CONFIRMED).exists():
        return 'Paid', 'Paid. The visit is confirmed. Your receipt is listed below.'
    if visits.filter(status=Appointment.STATUS_PENDING).exists():
        return 'Paid', 'Paid. The visit is confirmed once the date is agreed. Your receipt is listed below.'
    refunds = invoice.refunds.exclude(status=Refund.CANCELLED)
    done = sum(r.amount for r in refunds if r.status == Refund.COMPLETED)
    if refunds.filter(status=Refund.PENDING).exists():
        return 'Refund in progress', 'The visit was cancelled. Your refund is being processed.'
    if done and done >= invoice.confirmed_total:
        return 'Refunded', 'The visit was cancelled. Your payment was refunded.'
    if done:
        return 'Partly refunded', 'The visit was cancelled. Part of your payment was refunded.'
    still_wanted = InspectionRequest.objects.filter(
        service_request=invoice.request_id, status=InspectionRequest.ACCEPTED).exists()
    if still_wanted:
        return 'Paid', ('The visit was cancelled. Your payment is kept for a new visit, or refunded if no visit '
                        'takes place.')
    return 'Refund due', 'The visit was cancelled and is not needed any more, so your payment will be refunded.'
