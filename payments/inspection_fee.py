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
    if invoice.status == Invoice.PAID and invoice.refundable <= 0:
        return ''                                         # already refunded
    notify_admins(
        'other', 'Inspection cancelled after payment',
        f'{service_request.reference} \u00b7 The visit was cancelled, but {invoice.number} has money confirmed or '
        'reported on it. Schedule a new visit (the same payment covers it) or record a refund.',
        url=reverse('bookings:admin_request_detail', args=[service_request.pk]))
    return f' Your payment on {invoice.number} is kept: we will arrange a new visit or a refund.'


def refund_if_held(service_request):
    """The inspection is not needed any more and no visit is scheduled: money held on its fee goes back to the
    customer. The admin records the refund (payments team's page); both sides are told. Returns True if money is held."""
    invoice = live_invoice(service_request)
    if invoice is None or not _money_held(invoice):
        return False
    notify_admins(
        'other', 'Refund the inspection fee',
        f'{service_request.reference} \u00b7 The inspection is not needed any more and no visit will take place. '
        f'Record a refund of the money held on {invoice.number}.',
        url=reverse('payments:invoice_detail', args=[invoice.pk]))
    notify_user(
        service_request.customer, 'other', 'Inspection fee refund',
        f'{service_request.reference} \u00b7 The inspection visit will not take place, so your payment on '
        f'{invoice.number} will be refunded.',
        url=reverse('payments:invoice_detail', args=[invoice.pk]))
    return True
