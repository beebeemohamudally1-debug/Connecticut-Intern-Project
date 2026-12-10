"""Money that follows by itself from what the customer approved (spec 3.1, 5.7a).

* issue_if_ready: the job invoice, as soon as the customer approves the Service Quotation.
* record_unused_materials: the part of the material money that was not spent, recorded as a refund.
This module must not import payments.views or payments.quotations."""

from django.urls import reverse

from notifications.services import notify_admins, notify_user

from .models import Invoice, Refund


def paid_job_invoice(service_request):
    """The job invoice of this request when the customer has paid it in full, else None."""
    return Invoice.objects.filter(request=service_request, invoice_type=Invoice.JOB, status=Invoice.PAID).first()


def issue_if_ready(service_request):
    """Issue the job invoice when the customer has approved the Service Quotation, tell the customer and the
    administrators, and return it (None when nothing was issued). Safe to call more than once."""
    invoice = Invoice.issue_job_if_ready(service_request)
    if invoice is None:
        return None
    reference = service_request.reference
    notify_user(
        service_request.customer, 'other', 'Invoice ready to pay',
        f'{reference} \u00b7 Invoice {invoice.number} for MUR {invoice.total_amount:,.2f} is ready. '
        f'Pay it by bank transfer by {invoice.due_date:%d/%m/%Y}.',
        url=reverse('payments:invoice_detail', args=[invoice.pk]))
    notify_admins(
        'other', 'Invoice issued',
        f'{reference} \u00b7 Invoice {invoice.number} (MUR {invoice.total_amount:,.2f}) was issued automatically. '
        'Confirm the customer\'s transfer when it arrives.',
        url=reverse('payments:invoice_list'))
    return invoice


def record_unused_materials(final):
    """Once the final material quotation is known, the customer may have paid for more materials than were
    bought. Record that unused part as a refund (pending: the administrator sends it, or cancels it and records a
    credit instead). Returns the Refund, or None when there is nothing to give back."""
    invoice = paid_job_invoice(final.request)
    if invoice is None:
        return None             # older requests: the invoice follows the final quotation, nothing was prepaid
    if invoice.refunds.filter(reason=Refund.UNUSED_MATERIALS).exclude(status=Refund.CANCELLED).exists():
        return None
    paid_for = invoice.materials_amount
    if final.total_amount > paid_for:
        # A higher material cost was approved after the invoice was paid. The difference is not billed yet.
        notify_admins(
            'other', 'Extra materials not yet paid',
            f'{final.request.reference} \u00b7 The materials cost MUR {final.total_amount - paid_for:,.2f} more than '
            'the customer paid. Collect the difference from the customer.',
            url=reverse('bookings:admin_request_detail', args=[final.request_id]))
        return None
    amount = min(paid_for - final.total_amount, invoice.refundable)
    if amount <= 0:
        return None
    refund = Refund.objects.create(
        invoice=invoice, kind=Refund.REFUND, reason=Refund.UNUSED_MATERIALS, amount=amount,
        note=f'Paid for materials: MUR {paid_for:,.2f}. The receipts came to MUR {final.materials_amount:,.2f}; '
             f'the final material quotation is MUR {final.total_amount:,.2f}.')
    reference = final.request.reference
    notify_user(
        final.request.customer, 'other', 'Refund being processed',
        f'{reference} \u00b7 MUR {amount:,.2f} of the material money was not spent and is being refunded to you.',
        url=reverse('payments:refund_detail', args=[refund.pk]))
    notify_admins(
        'other', 'Unused material money to refund',
        f'{reference} \u00b7 MUR {amount:,.2f} was not spent on materials. Send the refund (or record a credit) '
        'from Refunds and credits.',
        url=reverse('payments:refund_list'))
    return refund
