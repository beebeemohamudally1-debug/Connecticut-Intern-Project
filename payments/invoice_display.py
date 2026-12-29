"""What the customer's invoice list and invoice page show once refunds come in.

The invoice's own status stays "Paid" after a refund (a refund is a separate record), so these helpers add the
refund side for the customer: a badge for the list, and the Payment / Refund box that replaces How to pay once
nothing is left to pay. Inspection fees use the visit as well (inspection_fee.customer_status)."""
from .models import Invoice, Refund


def refund_totals(invoice):
    """Refunded, credited and still-being-processed amounts. Cancelled refunds do not count."""
    totals = {'refunded': 0, 'credited': 0, 'processing': 0}
    for refund in invoice.refunds.all():
        if refund.status == Refund.PENDING:
            totals['processing'] += refund.amount
        elif refund.status == Refund.COMPLETED:
            totals['credited' if refund.kind == Refund.CREDIT else 'refunded'] += refund.amount
    return totals


def customer_badge(invoice):
    if invoice.is_inspection:
        from .inspection_fee import customer_status
        return customer_status(invoice)[0]
    if invoice.replaced_by_id:            # a new handyman's price: the money moved to the new invoice
        return invoice.status_label
    totals = refund_totals(invoice)
    paid = invoice.confirmed_total
    if totals['processing']:
        return 'Refund in progress'
    back = totals['refunded'] + totals['credited']
    if paid and back >= paid:
        return 'Refunded' if totals['refunded'] else 'Credited'
    if back and invoice.status != Invoice.PAID:
        return 'Partly refunded'          # money came back before the invoice was paid in full: no more to pay
    return invoice.status_label


def takes_payments(invoice):
    """Still waiting for money: unpaid or partly paid, no refund recorded against it, the job not cancelled and
    not waiting for a new handyman's price."""
    return (invoice.status == Invoice.ISSUED and not any(r.status != Refund.CANCELLED for r in invoice.refunds.all())
            and not invoice.request_cancelled and not invoice.on_pause)


def customer_money(invoice):
    """The job invoice's Payment / Refund box, or None while the invoice still takes payments (How to pay)."""
    if takes_payments(invoice):
        return None
    totals = refund_totals(invoice)
    paid = invoice.confirmed_total
    back = totals['refunded'] + totals['credited']
    if invoice.status != Invoice.PAID:
        note = ('A refund is being processed on this invoice, so nothing more is due.' if totals['processing'] else
                'Money was refunded on this invoice, so nothing more is due.')
    elif totals['processing']:
        note = 'Paid in full. A refund is being processed.'
    elif back and back >= paid:
        note = 'Paid in full, then refunded.' if totals['refunded'] else 'Paid in full, then credited.'
    elif back:
        note = 'Paid in full. Part of your payment was refunded.' if totals['refunded'] else \
               'Paid in full. Part of your payment was credited.'
    else:
        note = 'Paid in full. Your receipts are listed below.'
    return {'paid': paid, 'note': note, 'title': 'Refund' if back or totals['processing'] else 'Payment', **totals}
