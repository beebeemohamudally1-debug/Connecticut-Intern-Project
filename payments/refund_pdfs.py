"""The refund / credit notice as a PDF. Kept in its own module so it does not touch pdf_views.py."""

from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .models import Refund
from .pdf_documents import payment_document_pdf


def _user_lines(user):
    name = user.get_full_name().strip() or user.get_username()
    return [name, user.email] if user.email else [name]


def refund_pdf(request, pk):
    """Customers get their own notice (not a cancelled one); administrators any."""
    refund = get_object_or_404(Refund.objects.select_related('invoice__request__customer', 'payment'), pk=pk)
    invoice = refund.invoice
    if invoice.request_id is None:
        raise PermissionDenied
    customer = invoice.request.customer
    is_admin = request.user.role == 'admin'
    if not is_admin and (request.user.pk != customer.pk or refund.status == Refund.CANCELLED):
        raise PermissionDenied
    done = refund.status == Refund.COMPLETED
    when = timezone.localtime(refund.completed_at if done else refund.created_at).date()
    details = f'Invoice {invoice.number}; job {invoice.request.reference}; {refund.get_reason_display().lower()}'
    if refund.payment:
        details += f'; from transfer {refund.payment.reference}'
    if refund.reference:
        details += f'; refund bank reference {refund.reference}'
    kind = refund.get_kind_display()
    return payment_document_pdf(
        f'{kind} Notice', f'REF-{refund.pk}', when, _user_lines(customer),
        [(f'{kind} amount', refund.amount), ('Total', refund.amount)], details,
        refund.get_status_display() if is_admin else refund.customer_status,
    )
