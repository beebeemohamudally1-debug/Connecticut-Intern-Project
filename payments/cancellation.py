"""One place that cancels a request's unpaid invoices when the request is cancelled or declined.

Only invoices that are still awaiting payment AND have no money behind them are cancelled. An invoice with a
confirmed transfer, or with a transfer the customer reported that nobody has checked yet, is never touched: it
is left for the administrator, who handles the money as a refund or credit (spec 5.7a, 3.4)."""
from django.db import transaction
from django.urls import reverse

from notifications.services import notify_admins

from .models import Invoice, InvoicePayment


def cancel_unpaid_invoices(service_request, notify=True):
    """Cancel every unpaid invoice of the request. Returns (cancelled, kept): the invoices cancelled and the
    awaiting-payment invoices left alone because money was confirmed or reported on them.
    notify=False: the caller tells the administrators about the kept ones itself (bookings/cancellation.py)."""
    cancelled, kept = [], []
    with transaction.atomic():
        invoices = (Invoice.objects.select_for_update()
                    .filter(request=service_request, status=Invoice.ISSUED).order_by('pk'))
        for invoice in list(invoices):
            if invoice.payments.filter(status__in=[InvoicePayment.CLEARED, InvoicePayment.PENDING]).exists():
                kept.append(invoice)
                continue
            invoice.status = Invoice.CANCELLED
            invoice.save(update_fields=['status'])
            cancelled.append(invoice)
    kept = [i for i in kept if not i.closed_by_refund]      # a refund is already recorded: nothing to decide
    if kept and notify:
        ref = service_request.reference
        notify_admins('other', f"Check the money on cancelled request {ref}",
                      f"{ref} was cancelled, but " + ', '.join(i.number for i in kept)
                      + " still has money confirmed or reported on it, so it was not cancelled. Decide on a refund or credit.",
                      url=reverse('bookings:admin_request_detail', args=[service_request.pk]))
    return cancelled, kept
