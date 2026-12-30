"""Access-controlled PDF endpoints for existing payment documents."""

from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .models import Invoice, Payment, Quotation, QuotationLine, Receipt
from .pdf_documents import payment_document_pdf
from .payouts import HandymanPayout


def _user_lines(user):
    name = user.get_full_name().strip() or user.get_username()
    return [name, user.email] if user.email else [name]


def _allow_admin_or_customer(user, customer):
    if user.role != 'admin' and user.pk != customer.pk:
        raise PermissionDenied


def quotation_pdf(request, pk):
    quotation = get_object_or_404(
        Quotation.objects.select_related('request', 'request__customer', 'service', 'based_on', 'extra_for')
        .prefetch_related('lines'), pk=pk,
    )
    if quotation.status == Quotation.DRAFT:
        raise PermissionDenied
    if request.user.role == 'handyman' and quotation.handyman == request.user:
        pass                                        # the handyman's own quotation (My Materials)
    elif request.user.role != 'admin' and (quotation.status in (Quotation.HELD, Quotation.RETURNED) or quotation.status == Quotation.REPLACED and quotation.sent_at is None
                                             or quotation.is_extra and quotation.on_site and quotation.status == Quotation.CANCELLED and quotation.sent_at is None):
        raise PermissionDenied                      # held, returned, or replaced before the customer saw it
    else:
        _allow_admin_or_customer(request.user, quotation.request.customer)
    label = {Quotation.LABOUR: 'Labour Quotation', Quotation.MATERIAL: 'Material Quotation',
             Quotation.FINAL: 'Final Material Quotation', Quotation.EXTRA: 'Higher Material Cost'} \
        .get(quotation.quotation_type, 'Service Quotation')
    lines = list(quotation.lines.all())
    rows = []
    if lines:
        for line in lines:
            quantity = f'{line.quantity:,.2f}'.rstrip('0').rstrip('.')
            unit_price = f'MUR {line.unit_price:,.2f} each'
            description = line.description or line.get_line_type_display()
            line_label = description if line.line_type == QuotationLine.FEE else f'{line.get_line_type_display()}: {description}'
            rows.append((f'{line_label} ({quantity} x {unit_price})', line.total))
    elif quotation.is_service:
        # Older service quotations may predate QuotationLine records.
        rows.append(('Labour', quotation.labour_amount))
        if quotation.fee_amount:
            fee_label = f'Processing fee ({quotation.fee_percent or 0:.2f}% of labour)'
            rows.append((fee_label, quotation.fee_amount))
        if quotation.materials_amount:
            rows.append(('Materials', quotation.materials_amount))
    else:
        rows.append((label, quotation.total_amount))
    if quotation.is_extra:
        previously_quoted = quotation.extra_for.materials_amount
        rows.extend([
            ('New material total', quotation.materials_amount),
            ('Amount already quoted (deducted)', -previously_quoted),
            ('Additional amount to pay', quotation.total_amount),
        ])
    else:
        rows.append(('Total', quotation.total_amount))

    detail_parts = [f'Request {quotation.request.reference}']
    if quotation.service_id:
        detail_parts.append(f'Service: {quotation.service.name}')
    if quotation.work_description:
        detail_parts.append(quotation.work_description)
    note = (quotation.handyman_note or '').strip()
    if note and note != (quotation.work_description or '').strip():
        detail_parts.append(f'Handyman note: {quotation.handyman_note}')
    if quotation.estimated_hours:
        detail_parts.append(f'Estimated time: {quotation.hours_text}')
    if quotation.valid_until:
        detail_parts.append(f'Valid until: {quotation.valid_until:%d/%m/%Y}')
    supplied = [f'- {item.quantity} x {item.description}' for item in quotation.customer_materials.all()]
    if supplied:
        detail_parts.append('Materials the customer supplies (not in the total):')
        detail_parts.extend(supplied)
    if quotation.based_on_id:
        detail_parts.append(f'Completes quotation {quotation.based_on.number}')
    if quotation.extra_for_id:
        detail_parts.append(f'Additional cost for quotation {quotation.extra_for.number}')
    return payment_document_pdf(
        label, quotation.number, timezone.localtime(quotation.sent_at or quotation.created_at).date(),
        _user_lines(quotation.request.customer),
        rows, '\n'.join(detail_parts), quotation.get_status_display(),
    )


def invoice_pdf(request, pk):
    invoice = get_object_or_404(
        Invoice.objects.select_related(
            'request__customer', 'labour_quotation', 'material_quotation', 'subscription__handyman',
        ), pk=pk,
    )
    customer = invoice.subscription.handyman if invoice.is_subscription else invoice.request.customer
    _allow_admin_or_customer(request.user, customer)
    rows = []
    details = []
    if invoice.request_id and invoice.request.reference:      # subscription invoices have no request
        details.append(f'Service request: {invoice.request.reference}')
    if invoice.is_subscription:
        rows.append(('Handyman subscription', invoice.total_amount))
        details.append(f'{invoice.plan_label} plan')
        if invoice.period_start and invoice.period_end:
            details.append(f'Coverage period: {invoice.period_start:%d/%m/%Y} to {invoice.period_end:%d/%m/%Y}')
    elif invoice.is_inspection:
        rows.append(('Inspection fee', invoice.total_amount))
        if invoice.reason:
            details.append(invoice.reason)
    elif invoice.is_additional:
        rows.append(('Extra materials (higher material cost approved)', invoice.materials_amount))
        if invoice.material_quotation_id:
            details.append(invoice.material_quotation.work_description)
    else:
        labour_description = invoice.labour_quotation.work_description if invoice.labour_quotation_id else ''
        rows.append((f'Labour — {labour_description}' if labour_description else 'Labour', invoice.labour_without_fee))
        if invoice.processing_fee:
            percent = invoice.labour_quotation.fee_percent
            fee_label = f'Processing fee ({percent:.2f}% of labour)' if percent else 'Processing fee'
            rows.append((fee_label, invoice.processing_fee))
        if invoice.materials_amount:
            material_description = invoice.material_quotation.work_description if invoice.material_quotation_id else ''
            rows.append((f'Materials — {material_description}' if material_description else 'Materials', invoice.materials_amount))
        service_request = invoice.request
        if service_request.service_category:
            details.append(f'Service: {service_request.service_category}')
        if service_request.service_address:
            details.append(f'Service address: {service_request.service_address}')
        if service_request.problem_description:
            details.append(f'Requested work: {service_request.problem_description}')
    rows.append(('Total', invoice.total_amount))
    confirmed = invoice.confirmed_total
    if confirmed:
        rows.append(('Payments confirmed', confirmed))
    from .invoice_display import customer_badge, nothing_due_note, takes_payments      # the same as the customer's page
    if invoice.closed_by_refund:
        rows.append(('Refunded or being refunded', invoice.refunded_total))
    asked = takes_payments(invoice)             # otherwise no balance, no deadline and no bank details
    rows.append(('Balance due', invoice.balance if asked else 0))
    if asked:
        details.append(f'Payment due by: {invoice.due_date:%d/%m/%Y}')
        if invoice.payment_instructions:
            details.append(f'Payment instructions: {invoice.payment_instructions}')
    elif nothing_due_note(invoice):
        details.append(nothing_due_note(invoice))
    return payment_document_pdf(
        'Invoice', invoice.number, invoice.issued_at.date(), _user_lines(customer), rows,
        '\n'.join(details), customer_badge(invoice),
    )


def receipt_pdf(request, pk):
    receipt = get_object_or_404(
        Receipt.objects.select_related('invoice__request__customer', 'invoice__subscription__handyman', 'payment'), pk=pk,
    )
    invoice = receipt.invoice
    customer = invoice.subscription.handyman if invoice.is_subscription else invoice.request.customer
    _allow_admin_or_customer(request.user, customer)
    from .invoice_display import nothing_due_note
    note = nothing_due_note(invoice)                    # the figures stay as they were on the day of the receipt
    return payment_document_pdf(
        'Payment Receipt', receipt.number, receipt.issued_at.date(), _user_lines(customer),
        [('Amount received', receipt.amount or receipt.payment.amount),
         ('Balance remaining after this payment', receipt.balance_after),
         ('Total', receipt.amount or receipt.payment.amount)],
        (f'Service request {invoice.request.reference}; ' if invoice.request_id else '')
        + f'Invoice {invoice.number} (total MUR {invoice.total_amount:,.2f}); {receipt.payment.get_method_display()} payment'
        + (f'; reference {receipt.payment.reference}' if receipt.payment.reference else '')
        + (f'\nThis receipt shows the position on the day it was issued. {note}' if note else ''),
        'Cleared',
    )


def payment_pdf(request, pk):
    payment = get_object_or_404(
        Payment.objects.select_related('quotation__request__customer'), pk=pk,
    )
    customer = payment.quotation.request.customer
    _allow_admin_or_customer(request.user, customer)
    return payment_document_pdf(
        'Payment Record', f'PMT-{payment.pk}', payment.date_received, _user_lines(customer),    # PAY- is for payouts
        [('Payment received', payment.amount), ('Total', payment.amount)],
        f'Service request {payment.quotation.request.reference}; Quotation {payment.quotation.number}; '
        f'{payment.get_method_display()} payment'
        + (f'; reference {payment.reference}' if payment.reference else ''),
        'Recorded',
    )


def payout_pdf(request, pk):
    payout = get_object_or_404(HandymanPayout.objects.select_related('job__service_request', 'handyman'), pk=pk)
    if request.user.role != 'admin' and request.user.pk != payout.handyman_id:
        raise PermissionDenied
    return payment_document_pdf(
        'Handyman Payout Statement', payout.number, payout.date_paid, _user_lines(payout.handyman),
        [('Labour', payout.labour_amount), ('Materials', payout.materials_amount), ('Total', payout.amount)],
        f'Service request {payout.job.service_request.reference}; '
        f'Job {payout.job.reference} - {payout.job.service_name}; {payout.get_method_display()} payment'
        + (f'; statement {payout.batch.number}' if payout.batch_id else '')
        + (f'; reference {payout.reference}' if payout.reference else ''),
        payout.get_status_display(),
    )
