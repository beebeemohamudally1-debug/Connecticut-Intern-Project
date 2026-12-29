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
    """Still waiting for money: the balance, the deadline and how to pay are shown only then. An inspection fee is
    asked for only while its visit is planned."""
    if invoice.status != Invoice.ISSUED or invoice.nothing_due:
        return False
    if invoice.is_inspection:
        from .inspection_fee import has_open_visit
        return has_open_visit(invoice.request)
    return True


def nothing_due_note(invoice):
    """Why nothing has to be paid on an invoice that is not paid in full ('' = there is no such reason)."""
    if invoice.replaced_by_id:
        return f'Nothing to pay: the handyman changed. What was paid counts towards invoice {invoice.replaced_by.number}.'
    if invoice.request_cancelled:
        return 'Nothing to pay: this job was cancelled, so nothing is owed.'
    if invoice.on_pause:
        return 'Nothing to pay now: the handyman changed, and the new one still has to send a price.'
    if invoice.closed_by_refund:
        return 'A refund was recorded on this invoice, so nothing more is due.'
    return ''


def customer_money(invoice):
    """The job invoice's Payment / Refund box, or None when it was not paid in full and no refund was recorded."""
    if invoice.status == Invoice.ISSUED and not invoice.closed_by_refund:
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
