"""Notifications when the administrator confirms a bank transfer (spec 3.6)."""
from django.urls import reverse

from notifications.services import notify_user

from .models import Invoice


def payment_confirmed(payment):
    """Tell the customer that a transfer was confirmed (with the balance left and a link to the receipt). When an
    invoice for the job or for extra materials is now paid in full, tell the handyman that the materials can be
    bought. Call it once, right after a payment was newly confirmed."""
    invoice = payment.invoice
    if invoice.request_id is None:            # subscriptions have no customer here
        return
    service_request = invoice.request
    receipt = payment.receipt
    if receipt.balance_after > 0:
        text = (f'MUR {payment.amount:,.2f} received for {invoice.number}. '
                f'MUR {receipt.balance_after:,.2f} is still to pay. Your receipt is ready.')
    else:
        text = f'MUR {payment.amount:,.2f} received for {invoice.number}. It is paid in full. Your receipt is ready.'
    notify_user(service_request.customer, 'other', 'Payment confirmed', f'{service_request.reference} · {text}',
                url=reverse('payments:receipt_detail', args=[receipt.pk]))
    if receipt.balance_after == 0 and invoice.invoice_type in (Invoice.JOB, Invoice.ADDITIONAL):
        what = ('The extra materials are paid for. You can now buy them and upload the receipts.'
                if invoice.invoice_type == Invoice.ADDITIONAL else
                'The invoice is paid in full. You can now buy the materials (if any) and upload the receipts.')
        notify_user(invoice.handyman, 'other', 'Invoice paid: you can buy the materials',
                    f'{service_request.reference} · {invoice.number}. {what}',
                    url=reverse('payments:my_materials'))
