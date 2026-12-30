"""Money that follows by itself from what the customer approved (spec 3.1, 5.5a, 5.7a).

* issue_if_ready: the job invoice, as soon as the customer approves the Service Quotation.
* issue_additional_if_ready: the invoice for an approved higher material cost, paid before the extra is bought.
* record_unused_materials: the part of the material money that was not spent, recorded as a refund.
This module must not import payments.views or payments.quotations."""

from decimal import Decimal

from django.db.models import Sum
from django.urls import reverse
from django.db import transaction
from notifications.services import notify_admins, notify_user

from .models import Invoice, InvoicePayment, Refund


def paid_job_invoice(service_request):
    """The job invoice of this request when the customer has paid it in full, else None."""
    return Invoice.objects.filter(request=service_request, invoice_type=Invoice.JOB, status=Invoice.PAID).first()


def money_received(service_request):
    """True when the customer has paid something (a confirmed transfer) on this request's job invoice."""
    return InvoicePayment.objects.filter(invoice__request=service_request, invoice__invoice_type=Invoice.JOB,
                                         status=InvoicePayment.CLEARED).exists()


def issue_additional_if_ready(extra):
    """Bill the difference of a higher material cost the customer approved (spec 5.5a, 5.12), tell the customer
    and the administrators, and return the invoice (None when nothing was issued)."""
    invoice = Invoice.issue_additional_if_ready(extra)
    if invoice is None:
        return None
    reference = extra.request.reference
    notify_user(
        extra.request.customer, 'other', 'Invoice for the extra materials',
        f'{reference} \u00b7 Invoice {invoice.number} for MUR {invoice.total_amount:,.2f} covers the higher material '
        f'cost you approved. Pay it by bank transfer by {invoice.due_date:%d/%m/%Y}; your handyman buys the extra '
        'materials once the payment is confirmed.',
        url=reverse('payments:invoice_detail', args=[invoice.pk]))
    notify_admins(
        'other', 'Invoice issued for extra materials',
        f'{reference} \u00b7 Invoice {invoice.number} (MUR {invoice.total_amount:,.2f}) was issued automatically for '
        'an approved higher material cost. Confirm the transfer so the handyman can buy.',
        url=reverse('payments:invoice_list'))
    return invoice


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


@transaction.atomic
def record_unused_materials(final):
    """Record unused prepaid material money as pending refunds.

    Refunds may be allocated across the original job invoice
    and subsequent additional material invoices.

    Returns the first created Refund, or None.
    """
    invoice = paid_job_invoice(final.request)

    if invoice is None:
        return None

    invoice = Invoice.objects.select_for_update().get(
        pk=invoice.pk
    )

    additional = list(
        Invoice.objects.select_for_update().filter(
            request=final.request,
            invoice_type=Invoice.ADDITIONAL,
            status=Invoice.PAID,
        ).order_by('-pk')
    )

    invoices = [invoice] + additional

    if Refund.objects.filter(
        invoice__in=invoices,
        reason=Refund.UNUSED_MATERIALS,
    ).exclude(status=Refund.CANCELLED).exists():
        return None

    paid_for = sum(
        (item.materials_amount for item in invoices),
        Decimal('0'),
    )

    if final.total_amount > paid_for:
        notify_admins(
            'other',
            'Extra materials not yet paid',
            f'{final.request.reference} · The materials cost '
            f'MUR {final.total_amount - paid_for:,.2f} more '
            'than the customer paid. Collect the difference.',
            url=reverse(
                'bookings:admin_request_detail',
                args=[final.request_id],
            ),
        )
        return None

    remaining = paid_for - final.total_amount

    if remaining <= 0:
        return None

    refunds = []

    for source in additional + [invoice]:
        if remaining <= 0:
            break

        amount = min(
            remaining,
            source.materials_amount,
            source.refundable,
        )

        if amount <= 0:
            continue

        refund = Refund.objects.create(
            invoice=source,
            kind=Refund.REFUND,
            reason=Refund.UNUSED_MATERIALS,
            amount=amount,
            note=(
                f'Paid for materials: MUR {paid_for:,.2f}. '
                f'Receipts: MUR {final.materials_amount:,.2f}. '
                f'Final material quotation: '
                f'MUR {final.total_amount:,.2f}. '
                f'Refund allocated to invoice {source.number}.'
            ),
        )

        refunds.append(refund)
        remaining -= amount

    reference = final.request.reference

    if remaining > 0:
        notify_admins(
            'other',
            'Unused material refund requires review',
            f'{reference} · MUR {remaining:,.2f} could not '
            'be allocated to the available invoice balances. '
            'Review previous refunds and payments.',
            url=reverse('payments:refund_list'),
        )

    if not refunds:
        return None

    for refund in refunds:
        notify_user(
            final.request.customer,
            'other',
            'Refund being processed',
            f'{reference} · MUR {refund.amount:,.2f} '
            'of the material money was not spent and '
            'is being refunded to you.',
            url=reverse(
                'payments:refund_detail',
                args=[refund.pk],
            ),
        )

    total_refund = sum(
        (refund.amount for refund in refunds),
        Decimal('0'),
    )

    notify_admins(
        'other',
        'Unused material money to refund',
        f'{reference} · MUR {total_refund:,.2f} was not '
        'spent on materials. Review the pending refunds '
        'in Refunds and credits.',
        url=reverse('payments:refund_list'),
    )

    return refunds[0]
