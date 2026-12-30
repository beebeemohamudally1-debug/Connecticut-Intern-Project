"""Cancelling a request, and changing the handyman of a request that was already accepted. Every rule is here.

    cancel_plan(request)       what cancelling would do (nothing is changed). The confirmation page shows it and
                               cancel_request() follows it, so the customer sees exactly what will happen.
    cancel_request(...)        the customer or an administrator cancels the request
    settle_receipts(request)   the refund that waited for the receipts, once every receipt is reviewed
    keep_rest(...)             an administrator decides that the money still open is not refunded
    withdraw(...)              the handyman leaves a job he accepted
    reassign(...)              an administrator gives the job to another handyman
    take_over(...)             the new handyman accepted a job that is already paid: he sends his own price, and what
                               the customer paid counts towards it (payments/new_price.py)
    earlier_price(request)     what the first handyman charged, for the next one to see, or None when nothing is paid

The money rules (agreed by the team on 28 Dec 2026):
  * nothing paid                          unpaid invoices are cancelled, nothing to refund
  * a transfer was reported, not checked  the invoice is kept and an administrator checks the bank
  * paid, no date booked yet              a pending refund of everything left on each job invoice
  * paid, the date is booked              the same, less the processing fee when the customer asked to cancel. When
                                          HandyConnect cancels, or the handyman never came, the fee is not kept
  * paid, materials already bought        less the approved receipts, never more than the materials the customer
                                          accepted. The materials stay with the customer
  * receipts not reviewed yet             the refund is worked out by itself after the last review (settle_receipts)
  * inspection fee                        kept once the visit is marked done (Visit Done); refunded when nobody
                                          came; an administrator decides when its time passed but nobody marked it
  * work started                          nobody can cancel with a button; the Help Centre takes over
"""
from dataclasses import dataclass, field
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job
from notifications.services import notify_admins, notify_user
from payments.cancellation import cancel_unpaid_invoices
from payments.kept import Bought, KeptAmount, kept_on, open_fee, share
from payments.models import Invoice, MaterialPurchaseRequest, MaterialReceipt, Quotation, Refund

from .handymen import forward_block, is_paused, job_limit, job_limit_reached, other_handymen
from .models import Appointment, AppointmentEvent, ServiceRequest, ServiceRequestAssignment as Offer
from .services import _name, _require_admin, _slot_start, _withdraw_open_offers
from .slots import slot_end

CUSTOMER, HANDYMAN, ADMIN = 'customer', 'handyman', 'admin'
REASON_MAX = 300                 # ServiceRequest.cancel_reason
NOTE_MIN, NOTE_MAX = 10, 500     # what a handyman writes when he leaves a job
JOB_INVOICES = (Invoice.JOB, Invoice.ADDITIONAL)
LIVE_QUOTATIONS = (Quotation.DRAFT, Quotation.SENT, Quotation.REVISION_REQUESTED, Quotation.REVISED,
                   Quotation.ACCEPTED, Quotation.HELD, Quotation.RETURNED)


def mur(amount):
    return f'MUR {amount:,.2f}'


# ------------------------------------------------------------------ where the request stands
def started_job(sr):
    """The job of this request when work has started (someone clocked in), else None."""
    return (Job.objects.filter(service_request=sr).exclude(status=Job.CANCELLED)
            .filter(Q(status__in=[Job.IN_PROGRESS, Job.COMPLETED]) | Q(time_logs__isnull=False))
            .order_by('-created_at', '-pk').first())


def accepted_offer(sr):
    return (sr.handyman_responses.select_related('handyman').filter(status=Offer.STATUS_ACCEPTED)
            .order_by('-responded_at', '-pk').first())


def materials_bought(sr, handyman=None):
    """MUR spent on materials so far, from the receipts (rejected receipts do not count). handyman: only his own."""
    receipts = MaterialReceipt.objects.filter(purchase_request__request=sr).exclude(status=MaterialReceipt.REJECTED)
    if handyman is not None:
        receipts = receipts.filter(uploaded_by=handyman)
    return receipts.aggregate(total=Sum('amount_spent'))['total'] or Decimal('0')


def booked_visit(sr):
    """The service visit with a fixed date (the customer accepted it and it is confirmed), else None."""
    return sr.appointments.filter(appointment_type=Appointment.TYPE_SERVICE,
                                  status=Appointment.STATUS_CONFIRMED).order_by('-pk').first()


def inspection_visit(sr):
    """The inspection that took place: the handyman or an administrator marked it done (Visit Done, #159). A visit
    whose time has passed is not enough: the handyman may never have come. Else None."""
    return (sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION, status=Appointment.STATUS_COMPLETED)
            .order_by('-appointment_date', '-pk').first())


def inspection_unmarked(sr):
    """A confirmed inspection whose time has passed but that nobody marked done: an administrator checks whether
    the handyman came before the fee is kept or refunded. Else None."""
    for visit in sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION, status=Appointment.STATUS_CONFIRMED):
        if _slot_start(visit) <= timezone.now():
            return visit
    return None


def _paid_without_invoice(sr):
    """Older quotations paid before invoices existed."""
    return list(sr.quotations.filter(payment__isnull=False, labour_invoices__isnull=True,
                                     material_invoices__isnull=True))


def already_paid(sr):
    """True when the customer paid, or reported a transfer, for the job. The customer then cannot simply choose
    somebody else: an administrator finds the new handyman, who sets his own price (payments/new_price.py)."""
    for invoice in sr.invoices.filter(invoice_type__in=JOB_INVOICES).exclude(status=Invoice.CANCELLED):
        if invoice.refundable > 0 or invoice.pending_payments.exists():
            return True
    return bool(_paid_without_invoice(sr))


# ------------------------------------------------------------------ what cancelling would do
@dataclass
class CancelPlan:
    blocked: str = ''                                    # why it cannot be cancelled ('' = it can)
    job: Job = None                                      # the job that has started, when that is the reason
    cancelled: list = field(default_factory=list)        # unpaid invoices that are cancelled
    refunds: list = field(default_factory=list)          # (invoice, amount) sent back to the customer
    to_check: list = field(default_factory=list)         # (text for the customer, text for the administrator)
    kept: list = field(default_factory=list)             # texts: money that is not refunded, and why
    keep: list = field(default_factory=list)             # (invoice, KeptAmount kind, amount): the same, to record
    waits: object = None                                 # the job invoice whose refund waits for the receipts' review

    @property
    def allowed(self):
        return not self.blocked

    @property
    def refund_total(self):
        return sum((amount for _, amount in self.refunds), Decimal('0'))

    @property
    def nothing_paid(self):
        return not (self.refunds or self.to_check or self.kept)

    @property
    def kept_for_admin(self):
        """The same reasons, worded for the administrator."""
        return [text.replace('left with you,', 'left with the customer,') for text in self.kept]

    detail: list = field(default_factory=list)          # every invoice, payment and refund the plan was built from

    @property
    def key(self):
        """Changes when any invoice, payment, refund or decision changes, so a page left open cannot confirm
        something else (review of 23 Dec: the total and the number of lines were not enough)."""
        import hashlib
        parts = [('refund', i.pk, str(a)) for i, a in self.refunds] + [('cancel', i.pk) for i in self.cancelled]
        parts += [('check', c, a) for c, a in self.to_check] + [('kept', k) for k in self.kept] + self.detail
        parts += [('keep', i.pk, kind, str(a)) for i, kind, a in self.keep] + [('waits', self.waits and self.waits.pk)]
        return hashlib.sha256(repr(parts).encode()).hexdigest()[:20]


def _plan_job_money(plan, sr, invoices, by_customer):
    """The job and extra-materials invoices: what goes back, what is kept, and what has to be checked first."""
    left = {i.pk: i.refundable for i in invoices}
    invoices = [i for i in invoices if left[i.pk] > 0]
    bought, visit = Bought(sr, invoices), booked_visit(sr)
    plan.detail.append(('bought', sorted((r.pk, r.status, str(r.amount_spent)) for r in bought.receipts),
                        visit and (visit.pk, str(visit.appointment_date), visit.time_slot)))
    if not invoices:
        return

    if visit and by_customer:
        missed = slot_end(visit.appointment_date, visit.time_slot) <= timezone.now()       # and nobody clocked in
        for invoice in invoices:
            fee = min(invoice.processing_fee, left[invoice.pk])
            if fee <= 0:
                continue
            left[invoice.pk] -= fee
            if missed:
                plan.keep.append((invoice, KeptAmount.FEE, None))                   # not decided yet
                plan.to_check.append((
                    f'Your visit was booked for {visit.appointment_date:%d %b %Y}, but the work never started. We check '
                    f'why, then tell you whether the {mur(fee)} processing fee is refunded too.',
                    f'{invoice.number}: the visit of {visit.appointment_date:%d %b %Y} has passed and nobody clocked in. If '
                    f'the handyman did not come, refund the {mur(fee)} processing fee too. If not, keep it.'))
            else:
                plan.keep.append((invoice, KeptAmount.FEE, fee))
                plan.kept.append(f'The processing fee of {mur(fee)} is not refunded, because the visit on '
                                 f'{visit.appointment_date:%d %b %Y} was already booked.')

    total = sum(left.values(), Decimal('0'))
    if bought.waiting:
        plan.waits = next((i for i in invoices if i.invoice_type == Invoice.JOB), invoices[0])
        least = max(total - bought.at_most, Decimal('0'))
        plan.to_check.append((
            f'Your handyman uploaded receipts for materials ({mur(bought.spent)}). We check them first, then refund you '
            f'at least {mur(least)}. The materials already bought are left with you.',
            f'Review the material receipts ({mur(bought.spent)}). The refund, at least {mur(least)}, is then worked out '
            'and created by itself.'))
        return
    charged = share(bought.charged, sorted(invoices, key=lambda i: i.invoice_type != Invoice.JOB),
                    {i.pk: min(left[i.pk], i.materials_amount) for i in invoices})
    for invoice in invoices:
        if charged[invoice.pk] > 0:
            plan.keep.append((invoice, KeptAmount.MATERIALS, charged[invoice.pk]))
        if left[invoice.pk] > charged[invoice.pk]:
            plan.refunds.append((invoice, left[invoice.pk] - charged[invoice.pk]))
    kept = sum(charged.values(), Decimal('0'))
    if kept > 0:
        plan.kept.append(f'Materials worth {mur(kept)} were already bought and will be left with you, so this part is '
                         'not refunded.')


def cancel_plan(sr, by_customer=True):
    """by_customer: the customer asked to cancel (himself, or through an administrator). False: HandyConnect cancels, so
    the processing fee goes back too."""
    plan = CancelPlan()
    if sr.status == ServiceRequest.STATUS_CANCELLED:
        plan.blocked = 'This request is already cancelled.'
    elif sr.status == ServiceRequest.STATUS_COMPLETED:
        plan.blocked = 'This job is finished, so it cannot be cancelled.'
    else:
        plan.job = started_job(sr)
        if plan.job:
            plan.blocked = 'Work has already started, so this request cannot be cancelled here.'
    if plan.blocked:
        return plan

    visit, unmarked = inspection_visit(sr), inspection_unmarked(sr)
    plan.detail.append(('inspection', visit and visit.pk, unmarked and unmarked.pk))
    job_invoices = []
    for invoice in sr.invoices.exclude(status=Invoice.CANCELLED).order_by('pk'):
        money = invoice.refundable
        reported = invoice.pending_payments.aggregate(total=Sum('amount'))['total']
        plan.detail.append(('invoice', invoice.pk, invoice.status, str(invoice.total_amount), str(money),
                            sorted((p.pk, p.status, str(p.amount), p.reference) for p in invoice.payments.all()),
                            sorted((r.pk, r.status, str(r.amount)) for r in invoice.refunds.all())))
        if reported:
            plan.to_check.append((
                f'You told us about a transfer of {mur(reported)} for {invoice.number}. We check the bank account '
                'first. If the money arrived, we contact you about the refund.',
                f'{invoice.number}: the customer reported {mur(reported)}. Check the bank, then refund it if it arrived.'))
        if not invoice.is_inspection:
            job_invoices.append(invoice)
        elif money > 0 and visit:
            plan.kept.append(f'The inspection fee of {mur(money)} is not refunded, because the visit took place '
                             f'on {visit.appointment_date:%d %b %Y}.')
        elif money > 0 and unmarked:
            plan.to_check.append((
                f'Your inspection was booked for {unmarked.appointment_date:%d %b %Y}, but it is not marked as done. '
                f'We check with the handyman, then refund the {mur(money)} fee if nobody came.',
                f'{invoice.number}: the inspection of {unmarked.appointment_date:%d %b %Y} is not marked done. Check '
                f'whether the handyman came, then refund the {mur(money)} fee or keep it.'))
        elif money > 0:
            plan.refunds.append((invoice, money))
        if invoice.status == Invoice.ISSUED and not reported and not invoice.confirmed_total:
            plan.cancelled.append(invoice)
    _plan_job_money(plan, sr, job_invoices, by_customer)
    for quotation in _paid_without_invoice(sr):
        plan.to_check.append((f'You paid quotation {quotation.number}. We contact you about the refund.',
                              f'{quotation.number} was paid before invoices existed. Decide what to refund.'))
    return plan


class PlanChanged(ValidationError):
    """The money changed while the confirmation page was open."""


def _text(value, limit):
    return ' '.join((value or '').split())[:limit]


# ------------------------------------------------------------------ shared steps (always inside a transaction)
def _end(offer, *, role, by, reason, note=''):
    offer.status, offer.ended_at = Offer.STATUS_ENDED, timezone.now()
    offer.ended_by, offer.ended_by_role, offer.end_reason, offer.end_note = by, role, reason, note
    offer.save(update_fields=['status', 'ended_at', 'ended_by', 'ended_by_role', 'end_reason', 'end_note'])


def _cancel_visits(sr, *, by, why, missed=False):
    """Cancel the visits still to come and the job that has not started. Nothing is marked done here: only Visit Done
    does that (#159). A confirmed inspection whose time has passed stays as it is, unless the handyman never came
    (missed), so the handyman or an administrator can still mark it done and the fee follows the facts."""
    visits = sr.appointments.select_for_update().filter(
        status__in=[Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED])
    for visit in visits:
        if (not missed and visit.appointment_type == Appointment.TYPE_INSPECTION
                and visit.status == Appointment.STATUS_CONFIRMED and _slot_start(visit) <= timezone.now()):
            continue
        visit.status, visit.cancellation_reason = Appointment.STATUS_CANCELLED, why[:300]
        visit.save(update_fields=['status', 'cancellation_reason', 'updated_at'])
        AppointmentEvent.objects.create(appointment=visit, event_type=AppointmentEvent.CANCELLED, actor=by,
                                        detail=why[:300])
    for job in Job.objects.select_for_update().filter(service_request=sr, status=Job.ASSIGNED):
        job.status = Job.CANCELLED
        job.save(update_fields=['status', 'updated_at'])


def _close_quotations(sr):
    """Cancel every open quotation. One with money behind it stays accepted: the invoice, the receipts and the
    refund belong to it (Quotation.cancel has the same rule)."""
    keep = set()
    for invoice in sr.invoices.exclude(status=Invoice.CANCELLED):
        keep.update((invoice.labour_quotation_id, invoice.material_quotation_id))
    for quotation in sr.quotations.filter(status__in=LIVE_QUOTATIONS).exclude(quotation_type=Quotation.FINAL):
        if quotation.pk in keep and quotation.status == Quotation.ACCEPTED or quotation.is_paid:
            continue
        quotation.status = Quotation.CANCELLED
        quotation.save(update_fields=['status'])


def close_handyman_side(sr, by, why):
    """Another rule already cancelled the request (the customer declined a higher material cost): the handyman's part
    and the visits end too."""
    offer = accepted_offer(sr)
    if offer:
        _end(offer, role=CUSTOMER, by=by, reason=Offer.END_CUSTOMER_CANCELLED, note=why)
    _cancel_visits(sr, by=by, why=why)


def _lock_work_and_money(sr):
    """Lock the request's jobs, invoices, payments and refunds before anything is decided (review of 23 Dec). A
    handyman clocking in (jobs.views.clock_in locks the job), or an administrator recording a payment or a refund
    (Invoice.record_payment / record_refund lock the invoice) then waits, and the plan is worked out again from what
    is true once they are done: no cancellation of a job that started, no refund twice."""
    list(Job.objects.select_for_update().filter(service_request=sr).values_list('pk', flat=True))
    list(Invoice.objects.select_for_update().filter(request=sr).values_list('pk', flat=True))
    from payments.models import InvoicePayment
    list(InvoicePayment.objects.select_for_update().filter(invoice__request=sr).values_list('pk', flat=True))
    list(Refund.objects.select_for_update().filter(invoice__request=sr).values_list('pk', flat=True))
    list(MaterialReceipt.objects.select_for_update().filter(purchase_request__request=sr).values_list('pk', flat=True))


def _admin_url(sr):
    return reverse('bookings:admin_request_detail', args=[sr.pk])


def _customer_url(sr):
    return reverse('customer_portal:request_submitted', args=[sr.pk])


# ------------------------------------------------------------------ cancel
@transaction.atomic
def cancel_request(service_request, by, reason, *, role, seen=None, by_customer=None):
    """Cancel the request and follow cancel_plan(). Returns the plan that was applied.
    seen: the key of the plan shown on the page; PlanChanged is raised when the money moved since.
    by_customer: an administrator cancels because the customer asked (True) or for HandyConnect (False, the default)."""
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=service_request.pk)
    if role == ADMIN:
        _require_admin(by)
    elif role != CUSTOMER or sr.customer_id != by.pk:
        raise ValidationError('Only the customer who made this request can cancel it.')
    _lock_work_and_money(sr)
    plan = cancel_plan(sr, by_customer=role == CUSTOMER or bool(by_customer))
    if not plan.allowed:
        raise ValidationError(plan.blocked)
    if seen is not None and seen != plan.key:
        raise PlanChanged('Something changed while this page was open. Check the details again, then confirm.')
    reason = _text(reason, REASON_MAX)
    if not reason:
        raise ValidationError('Say why the request is cancelled.')

    who = ('the customer' if role == CUSTOMER else
           "the administrator at the customer's request" if by_customer else 'the administrator')
    offer = accepted_offer(sr)
    if offer:
        _end(offer, role=role, by=by, reason=Offer.END_CUSTOMER_CANCELLED, note=reason)
    _withdraw_open_offers(sr, f'{sr.reference} was cancelled by {who}.')
    _cancel_visits(sr, by=by, why=f'The request was cancelled by {who}.')
    cancel_unpaid_invoices(sr, notify=False)
    _close_quotations(sr)
    for invoice, amount in plan.refunds:
        Refund.objects.create(invoice=Invoice.objects.select_for_update().get(pk=invoice.pk), kind=Refund.REFUND,
                              reason=Refund.CANCELLED_JOB, amount=amount, note=f'Cancelled by {who}: {reason}')
    for invoice, kind, amount in plan.keep:
        KeptAmount.objects.create(invoice=invoice, kind=kind, amount=amount)
    if plan.waits:
        KeptAmount.objects.create(invoice=plan.waits, kind=KeptAmount.MATERIALS, amount=None)
    sr.status, sr.cancelled_by, sr.cancel_reason = ServiceRequest.STATUS_CANCELLED, by, reason
    sr.save(update_fields=['status', 'cancelled_by', 'cancel_reason', 'updated_at'])
    service_request.status = sr.status

    _tell_about_cancel(sr, plan, offer, who, reason)
    return plan


def _tell_about_cancel(sr, plan, offer, who, reason):
    money = ''
    if plan.refunds:
        money = f' {mur(plan.refund_total)} is being refunded to you.'
    if plan.waits:
        money += ' We check the receipts for the materials, then refund the rest.'
    elif plan.to_check:
        money += ' We check the payment and contact you.'
    money += ''.join(f' {text}' for text in plan.kept)
    notify_user(sr.customer, 'service_request', f'{sr.reference} cancelled',
                (f'{sr.reference} was cancelled by HandyConnect: {reason}' if who == 'the administrator'
                 else f'You cancelled {sr.reference}.' if who == 'the customer'
                 else f'{sr.reference} was cancelled as you asked.') + money, url=_customer_url(sr))
    text = f'{sr.reference} was cancelled by {who}: {reason}'
    if offer:
        notify_user(offer.handyman, 'service_request', f'{sr.reference} cancelled',
                    text + ' Do not travel to the customer or buy materials. If you already bought some, '
                           'contact the administrator from the Help Centre.', url=reverse('dashboard:job_requests'))
    bought = _materials_note(sr)
    if who == 'the customer' or plan.to_check or bought:
        notify_admins('service_request', f'{sr.reference} cancelled', ' '.join(
            [text] + [check for _, check in plan.to_check]) + bought, url=_admin_url(sr))
    if plan.refunds:
        ask = ' Ask the handyman first if he already bought materials: no receipt was uploaded.' if (
            offer and not bought and any(i.materials_amount for i, _ in plan.refunds)) else ''
        _tell_refund_to_send(sr, plan.refund_total, 'was cancelled before work started', ask)


def _tell_refund_to_send(sr, amount, why, more=''):
    notify_admins('other', f'Refund to send for {sr.reference}',
                  f'{sr.reference} {why}. Send {mur(amount)} back to {_name(sr.customer)}, then complete the refund with '
                  'the bank reference.' + more, url=reverse('payments:refund_list'))


# ------------------------------------------------------------------ after the cancellation: receipts and decisions
@transaction.atomic
def settle_receipts(service_request):
    """Every receipt is reviewed now: keep the approved materials, refund the rest. Called after each review; does
    nothing while a receipt still waits, or when no refund waits for receipts. Returns the MUR refunded, or None."""
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=service_request.pk)
    rows = list(KeptAmount.objects.select_for_update().select_related('invoice').filter(
        invoice__request=sr, kind=KeptAmount.MATERIALS, amount__isnull=True))
    refunded = None
    for row in rows:
        invoices = [i for i in Invoice.objects.select_for_update().filter(
            request=sr, invoice_type__in=JOB_INVOICES, labour_quotation=row.invoice.labour_quotation_id).order_by('pk')
            if i.refundable > 0]
        invoices.sort(key=lambda i: i.invoice_type != Invoice.JOB)
        bought = Bought(sr, invoices or [row.invoice])
        if bought.waiting:
            continue
        left = {i.pk: max(i.refundable - kept_on(i) - open_fee(i), Decimal('0')) for i in invoices}
        charged = share(bought.charged, invoices, {i.pk: min(left[i.pk], i.materials_amount) for i in invoices})
        row.amount = charged.get(row.invoice_id, Decimal('0'))
        row.save(update_fields=['amount'])
        refunded = refunded or Decimal('0')
        for invoice in invoices:
            if charged[invoice.pk] > 0 and invoice.pk != row.invoice_id:
                KeptAmount.objects.create(invoice=invoice, kind=KeptAmount.MATERIALS, amount=charged[invoice.pk])
            back = left[invoice.pk] - charged[invoice.pk]
            if back > 0:
                Refund.objects.create(invoice=invoice, kind=Refund.REFUND, amount=back,
                                      reason=(Refund.CANCELLED_JOB if sr.status == ServiceRequest.STATUS_CANCELLED
                                              else Refund.NEW_PRICE), note='The material receipts are reviewed.')
                refunded += back
        kept = sum(charged.values(), Decimal('0'))
        notify_user(sr.customer, 'other', f'Refund worked out for {sr.reference}' if refunded else f'Receipts checked for {sr.reference}',
                    'We checked the receipts. ' + (f'Materials worth {mur(kept)} were bought and are left with you. ' if kept else '')
                    + (f'{mur(refunded)} is being refunded to you.' if refunded else 'Nothing is left to refund.'),
                    url=_customer_url(sr))
        if refunded:
            _tell_refund_to_send(sr, refunded, 'has every receipt reviewed')
    return refunded


def open_money(sr):
    """[(invoice, MUR)] of a cancelled request: checked money that is not refunded and has no reason to be kept yet.
    An administrator refunds it (Record refund) or keeps it (keep_rest)."""
    if sr.status != ServiceRequest.STATUS_CANCELLED:
        return []
    done = inspection_visit(sr)
    rows = [(i, max(i.refundable - kept_on(i), Decimal('0'))) for i in sr.invoices.order_by('pk')
            if not (i.is_inspection and done)]
    return [(i, amount) for i, amount in rows if amount > 0]


def materials_left_open(sr):
    """Materials bought by handymen who are no longer on the request (they left, or it was cancelled). Payment Status
    shows only the receipts of the handyman on the job, so the request page shows these:
    [{handyman, approved (MUR to repay him), waiting (his receipts to review)}]."""
    offer = None if sr.status == ServiceRequest.STATUS_CANCELLED else accepted_offer(sr)
    rows = {}
    for receipt in (MaterialReceipt.objects.filter(purchase_request__request=sr).exclude(status=MaterialReceipt.REJECTED)
                    .exclude(uploaded_by=offer.handyman_id if offer else None).select_related('uploaded_by').order_by('pk')):
        row = rows.setdefault(receipt.uploaded_by_id, {'handyman': receipt.uploaded_by, 'approved': Decimal('0'), 'waiting': []})
        if receipt.status == MaterialReceipt.SUBMITTED:
            row['waiting'].append(receipt)
        else:
            row['approved'] += receipt.amount_spent
    return list(rows.values())


@transaction.atomic
def keep_rest(service_request, admin, note):
    """The administrator decides that the open money of a cancelled request is not refunded, and says why."""
    _require_admin(admin)
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=service_request.pk)
    _lock_work_and_money(sr)
    note = (note or '').strip()
    if len(note) < NOTE_MIN or len(note) > NOTE_MAX:
        raise ValidationError(f'Explain why the money is kept, in {NOTE_MIN} to {NOTE_MAX} characters. The customer reads it.')
    if KeptAmount.objects.filter(invoice__request=sr, kind=KeptAmount.MATERIALS, amount__isnull=True).exists():
        raise ValidationError('Review the material receipts first. The refund is then worked out by itself.')
    rows = open_money(sr)
    if not rows:
        raise ValidationError('There is no money left to decide on.')
    for invoice, amount in rows:
        KeptAmount.objects.create(invoice=invoice, kind=KeptAmount.DECISION, amount=amount, note=note, created_by=admin)
    total = sum(amount for _, amount in rows)
    notify_user(sr.customer, 'other', f'Decision about your payment for {sr.reference}',
                f'{mur(total)} is not refunded: {note} If you do not agree, open a ticket in the Help Centre.',
                url=_customer_url(sr))
    return total


def cancelled_summary(sr):
    """What happened to the money of a cancelled request, for the customer's and the administrator's pages:
    {kept: [(label, MUR, note)], waits, open: MUR}."""
    kept = [(k.get_kind_display(), k.amount, k.note)
            for k in KeptAmount.objects.filter(invoice__request=sr, amount__gt=0).select_related('invoice')]
    visit = inspection_visit(sr)
    if visit:
        kept += [('Inspection fee', i.refundable, 'The visit took place.')
                 for i in sr.invoices.filter(invoice_type=Invoice.INSPECTION) if i.refundable > 0]
    waits = KeptAmount.objects.filter(invoice__request=sr, kind=KeptAmount.MATERIALS, amount__isnull=True).exists()
    return {'kept': kept, 'waits': waits, 'open': sum((amount for _, amount in open_money(sr)), Decimal('0'))}


# ------------------------------------------------------------------ the handyman leaves
def withdraw_issue(offer):
    """Why this handyman cannot leave the job now. '' means he can."""
    sr = offer.service_request
    if offer.status != Offer.STATUS_ACCEPTED:
        return 'You are not working on this request any more.'
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        return 'This request is closed.'
    if started_job(sr):
        return 'You already clocked in on this job, so you cannot withdraw here. Contact the administrator.'
    return ''


def _release(sr, offer, *, role, by, reason, note, why):
    """The accepted handyman leaves. Returns True when the customer already paid (an administrator finds the next one),
    False when everything starts again and the customer chooses."""
    paid = already_paid(sr)
    _end(offer, role=role, by=by, reason=reason, note=note)
    _cancel_visits(sr, by=by, why=why, missed=reason == Offer.END_NO_SHOW)
    if paid:
        # His unanswered higher cost goes with him: the next handyman sends his own price
        sr.quotations.filter(quotation_type=Quotation.EXTRA).filter(
            status__in=[Quotation.SENT, Quotation.REVISION_REQUESTED]).update(status=Quotation.CANCELLED)
    else:
        cancel_unpaid_invoices(sr, notify=False)
        _close_quotations(sr)
    # His inspection request nobody answered goes with him: only the handyman on the job can ask for a visit
    sr.inspection_requests.filter(handyman=offer.handyman, status='requested').update(status='closed')
    sr.status = ServiceRequest.STATUS_REVIEWING
    sr.save(update_fields=['status', 'updated_at'])
    return paid


def _materials_note(sr):
    """For the administrator: who bought what, and who is repaid for it."""
    bought = materials_bought(sr)
    if not bought:
        return ''
    buyers = (MaterialReceipt.objects.filter(purchase_request__request=sr).exclude(status=MaterialReceipt.REJECTED)
              .values('uploaded_by__first_name', 'uploaded_by__last_name', 'uploaded_by__username')
              .annotate(total=Sum('amount_spent')).order_by())
    who = ', '.join(f"{(' '.join(filter(None, [b['uploaded_by__first_name'], b['uploaded_by__last_name']])) or b['uploaded_by__username'])}"
                    f" {mur(b['total'])}" for b in buyers)
    return (f' Materials for {mur(bought)} were already bought ({who}). Each handyman is repaid his own approved '
            'receipts; the previous one is not on the job payout, so repay him separately. Agree how the materials '
            'reach the customer.')


@transaction.atomic
def withdraw(offer, handyman, note, reason=Offer.END_UNAVAILABLE):
    """The handyman leaves a job he accepted, before the first clock-in. Returns True when the customer
    already paid: an administrator then finds the next one."""
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=offer.service_request_id)
    offer = Offer.objects.select_for_update().select_related('handyman', 'service_request').get(pk=offer.pk)
    _lock_work_and_money(sr)                          # a clock-in at this moment waits, then withdraw_issue sees it
    if offer.handyman_id != handyman.pk:
        raise ValidationError('You can only withdraw from your own jobs.')
    issue = withdraw_issue(offer)
    if issue:
        raise ValidationError(issue)
    note = (note or '').strip()
    if len(note) < NOTE_MIN:
        raise ValidationError(f'Explain why you are withdrawing, in at least {NOTE_MIN} characters.')
    if len(note) > NOTE_MAX:
        raise ValidationError(f'Keep the reason under {NOTE_MAX} characters.')
    if reason not in (Offer.END_UNAVAILABLE, Offer.END_OTHER):
        raise ValidationError('Choose a reason.')
    name = _name(handyman)
    paid = _release(sr, offer, role=HANDYMAN, by=handyman, reason=reason, note=note, why='The handyman withdrew.')
    if paid:
        notify_user(sr.customer, 'service_request', 'We are finding you another handyman',
                    f'{name} can no longer do {sr.reference}. Your payment is safe. We are finding a replacement, who '
                    'sends you his own price: what you paid counts towards it. You can also cancel for a refund.', url=_customer_url(sr))
        title, text = f'{sr.reference} needs a new handyman', ' The customer already paid or reported a transfer. Reassign the job.'
    else:
        notify_user(sr.customer, 'service_request', 'Choose another handyman',
                    f'{name} can no longer do {sr.reference}. You have paid nothing for the job. Choose another '
                    'handyman and we send your request at once.', url=_customer_url(sr) + '#choose')
        title, text = f'Handyman withdrew from {sr.reference}', ' The customer was asked to choose another handyman.'
    notify_admins('service_request', title, f'{name} withdrew from {sr.reference}: {note}{text}{_materials_note(sr)}',
                  url=_admin_url(sr))
    return paid


@transaction.atomic
def leave_after_price(sr, quotation):
    """The customer declined the new handyman's price on a job that is already paid: that handyman is free, and an
    administrator finds the next one. Called by payments.new_price.decline, inside its transaction."""
    offer = accepted_offer(sr)
    _release(sr, offer, role=CUSTOMER, by=sr.customer, reason=Offer.END_PRICE, note='', why='The customer declined the price.')
    name = _name(offer.handyman)
    notify_user(offer.handyman, 'quotation', f'Quotation declined for {sr.reference}',
                f'The customer declined your price of {mur(quotation.total_amount)} for {sr.reference}, so you are no longer on '
                'this job. It does not count against you.', url=reverse('dashboard:job_requests'))
    notify_user(sr.customer, 'service_request', 'We are finding you another handyman',
                f'You declined the price of {name} for {sr.reference}. Your payment is safe. We look for another handyman. '
                'You can also cancel for a refund.', url=_customer_url(sr))
    notify_admins('service_request', f'{sr.reference} needs a new handyman',
                  f'The customer declined the price of {name} ({mur(quotation.total_amount)}) for {sr.reference}. The customer '
                  'already paid: reassign the job, or cancel it and refund.', url=_admin_url(sr))


# ------------------------------------------------------------------ the administrator reassigns
def needs_new_handyman(sr):
    """True when nobody works on this request now, nobody is being asked, and somebody had accepted it before."""
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        return False
    states = set(sr.handyman_responses.values_list('status', flat=True))
    return Offer.STATUS_ENDED in states and not states & {Offer.STATUS_ACCEPTED, Offer.STATUS_SENT}


def reassign_issue(sr):
    """Why an administrator cannot give this request to another handyman now. '' means they can."""
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        return 'This request is closed.'
    if not sr.handyman_responses.filter(status__in=[Offer.STATUS_ACCEPTED, Offer.STATUS_ENDED]).exists():
        return 'No handyman has accepted this request yet. The customer chooses the handyman.'
    if started_job(sr):
        return 'Work has already started, so the handyman cannot be changed here.'
    return ''


def reassign_first(sr):
    """What an administrator has to settle before a paid job goes to another handyman, or None:
    (text, button label, the invoice). The new price is set against the money really received."""
    for invoice in sr.invoices.filter(invoice_type__in=JOB_INVOICES).exclude(status=Invoice.CANCELLED).order_by('pk'):
        if invoice.pending_payments.exists():
            return (f'The customer reported a transfer on {invoice.number} that is not checked yet. Check the bank first: '
                    'confirm it, or say that no money arrived. What the customer paid counts towards the new price.',
                    'Check the transfer', invoice)
    if _paid_without_invoice(sr):
        return ('This job was paid before invoices existed, so the money cannot be moved to a new price. Cancel it and '
                'refund the customer, who can then send a new request.', '', None)
    return None


@transaction.atomic
def reassign(service_request, admin, handyman, *, reason='', note='', over_limit=False):
    """Offer the request to another handyman. The one who had accepted it is released first (reason needed);
    an offer nobody answered is taken back. A handyman at the job limit needs over_limit=True: the administrator saw the
    warning and sends it anyway. Returns the new offer."""
    _require_admin(admin)
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=service_request.pk)
    _lock_work_and_money(sr)
    issue = reassign_issue(sr)
    if issue:
        raise ValidationError(issue)
    first = reassign_first(sr)
    if first:
        raise ValidationError(first[0])
    if forward_block(handyman):
        raise ValidationError('That handyman cannot take new requests now. Choose another one.')
    if is_paused(handyman):
        raise ValidationError('That handyman is not taking new jobs right now. Choose another one.')
    if sr.handyman_responses.filter(handyman=handyman).exists():
        raise ValidationError('That handyman was already asked for this request. Choose another one.')
    if job_limit_reached(handyman) and not over_limit:
        raise ValidationError(f'{_name(handyman)} is at the limit of {job_limit()} open jobs. Tick "Send it even if the '
                              'handyman is at the job limit", or choose another handyman.')
    current, note = accepted_offer(sr), (note or '').strip()[:NOTE_MAX]
    if current:
        if reason not in (Offer.END_NO_SHOW, Offer.END_UNAVAILABLE, Offer.END_OTHER):
            raise ValidationError('Say why the handyman is replaced.')
        if reason == Offer.END_OTHER and len(note) < NOTE_MIN:
            raise ValidationError(f'Explain the reason in at least {NOTE_MIN} characters.')
        paid = _release(sr, current, role=ADMIN, by=admin, reason=reason, note=note,
                        why='The administrator gave the job to another handyman.')
    else:
        paid = already_paid(sr)
    _withdraw_open_offers(sr, f'{sr.reference} was sent to another handyman.')
    offer = Offer(service_request=sr, handyman=handyman, status=Offer.STATUS_SENT, sent_by=admin)
    offer.full_clean()
    offer.save()
    sr.chosen_handyman, sr.status = handyman, ServiceRequest.STATUS_ASSIGNED
    sr.save(update_fields=['chosen_handyman', 'status', 'updated_at'])
    service_request.status = sr.status

    if current:
        notify_user(current.handyman, 'service_request', f'You are no longer on {sr.reference}',
                    f'The administrator gave {sr.reference} to another handyman '
                    f'({current.get_end_reason_display().lower()}). Do not travel to the customer.',
                    url=reverse('dashboard:job_requests'))
    notify_user(handyman, 'service_request', 'New service request',
                f'{sr.reference} is ready for your response.'
                + (' The customer already paid for it. You set your own price.' if paid else ''),
                url=reverse('dashboard:job_requests'))
    notify_user(sr.customer, 'service_request', f'New handyman asked for {sr.reference}',
                f'We asked {_name(handyman)} to take {sr.reference}.'
                + ' A new quotation follows after they accept.'
                + (' What you already paid counts towards it.' if paid else '')
                + ' You will be told when they answer.', url=_customer_url(sr))
    return offer


def replacements(sr):
    """Handymen who can take this request over: approved, subscribed, not paused, right service, not asked before. The
    ones at the job limit ('full') and those who usually work on other days ('off_day') are in the list, marked."""
    return other_handymen(sr, for_admin=True)


# ------------------------------------------------------------------ the next handyman on a paid job
def earlier_price(sr):
    """What the first handyman charged for a job that is already paid, shown to the next one before he accepts:
    {labour, materials, bought, work, items}, or None when nothing is paid. For information only: he sets his own
    price. labour is without the processing fee."""
    invoices = list(sr.invoices.filter(invoice_type__in=JOB_INVOICES).exclude(status=Invoice.CANCELLED)
                    .select_related('labour_quotation').order_by('pk'))
    job = next((i for i in invoices if i.invoice_type == Invoice.JOB and i.labour_quotation_id), None)
    if job is None or not already_paid(sr):
        return None
    return {'labour': job.labour_without_fee, 'materials': sum((i.materials_amount for i in invoices), Decimal('0')),
            'bought': Bought(sr, invoices).spent, 'work': job.labour_quotation.work_description,
            'items': [line for line in job.labour_quotation.lines.all() if line.line_type == line.MATERIAL]}


def take_over(sr, offer):
    """The new handyman accepted a job that is already paid. The first price is closed and he sends his own quotation;
    the invoice stays until the customer approves it (payments/new_price.py). The first handyman keeps his purchase
    request and receipts, so he is repaid what he bought. Returns True when that was the case."""
    if not already_paid(sr):
        return False
    sr.quotations.filter(status__in=LIVE_QUOTATIONS).update(status=Quotation.CANCELLED)
    notify_user(sr.customer, 'service_request', 'Your new handyman accepted',
                f'{_name(offer.handyman)} accepted {sr.reference} and sends you his own price. What you paid counts towards it: '
                'you pay only the difference, or get it back.', url=_customer_url(sr))
    notify_admins('service_request', f'New handyman for {sr.reference}',
                  f'{_name(offer.handyman)} accepted {sr.reference} and sends his own price to the customer.'
                  + _materials_note(sr), url=_admin_url(sr))
    return True


def declined_paid_offer(sr, offer):
    """A handyman declined a job that is already paid. The customer is not asked to choose: an administrator
    reassigns again. Returns True when that was the case."""
    if not already_paid(sr):
        return False
    notify_admins('service_request', f'{sr.reference} still needs a handyman',
                  f'{_name(offer.handyman)} declined {sr.reference}. The customer already paid, so reassign it again.',
                  url=_admin_url(sr))
    notify_user(sr.customer, 'service_request', f'Still finding a handyman for {sr.reference}',
                'The handyman we asked is not available. We are asking another one. Your payment is safe.',
                url=_customer_url(sr))
    return True
