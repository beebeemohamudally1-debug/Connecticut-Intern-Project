"""One list of what a customer has paid. Payment History and the customer dashboard both read it, so they
agree with the invoice page (which reads the same invoice payments)."""
from types import SimpleNamespace

from django.db.models import Q
from django.utils import timezone

from .models import Invoice, InvoicePayment, Payment, Refund


def customer_payment_rows(user, include_refunds=False):
    """Newest first. Every confirmed bank transfer (with its receipt and the balance left after it), the
    transfers the customer reported that wait for the administrator, and older payments that were recorded
    against a quotation before invoices existed. Refunds and credits are added only with include_refunds=True
    (the Payments page); other lists of payments, such as the customer History page, do not get them."""
    rows = []
    transfers = (InvoicePayment.objects.filter(invoice__request__customer=user)
                 .exclude(invoice__status=Invoice.CANCELLED, invoice__replaced_by__isnull=True)
                 .exclude(credit_from__isnull=False)      # money of a replaced invoice: its transfer is already here
                 .select_related('invoice', 'invoice__request', 'receipt'))
    for p in transfers:
        receipt = getattr(p, 'receipt', None) if p.is_cleared else None
        rows.append(SimpleNamespace(
            kind='transfer', pk=p.pk, code=f'TRF-{p.pk}', date=p.date_received, amount=p.amount,
            method=p.get_method_display(), reference=p.reference or '-', confirmed=p.is_cleared,
            status_label={InvoicePayment.CLEARED: 'Confirmed', InvoicePayment.CLOSED: 'Closed (invoice already paid)'}.get(
                p.status, 'Awaiting verification'),
            request_reference=p.invoice.request.reference, invoice=p.invoice, receipt=receipt,
            balance_after=receipt.balance_after if receipt else None, detail=''))
    # Older payments. One that belongs to an invoice with transfers is already shown above, so it is not repeated.
    older = (Payment.objects.filter(quotation__request__customer=user)
             .exclude(Q(quotation__labour_invoices__payments__isnull=False)
                      | Q(quotation__material_invoices__payments__isnull=False))
             .select_related('quotation__request').distinct())
    for p in older:
        rows.append(SimpleNamespace(
            kind='quotation', pk=p.pk, code=f'PMT-{p.pk}', date=p.date_received, amount=p.amount,
            method=p.get_method_display(), reference=p.reference or '-', confirmed=True,
            status_label='Confirmed', request_reference=p.quotation.request.reference, invoice=None,
            receipt=None, balance_after=None, detail=''))
    # Refunds and credits against the invoices above (cancelled ones are not shown)
    refunds = (Refund.objects.filter(invoice__request__customer=user).exclude(status=Refund.CANCELLED)
               .select_related('invoice', 'invoice__request') if include_refunds else Refund.objects.none())
    for r in refunds:
        done = r.status == Refund.COMPLETED
        rows.append(SimpleNamespace(
            kind='refund', pk=r.pk, code=f'REF-{r.pk}', date=timezone.localtime(r.completed_at if done else r.created_at).date(),
            amount=r.amount, method=r.get_kind_display(), reference=r.reference or '-', confirmed=done,
            status_label=r.customer_status, request_reference=r.invoice.request.reference, invoice=r.invoice,
            receipt=None, balance_after=None, detail=r.get_reason_display()))
    rows.sort(key=lambda r: (r.date, r.kind, r.pk), reverse=True)
    return rows