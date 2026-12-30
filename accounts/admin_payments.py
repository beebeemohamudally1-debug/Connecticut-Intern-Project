"""Admin portal - Payment Status: one service request's quotations and material receipts, checked
and the job invoice. The invoice is issued automatically when the customer approves the Service Quotation
(spec 3.1) with the materials as quoted, so the receipts are checked after payment. A higher material cost
has its own invoice for the difference (spec 5.5a). Then it hands over to the payments team's invoice pages.

This view only READS the database (admin only).
  - Receipts: Approve / Reject post to the existing payments:receipt_action view and come back here.
  - Invoice: Issue Invoice opens payments:invoice_issue (only once the checklist is complete), then
    Record payment opens payments:invoice_record_payment, and the receipt number shows once cleared.
BACKEND (payments):
  - No materials: a material request with estimated cost 0 means "no materials needed" (team rule,
    see materials_state). No request yet means the page waits for one.
  - Service Quotation: the final material quotation is sent by the system (payments/quotations.py,
    send_final_if_ready) once the handyman has uploaded every receipt and each one is reviewed. This page
    shows it. The customer already paid the quoted materials; the unused amount becomes a refund.
  - Older material quotations (made before Service Quotations) are still only held back on this page.
"""
from decimal import Decimal
from urllib.parse import urlencode

from django.shortcuts import get_object_or_404, render
from django.urls import reverse

from bookings.models import ServiceRequest
from dashboard.permissions import role_required
from payments.invoice_display import customer_badge, nothing_due_note
from payments.models import Invoice, MaterialPurchaseRequest, MaterialReceipt, Quotation
from payments.quotations import approved_materials, final_waiting_for, latest_higher_cost

from .admin_views import _person_name
from .paging import paginate

QUOTE_LABEL = {
    Quotation.DRAFT: 'Draft', Quotation.SENT: 'Awaiting customer', Quotation.REVISION_REQUESTED: 'Changes requested',
    Quotation.REVISED: 'Revised, not sent', Quotation.ACCEPTED: 'Accepted', Quotation.DECLINED: 'Declined',
    Quotation.CANCELLED: 'Cancelled', Quotation.REPLACED: 'Replaced',
}


def _refunded(invoice):
    """Refunds and credits recorded on the invoice and not cancelled (being processed or completed)."""
    from payments.models import Refund
    return sum((r.amount for r in invoice.refunds.all() if r.status != Refund.CANCELLED), Decimal('0'))


def _latest(quotes, kind):
    """The newest quotation of this kind that still counts (not cancelled or replaced), or None."""
    return next((q for q in quotes if q.quotation_type == kind
                 and q.status not in (Quotation.CANCELLED, Quotation.REPLACED)), None)


def _service_quotation(sr):
    """The request's live Service Quotation (the handyman's single quotation), or None."""
    return (sr.quotations.filter(quotation_type=Quotation.SERVICE)
            .exclude(status__in=[Quotation.CANCELLED, Quotation.REPLACED]).order_by('-created_at').first())


def _money(value):
    return f'MUR {value:,.2f}'


def materials_state(sr):
    """Does this job need materials? Used by Payment Status, Service Quotation Details, Schedule Service
    (through accounts/templatetags/admin_materials.py for the templates).

    Team rule (no backend change): the handyman sends a material request for every job, using the
    existing form. Estimated cost 0 means "no materials needed".
    Returns {'state', 'label', 'note', 'purchase_id'} (note: one sentence for the customer response
    pop-up; purchase_id: the material request to open on Material Quotations, when there is one):
      requested -> a real material request is in progress (submitted or forwarded)
      none      -> the latest request has estimated cost 0: the job is labour only
      waiting   -> no request yet, or the last one was rejected
    """
    service = _service_quotation(sr)
    if service is not None:
        # Service Quotation: the materials are lines on the same quotation (no separate request)
        if service.materials_amount > 0:
            purchase = sr.material_requests.order_by('-created_at').first()
            return {'state': 'requested', 'label': 'Materials on the quotation',
                    'purchase_id': purchase.pk if purchase else None, 'note': ''}
        return {'state': 'none', 'label': 'No materials on the quotation', 'purchase_id': None,
                'note': 'The quotation has no materials, so the job is labour only.'}
    purchase = (sr.material_requests.order_by('-created_at').first()
                if hasattr(sr, 'material_requests') else None)
    if purchase and purchase.estimated_cost == 0 and purchase.status != MaterialPurchaseRequest.FORWARDED:
        return {'state': 'none', 'label': 'No materials needed', 'purchase_id': purchase.pk,
                'note': 'The handyman says no materials are needed, so the job is labour only.'}
    if purchase and purchase.status != MaterialPurchaseRequest.REJECTED:
        return {'state': 'requested', 'label': 'Material request sent', 'purchase_id': purchase.pk, 'note': ''}
    if purchase:
        return {'state': 'waiting', 'label': 'Material request rejected: waiting for a new one',
                'note': 'The material request was rejected. Payment waits for the handyman\'s new request.'}
    return {'state': 'waiting', 'label': 'Waiting for the handyman\'s material request',
            'note': 'Payment comes after the handyman says which materials are needed (or none).'}


@role_required('admin')
def payment_status(request, request_id):
    sr = get_object_or_404(ServiceRequest.objects.select_related('customer'), pk=request_id)
    quotes = list(sr.quotations.select_related('payment').order_by('-created_at'))
    labour, material = _latest(quotes, Quotation.LABOUR), _latest(quotes, Quotation.MATERIAL)
    service = _latest(quotes, Quotation.SERVICE)
    if service:
        # One Service Quotation: labour, fee and materials together. Its materials part is checked
        # against the receipts in place of a separate material quotation.
        labour, material = service, None
    purchase = (MaterialPurchaseRequest.objects.filter(request=sr).prefetch_related('receipts')
                .order_by('-created_at').first())
    receipts = list(purchase.receipts.order_by('created_at')) if purchase else []
    approved_total = sum((r.amount_spent for r in receipts if r.status == MaterialReceipt.APPROVED), Decimal('0'))
    has_approved_receipt = any(r.status == MaterialReceipt.APPROVED for r in receipts)
    unreplaced = purchase.unreplaced_receipt_ids if purchase and has_approved_receipt else set()
    waiting = sum(1 for r in receipts if r.status == MaterialReceipt.SUBMITTED)
    mats = materials_state(sr)          # requested / none / waiting (see materials_state)
    materials_used = mats['state'] == 'requested'
    # The quotation the receipts are checked against, and its materials amount
    mat_quote = service if service else material
    mat_amount = (approved_materials(service) if service else material.total_amount) if mat_quote else Decimal('0')
    final = getattr(service, 'final_material', None) if service else None
    higher = latest_higher_cost(service) if service else None      # higher material cost, sent before buying
    if higher and higher.status == Quotation.CANCELLED:            # withdrawn by the handyman
        higher = None

    # ---------- Checklist before payment (each: label, detail, ok) ----------
    checks = []
    checks.append(('Service quotation accepted',
                   QUOTE_LABEL.get(labour.status, labour.get_status_display()) if labour else 'Not prepared yet',
                   bool(labour and labour.status == Quotation.ACCEPTED)))
    if mats['state'] != 'requested':
        checks.append(('Materials', mats['label'], mats['state'] == 'none'))
    elif purchase.status == MaterialPurchaseRequest.SUBMITTED:
        checks.append(('Materials', 'Material request waiting for your review', False))
    else:
        if not service:
            material_ok = bool(material and material.status == Quotation.ACCEPTED)
            checks.append(('Material quotation accepted',
                           QUOTE_LABEL.get(material.status, material.get_status_display()) if material else 'Not prepared yet',
                           material_ok))
        if higher and higher.status in (Quotation.SENT, Quotation.REVISION_REQUESTED):
            detail, ok = 'Waiting for the customer to answer the higher material cost', False
        elif not receipts:
            detail, ok = 'Waiting for the handyman to upload them', False
        elif waiting:
            detail, ok = f'{waiting} waiting for your review', False
        elif service and final_waiting_for(purchase) and not final:
            detail, ok = final_waiting_for(purchase), False
        elif not approved_total:
            detail, ok = 'No receipt approved', False
        else:
            detail, ok = f'Approved: {_money(approved_total)}', True
        checks.append(('Receipts approved', detail, ok))
        if service:
            # Sent by the system once every receipt is reviewed (always, even when the cost is the same)
            if final:
                detail = f'Sent {final.sent_at:%d %b %Y}: {_money(final.total_amount)}'
            else:
                detail = 'Sent by the system once every receipt is reviewed'
            checks.append(('Final material quotation sent', detail, bool(final)))
        else:
            same = bool(mat_quote and ok and mat_amount == approved_total)
            if mat_quote and ok and not same:
                detail = f'Quoted {_money(mat_amount)}, receipts {_money(approved_total)}'
            else:
                detail = 'Matches the approved receipts' if same else 'After the receipts are approved'
            checks.append(('Material quotation at the actual cost', detail, same))
    ready = all(ok for _, _, ok in checks)

    # ---------- Quotations and payments ----------
    rows, owed, paid = [], Decimal('0'), Decimal('0')
    for q, title in ((labour, 'Service quotation'), (material if materials_used else None, 'Material quotation'),
                     (higher, 'Higher material cost'), (final, 'Final material quotation')):
        if not q:
            continue
        if q.is_extra:
            # The difference has its own invoice, paid before the extra is bought (older requests: none)
            extra_invoice = (q.material_invoices.filter(invoice_type=Invoice.ADDITIONAL)
                             .exclude(status=Invoice.CANCELLED).first())
            if extra_invoice is not None and q.status == Quotation.ACCEPTED:
                owed += extra_invoice.total_amount
                if extra_invoice.status == Invoice.PAID:
                    paid += extra_invoice.total_amount
            if q.is_paid:
                status, tone = 'Paid', 'paid'
                paid_on = f'Invoice {extra_invoice.number}' if extra_invoice else 'Paid on the job invoice'
            elif extra_invoice is not None and q.status == Quotation.ACCEPTED:
                status, tone = 'Invoice unpaid', 'wait'
                paid_on = f'Invoice {extra_invoice.number}: confirm the transfer on Invoices'
            else:
                status, tone = QUOTE_LABEL.get(q.status, q.get_status_display()), ('ok' if q.status == Quotation.ACCEPTED else 'wait')
                paid_on = 'Answered by the customer before buying'
            rows.append({
                'title': title, 'ref': q.number, 'amount': _money(q.total_amount) + ' more',
                'status': status, 'tone': tone, 'paid_on': paid_on,
                # A higher cost the customer declined (or that was withdrawn) leaves nothing to pay
                'closed': q.status in (Quotation.DECLINED, Quotation.CANCELLED, Quotation.REPLACED),
                'url': reverse('payments:quotation_detail_admin', args=[q.extra_for_id]) + '#higher-cost',
            })
            continue
        accepted = q.status == Quotation.ACCEPTED
        if accepted:
            owed += q.amount_due          # Service Quotation: the invoice total once issued (locked)
            if q.is_paid:
                paid += q.payment.amount
        if q.is_final:
            rows.append({
                'title': title, 'ref': q.number, 'amount': _money(q.total_amount),
                'status': 'Paid' if q.is_paid else 'Sent to customer', 'tone': 'paid' if q.is_paid else 'ok',
                'paid_on': ('Materials were paid on the job invoice' if q.is_paid
                            else 'Actual material cost, nothing to accept'),
                'url': reverse('payments:quotation_detail_admin', args=[q.based_on_id]),
            })
            continue
        rows.append({
            'title': title, 'ref': q.number, 'amount': _money(q.total_amount),
            'status': 'Paid' if q.is_paid else QUOTE_LABEL.get(q.status, q.get_status_display()),
            'tone': 'paid' if q.is_paid else ('ok' if accepted else 'wait'),
            'paid_on': (f'{q.payment.date_received:%d %b %Y} · {q.payment.get_method_display()}' if q.is_paid else ''),
            'url': reverse('payments:quotation_detail_admin', args=[q.pk]),
        })
    # Rows with nothing left to pay (a declined higher cost) do not stop the request counting as fully paid
    open_rows = [r for r in rows if not r.get('closed')]
    all_paid = bool(open_rows) and all(r['status'] == 'Paid' for r in open_rows)

    # ---------- Job invoice (payments team's pages) ----------
    invoice = (Invoice.objects.filter(request=sr, invoice_type=Invoice.JOB)
               .exclude(status=Invoice.CANCELLED).prefetch_related('payments', 'receipts').first())
    # The invoice pages come back here after issuing or recording (?next=, payments.views._back)
    back = '?' + urlencode({'next': request.path})
    inv = None
    if invoice:
        saved = invoice.pending_payments.first()
        receipt = invoice.receipts.order_by('-issued_at', '-pk').first()      # the latest receipt
        inv = {
            'number': invoice.number, 'total': _money(invoice.total_amount),
            # Nothing is due (a refund, a cancelled job, a new handyman): say that, not "Awaiting payment"
            'status': customer_badge(invoice) if invoice.nothing_due else invoice.get_status_display(),
            'tone': ('closed' if invoice.nothing_due else 'paid' if invoice.status == Invoice.PAID
                     else 'late' if invoice.is_overdue else 'wait'),
            'closed': invoice.nothing_due,
            'due': f'{invoice.due_date:%d %b %Y}', 'overdue': invoice.is_overdue,
            'saved': (f'{_money(saved.amount)} reported by the customer, awaiting verification' if saved else
                      'A refund was recorded, so no more payments are taken.' if invoice.closed_by_refund else ''),
            'confirmed': _money(invoice.confirmed_total), 'balance': _money(0 if invoice.nothing_due else invoice.balance),
            
            'receipt': receipt.number if receipt else '',
            # View Receipt pop-up (the payments team's receipt page is for customers only)
            'receipt_info': ({
                'number': receipt.number, 'issued': f'{receipt.issued_at:%d %b %Y}',
                'amount': _money(receipt.amount), 'balance_after': _money(receipt.balance_after),
                'method': receipt.payment.get_method_display(), 'reference': receipt.payment.reference or '-',
                'by': receipt.payment.recorded_by.get_full_name() or receipt.payment.recorded_by.username,
            } if receipt else None),
            'pay_url': (reverse('payments:invoice_record_payment', args=[invoice.pk]) + back
                        if invoice.status == Invoice.ISSUED and not invoice.refuses_payments else ''),
        }

    if invoice and invoice.status == Invoice.ISSUED:
        paid += invoice.confirmed_total     # part payments confirmed on the job invoice (the quotations count once paid in full)
    closed, cancelled = bool(invoice and invoice.nothing_due), sr.status == ServiceRequest.STATUS_CANCELLED
    if cancelled:
        closed_label, closed_note = 'Job cancelled', 'This job was cancelled, so nothing is owed. ' + (
            'Check the transfer the customer reported: confirm it if it arrived, then refund it.'
            if inv and inv['pay_url'] else 'No more payments are taken.')
    elif closed and not invoice.closed_by_refund:
        closed_label, closed_note = invoice.status_label, nothing_due_note(invoice)
    else:
        closed_label, closed_note = 'Refund recorded', ('A refund was recorded on the job invoice, so no more payments '
                                                        'are taken. Decide what happens to the request.')
    page = {
        'closed': closed or cancelled, 'closed_label': closed_label, 'closed_note': closed_note,
        'request_id': sr.pk, 'reference': sr.reference, 'customer': _person_name(sr.customer),
        'service': sr.service_category or 'Service request',
        'checks': [{'label': l, 'detail': d, 'ok': ok} for l, d, ok in checks],
        'ready': ready, 'rows': rows, 'all_paid': all_paid,
        'owed': _money(owed), 'paid': _money(paid), 'left': _money(0 if closed or cancelled else owed - paid),
        'refunded': _money(_refunded(invoice)) if invoice and invoice.closed_by_refund else '',
        'purchase': purchase,
        'receipts': [{
            'id': r.pk, 'number': n, 'amount': _money(r.amount_spent), 'status': r.status, 'label': r.get_status_display(),
            'date': f'{r.created_at:%d %b %Y}', 'note': r.admin_note,
            'image': reverse('payments:material_receipt_image', args=[r.pk]) if r.image else '',
            'can_close': bool(service and not final and r.pk in unreplaced),
            'replacement_required': r.replacement_required,
        } for n, r in enumerate(receipts, 1)],
        'approved_total': _money(approved_total),
        'material_total': _money(mat_amount) if mat_quote and materials_used else '',
        'difference': (_money(mat_amount - approved_total)
                       if mat_quote and materials_used and receipts and not waiting else ''),
        # Service Quotation: where the automatic final material quotation stands (one sentence)
        'final_note': ((f'Final material quotation sent to the customer on {final.sent_at:%d %b %Y}.' if final
                        else 'Final material quotation not sent yet: '
                        + (final_waiting_for(purchase) or 'it is on its way.').lower())
                       if service and purchase and materials_used else ''),
        'schedule_url': (reverse('accounts_admin:appointment_schedule', args=['service']) + f'?request={sr.pk}'
                         if all_paid and not cancelled else ''),
        'invoice': inv,
        # Issue Invoice only once everything is checked and nothing is paid yet
        'issue_url': (reverse('payments:invoice_issue', args=[sr.pk]) + back
                      if not cancelled and (ready or (service and service.status == Quotation.ACCEPTED)) and not inv and rows
                      and not any(r['status'] == 'Paid' for r in rows) else ''),
        'invoices_url': reverse('payments:invoice_list'),
    }
    # The quotations and the receipts, 5 per page each (?quotes_page=, ?receipts_page=)
    pagers = {'quotes_pager': paginate(request, page['rows'], noun='quotation', param='quotes_page',
                                       anchor='quotations'),
              'receipts_pager': paginate(request, page['receipts'], noun='receipt', param='receipts_page',
                                         anchor='receipts')}
    page['rows'], page['receipts'] = pagers['quotes_pager'].rows, pagers['receipts_pager'].rows
    return render(request, 'payments/admin_payment_status.html', {'page': page, **pagers})
