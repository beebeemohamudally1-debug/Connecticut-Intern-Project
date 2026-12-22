"""Disputes: only the disputed amount is held, and the outcome says what happens to it (spec 6.4, 6.5).

    open complaint on a job  -> its disputed amount is held; the rest of the payout is not touched
    outcome 'rework'         -> the case stays open, the amount stays held
    outcome 'refund'         -> part or all of the disputed amount is refunded to the customer (a Refund with the
                                reason "Dispute outcome"); the rest is released to the handyman
    outcome 'rejected'       -> nothing is refunded, the whole disputed amount is released
The time limit for raising a dispute is still an open decision in the spec, so it is not enforced here."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.urls import reverse

CENT = Decimal('0.01')


def _open(job):
    from complaints.models import Complaint
    return Complaint.objects.filter(job=job).exclude(status=Complaint.RESOLVED)


def held_amount(job):
    """The disputed money held back while complaints on the job are open."""
    total = _open(job).aggregate(total=Sum('disputed_amount'))['total']
    return Decimal(total or 0).quantize(CENT)


def unpriced_complaints(job):
    """Open complaints whose disputed amount nobody has entered yet (0 is a valid answer)."""
    return _open(job).filter(disputed_amount__isnull=True)


def dispute_refunds(job):
    """Money already refunded to the customer because of a dispute outcome on this job."""
    from .models import Invoice, Refund
    if job.service_request_id is None:
        return Decimal('0.00')
    total = (Refund.objects.filter(
        invoice__request_id=job.service_request_id,
        invoice__invoice_type__in=[Invoice.JOB, Invoice.ADDITIONAL],
        invoice__status=Invoice.PAID,
        reason=Refund.DISPUTE,
    ).exclude(status=Refund.CANCELLED).aggregate(total=Sum('amount'))['total'])
    return Decimal(total or 0).quantize(CENT)


def hold_blocker(job):
    """A payout cannot be worked out while an open complaint has no disputed amount."""
    complaint = unpriced_complaints(job).first()
    if complaint is None:
        return ""
    return (f"Complaint {complaint.reference} is open and has no disputed amount yet. Enter the amount "
            "(0 if no money is disputed) on the complaint first.")


def apply_outcome(complaint, admin, data):
    """Save the money side of a complaint decision. Call it inside the transaction that saves the complaint.
    data: outcome_type, disputed_amount, refunded_amount (all optional)."""
    from complaints.models import Complaint
    from .models import Invoice, Refund

    outcome_type = data.get('outcome_type') or complaint.outcome_type
    amount = data.get('disputed_amount')
    refunded = data.get('refunded_amount') or Decimal('0')
    resolving = complaint.status == Complaint.RESOLVED

    if amount is not None:
        complaint.disputed_amount = amount
    if outcome_type:
        complaint.outcome_type = outcome_type
    if outcome_type in (Complaint.REFUND, Complaint.REJECTED) and not resolving:
        raise ValidationError("A refund or a rejection ends the case. Resolve it, or choose rework to keep it open.")
    if resolving and complaint.disputed_amount is None:
        complaint.disputed_amount = Decimal('0')
    disputed = complaint.disputed_amount or Decimal('0')
    if disputed > 0 and resolving and not outcome_type:
        raise ValidationError("Choose the outcome: rework, refund or rejected.")

    if resolving and outcome_type == Complaint.REFUND:
        if refunded <= 0:
            raise ValidationError("Enter the amount to refund to the customer.")
        if refunded > disputed:
            raise ValidationError(f"The refund cannot be more than the disputed amount (MUR {disputed:,.2f}).")
        invoice = Invoice.objects.filter(request_id=complaint.job.service_request_id, invoice_type=Invoice.JOB,
                                         status=Invoice.PAID).first()
        if invoice is None:
            raise ValidationError("There is no paid job invoice to refund from.")
        invoice.record_refund(admin, amount=refunded, kind=Refund.REFUND, reason=Refund.DISPUTE,
                              note=f'Dispute outcome of complaint {complaint.reference}')
        complaint.refunded_amount = refunded
        try:
            from notifications.services import notify_user
            notify_user(complaint.job.customer, 'other', 'Refund recorded for your complaint',
                        f'MUR {refunded:,.2f} will be refunded to you after complaint {complaint.reference}.',
                        url=reverse('payments:payment_history'))
        except Exception:
            pass
    elif resolving:
        complaint.refunded_amount = Decimal('0')

    if resolving:
        # The problem is settled: the job goes on to review and payout
        completion = getattr(complaint.job, 'completion', None)
        if completion is not None:
            completion.settle_problem()
