"""The inspection fee invoice, kept in step with the inspection visit.

* issue_for_visit: when the admin schedules the visit, the system issues the fee the customer agreed to.
* move_deadline: a new visit date gives a new payment deadline. It never makes a second invoice.
* cancel_for_visit: when the visit is cancelled, the unpaid invoice is cancelled. Money is never touched."""
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from notifications.services import notify_admins, notify_user

from .models import Invoice, InvoicePayment, default_due_date


def live_invoice(service_request):
    """The request's inspection fee invoice that is awaiting payment or paid, or None."""
    return Invoice.objects.filter(request=service_request, invoice_type=Invoice.INSPECTION,
                                  status__in=[Invoice.ISSUED, Invoice.PAID]).first()


def _deadline(day):
    """The usual deadline, but never after the visit."""
    return max(min(default_due_date(), day), timezone.localdate())


def issue_for_visit(service_request, inspection, day):
    """Issue the fee for a visit on `day` and tell the customer. An invoice that is still live is used again
    (the first visit was cancelled after the customer paid or reported a transfer)."""
    invoice = live_invoice(service_request)
    if invoice is not None:
        if invoice.status == Invoice.PAID and invoice.refundable <= 0:
            raise ValidationError('The inspection fee was already refunded, so a new visit cannot be scheduled. '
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
    if invoice.status == Invoice.PAID and invoice.refundable <= 0:
        return ''                                         # already refunded
    notify_admins(
        'other', 'Inspection cancelled after payment',
        f'{service_request.reference} \u00b7 The visit was cancelled, but {invoice.number} has money confirmed or '
        'reported on it. Schedule a new visit (the same payment covers it) or record a refund.',
        url=reverse('bookings:admin_request_detail', args=[service_request.pk]))
    return f' Your payment on {invoice.number} is kept: we will arrange a new visit or a refund.'
