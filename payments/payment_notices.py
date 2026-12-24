"""Notifications when the administrator confirms a bank transfer (spec 3.6)."""
from django.urls import NoReverseMatch, reverse

from bookings.models import ServiceRequest
from notifications.services import notify_user

from .material_navigation import material_request_url
from .models import Invoice, MaterialPurchaseRequest, Quotation


def payment_confirmed(payment):
    """Tell the customer that a transfer was confirmed (with the balance left and a link to the receipt). When an
    invoice for the job or for extra materials is now paid in full, tell the handyman what comes next: buy the
    materials (only when he has some to buy) or schedule the job. Call it once, right after a payment was newly confirmed."""
    invoice = payment.invoice
    if invoice.request_id is None:            # subscriptions have no customer here
        return
    service_request = invoice.request
    receipt = payment.receipt
    if service_request.status == ServiceRequest.STATUS_CANCELLED:
        text = (f'MUR {payment.amount:,.2f} received for {invoice.number}. The job was cancelled, so you owe nothing more. '
                'We contact you about the refund.')
    elif receipt.balance_after > 0:
        text = (f'MUR {payment.amount:,.2f} received for {invoice.number}. '
                f'MUR {receipt.balance_after:,.2f} is still to pay. Your receipt is ready.')
    else:
        text = f'MUR {payment.amount:,.2f} received for {invoice.number}. It is paid in full. Your receipt is ready.'
    notify_user(service_request.customer, 'other', 'Payment confirmed', f'{service_request.reference} · {text}',
                url=reverse('payments:receipt_detail', args=[receipt.pk]))
    if receipt.balance_after == 0 and invoice.invoice_type in (Invoice.JOB, Invoice.ADDITIONAL):
        _tell_handyman(invoice, service_request)


def _materials_to_buy(invoice, service_request):
    """True only when the handyman really has materials to buy now: this invoice bills materials, the handyman
    (not the customer) provides them, and the final material quotation does not exist yet (on older jobs the
    invoice was issued after the materials were bought)."""
    if not invoice.materials_amount or invoice.materials_amount <= 0:
        return False
    if service_request.materials_provider != ServiceRequest.MATERIALS_HANDYMAN:
        return False
    service = invoice.labour_quotation          # the Service Quotation (for extra materials: the one it raises)
    if service is None or not service.is_service:
        return False                            # the older labour and material quotations: bought before the invoice
    return not Quotation.objects.filter(based_on=service).exists()


def _tell_handyman(invoice, service_request):
    handyman = invoice.handyman

    if handyman is None or service_request.status == ServiceRequest.STATUS_CANCELLED:
        return

    ref = f'{service_request.reference} · {invoice.number}'

    extra = invoice.material_quotation

    if (
        invoice.invoice_type == Invoice.ADDITIONAL
        and extra is not None
        and extra.is_extra
        and extra.on_site
        and extra.supply_decision == 'pay'
        and extra.status == Quotation.ACCEPTED
    ):
        purchase = getattr(
            extra.extra_for, 'purchase_request', None
        )

        notify_user(
            handyman,
            'other',
            'Additional material payment confirmed',
            f'{ref}. The additional materials are paid for. '
            'You can now purchase them and upload the receipts. '
            'Check your job status before resuming work.',
            url=material_request_url(purchase),
        )
        return

    if _materials_to_buy(invoice, service_request):
        purchase = (
            MaterialPurchaseRequest.objects.filter(
                request=service_request,
                handyman=handyman,
            ).order_by('-pk').first()
        )

        what = (
            'The extra materials are paid for. '
            'You can now buy them and upload the receipts.'
            if invoice.invoice_type == Invoice.ADDITIONAL
            else
            'The invoice is paid in full. '
            'You can now buy the materials and upload the receipts.'
        )

        notify_user(
            handyman,
            'other',
            'Invoice paid: you can buy the materials',
            f'{ref}. {what}',
            url=material_request_url(purchase),
        )
        return

    from bookings.services import service_payment_readiness

    if (
        invoice.invoice_type == Invoice.JOB
        and service_payment_readiness(service_request)['ready']
    ):
        try:
            url = reverse('bookings:handyman_requests')
        except NoReverseMatch:
            url = ''

        notify_user(
            handyman,
            'other',
            'Invoice paid: the job can now be scheduled',
            f'{ref}. The invoice is paid in full. '
            'You can now propose a date for the job.',
            url=url,
        )
