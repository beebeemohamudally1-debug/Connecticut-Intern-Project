"""Request stages (Feature Specification v4, "Request stages"): where a service request has got to, and who it
is waiting on. Admin, customer and handyman pages all use this file, so the three portals always agree.

The stage is worked out from the records the request already has (handyman answers, estimates, quotations,
invoices and payments, refunds, appointments, the job and its On hold status, its completion, complaints and the
payout); it is not saved. So it can never disagree with what really happened, and there is nothing to keep up
to date.

    stage_of(service_request)       -> Stage(key, label, number, waiting_on, note)
    customer_stage(service_request) -> the same, but a held quotation shows as Quoting (customers never see
                                       quotations held by a check) and without the administrator's notes
    timeline_of(service_request)    -> [{when, text}], oldest first, built from the dates saved on each record
    with_records(queryset)          -> the requests with every record the stage needs loaded in one go
                                       (a fixed number of queries for a whole list)
    STAGE_CHOICES, CUSTOMER_STAGE_CHOICES -> [(key, label)] for stage filters

Everything below reads the records through `.all()`, so a request loaded with with_records() needs no more
queries, and a single request loads each kind of record once.
"""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Prefetch
from django.utils import timezone

SUBMITTED = 'submitted'
DECLINED = 'declined'
ASSIGNED = 'assigned'
INSPECTION = 'inspection'
QUOTING = 'quoting'
QUOTATION_HELD = 'quotation_held'
QUOTATION_SENT = 'quotation_sent'
AWAITING_PAYMENT = 'awaiting_payment'
READY_TO_SCHEDULE = 'ready_to_schedule'
BOOKED = 'booked'
IN_PROGRESS = 'in_progress'
ON_HOLD = 'on_hold'
COMPLETED = 'completed'
AWAITING_PAYOUT = 'awaiting_payout'
CLOSED = 'closed'
ARCHIVED = 'archived'
CANCELLED = 'cancelled'

# key: (number, label, waiting on) - the spec's table, in its order. Cancelled can happen at any point.
STAGES = {
    SUBMITTED: (1, 'Submitted', 'Handyman'),
    DECLINED: (2, 'Handyman declined / choosing another', 'Customer'),
    ASSIGNED: (3, 'Assigned', 'Handyman'),
    INSPECTION: (4, 'Inspection', 'Admin'),
    QUOTING: (5, 'Quoting', 'Handyman'),
    QUOTATION_HELD: (6, 'Quotation held', 'Admin'),
    QUOTATION_SENT: (7, 'Quotation sent', 'Customer'),
    AWAITING_PAYMENT: (8, 'Awaiting payment', 'Customer'),
    READY_TO_SCHEDULE: (9, 'Ready to schedule', 'Handyman and customer'),
    BOOKED: (10, 'Booked', 'Work day'),
    IN_PROGRESS: (11, 'In progress', 'Handyman'),
    ON_HOLD: (12, 'On hold', 'Admin'),
    COMPLETED: (13, 'Completed', 'Customer'),
    AWAITING_PAYOUT: (14, 'Awaiting payout', 'Admin'),
    CLOSED: (15, 'Closed', 'Nobody'),
    ARCHIVED: (16, 'Archived', 'Nobody'),
    CANCELLED: (17, 'Cancelled', 'Nobody'),
}
STAGE_CHOICES = [(key, label) for key, (_, label, _) in STAGES.items()]
CUSTOMER_STAGE_CHOICES = [(key, label) for key, label in STAGE_CHOICES
                          if key not in (QUOTATION_HELD, ARCHIVED)]     # archived requests are not in the lists

@dataclass(frozen=True)
class Stage:
    key: str
    label: str
    number: int
    waiting_on: str
    note: str = ''          # a short reason, e.g. "A complaint is open on the job."
    unanswered: bool = False    # the Declined stage, reached because the handyman did not answer in time
    no_other: bool = False      # ...and nobody else can be offered the request, so it stays with that handyman
    left: str = ''          # the handyman who had accepted is gone: 'withdrew' (he left), 'replaced' (an administrator
                            # gave the job to someone else) or 'price' (the customer declined his price on a paid job).
                            # Never 'declined': he had accepted (review of 23 Dec).
    money: str = ''         # a cancelled request: 'refund' (to be refunded), 'decide' (the administrator decides),
                            # 'kept' (kept for a reason, nothing to do) or '' (nothing paid). See _cancelled_stage.

    @property
    def short(self):
        """The label for small badges."""
        if self.key == DECLINED and not self.label.startswith('Quotation '):   # a quotation ending keeps its own
        if self.key == DECLINED and self.left:
            return {'withdrew': 'Handyman withdrew', 'replaced': 'Handyman replaced', 'price': 'New price declined'}[self.left]
        if self.key == CANCELLED and self.money in ('refund', 'decide'):
            return {'refund': 'Cancelled · refund due', 'decide': 'Cancelled · to decide'}[self.money]
        if self.key == DECLINED:
            return 'Handyman not answered' if self.unanswered else 'Handyman declined'
        return self.label

    @property
    def tone(self):
        """A colour group for the badge: ok (done), bad (stopped), wait (someone must act), info (in hand)."""
        if self.key in (CLOSED, ARCHIVED, COMPLETED, AWAITING_PAYOUT):
            return 'ok'
        if self.key in (CANCELLED, ON_HOLD, DECLINED, QUOTATION_HELD):
            return 'bad'
        if self.key in (BOOKED, IN_PROGRESS):
            return 'info'
        return 'wait'


def make(key, note='', waiting_on=None, label=None, unanswered=False, no_other=False, money='', left=''):
    number, default_label, default_waiting = STAGES[key]
    return Stage(key, label or default_label, number, waiting_on or default_waiting, note, unanswered, no_other, left,
                 money)


# ------------------------------------------------------------------ loading
def with_records(queryset):
    """The requests with every record stage_of() and timeline_of() read, loaded in a fixed number of queries."""
    from complaints.models import Complaint
    from helpdesk.models import Ticket
    from jobs.models import Job
    from payments.models import Invoice, Quotation
    return queryset.prefetch_related(
        'handyman_responses__handyman', 'labour_estimates', 'inspection_requests', 'appointments__events',
        Prefetch('quotations', queryset=Quotation.objects.select_related('payment', 'labour_estimate')),
        Prefetch('invoices', queryset=Invoice.objects.prefetch_related('payments', 'refunds')),
        Prefetch('quotations', queryset=Quotation.objects.select_related('payment')),
        Prefetch('invoices', queryset=Invoice.objects.prefetch_related('payments', 'refunds', 'kept_amounts')),
        Prefetch('jobs', queryset=Job.objects.select_related('completion', 'payout').prefetch_related(
            Prefetch('complaints', queryset=Complaint.objects.all()),
            Prefetch('tickets', queryset=Ticket.objects.all()),
            'time_logs')),
    )


class _Records:
    """One request's records, read once (from the prefetch when there is one)."""

    def __init__(self, sr):
        self.sr = sr
        self.answers = sorted(sr.handyman_responses.all(), key=lambda a: (a.sent_at, a.pk))
        self.estimates = sorted(sr.labour_estimates.all(), key=lambda e: (e.created_at, e.pk))
        self.inspection_asks = list(sr.inspection_requests.all())
        self.appointments = list(sr.appointments.all())
        self.quotations = sorted(sr.quotations.all(), key=lambda q: (q.created_at, q.pk))
        self.invoices = list(sr.invoices.all())
        self.jobs = sorted(sr.jobs.all(), key=lambda j: (j.created_at, j.pk))

    # ---- helpers
    def service_appointments(self, *statuses):
        from .models import Appointment
        return [a for a in self.appointments
                if a.appointment_type == Appointment.TYPE_SERVICE and (not statuses or a.status in statuses)]

    def inspections(self):
        from .models import Appointment
        return [a for a in self.appointments if a.appointment_type == Appointment.TYPE_INSPECTION
                and a.status != Appointment.STATUS_CANCELLED]

    def extras_for(self, quote):
        return [q for q in self.quotations if q.extra_for_id == quote.pk]

    def live_invoices(self):
        from payments.models import Invoice
        return [i for i in self.invoices if i.status != Invoice.CANCELLED]

    def payment_state(self):
        """Same answer as payments.models.request_payment_state, from the loaded records."""
        from payments.models import Invoice, InvoicePayment, Quotation
        accepted = [q for q in self.quotations if q.status == Quotation.ACCEPTED and q.quotation_type != Quotation.EXTRA]
        if not accepted:
            return 'none'
        unpaid = any(getattr(q, 'payment', None) is None for q in accepted)
        paid = any(getattr(q, 'payment', None) is not None for q in accepted)
        if unpaid:
            if paid:
                return 'partial'
            started = any(i.invoice_type == Invoice.JOB and i.status == Invoice.ISSUED
                          and any(p.status == InvoicePayment.CLEARED for p in i.payments.all())
                          for i in self.invoices)
            return 'partial' if started else 'unpaid'
        if any(i.invoice_type == Invoice.ADDITIONAL and i.status == Invoice.ISSUED for i in self.invoices):
            return 'partial'
        return 'paid'

    def job_money(self):
        """Checked money on the job that was not refunded: it counts towards the next handyman's price."""
        from payments.models import Invoice, InvoicePayment, Refund
        return any(sum(p.amount for p in i.payments.all() if p.status == InvoicePayment.CLEARED)
                   > sum(r.amount for r in i.refunds.all() if r.status != Refund.CANCELLED)
                   for i in self.live_invoices() if i.invoice_type in (Invoice.JOB, Invoice.ADDITIONAL))

    def refund_closed_invoice(self):
        """A job or extra-materials invoice not paid in full with a refund recorded on it (Invoice.closed_by_refund)."""
        from payments.models import Invoice, Refund
        return any(i.status == Invoice.ISSUED and i.invoice_type in (Invoice.JOB, Invoice.ADDITIONAL)
                   and any(r.status != Refund.CANCELLED for r in i.refunds.all()) for i in self.invoices)

    def payment_to_check(self):
        """A transfer the customer reported that an administrator has not checked yet."""
        from payments.models import InvoicePayment
        return any(p.status == InvoicePayment.PENDING for i in self.live_invoices() for p in i.payments.all())

    def invoice_missing(self):
        """An accepted quotation is not paid and no job invoice asks for the money: the administrator must issue
        one before the customer can pay. (An unpaid extra-materials invoice does not replace the job invoice.)"""
        from payments.models import Invoice, Quotation
        unpaid = any(q.status == Quotation.ACCEPTED and q.quotation_type != Quotation.EXTRA
                     and getattr(q, 'payment', None) is None for q in self.quotations)
        return unpaid and not any(i.invoice_type == Invoice.JOB and i.status == Invoice.ISSUED for i in self.invoices)

    def cancelled_money(self):
        """A cancelled request: (to be refunded, for the administrator to decide, kept for a reason), in MUR.
        To be refunded: refunds recorded and not sent yet. Kept: an inspection fee, once the visit was marked done
        (Visit Done), and what the rules or an administrator keep (payments/kept.py). To decide: any other checked
        money not refunded, and transfers reported but not checked."""
        from payments.kept import kept_on
        from payments.models import Invoice, InvoicePayment, Refund
        from .models import Appointment
        refund = decide = kept = Decimal('0')
        visit_done = any(a.status == Appointment.STATUS_COMPLETED for a in self.inspections())
        for invoice in self.invoices:
            cleared = sum((p.amount for p in invoice.payments.all() if p.status == InvoicePayment.CLEARED), Decimal('0'))
            refunds = [r for r in invoice.refunds.all() if r.status != Refund.CANCELLED]
            refund += sum((r.amount for r in refunds if r.status == Refund.PENDING), Decimal('0'))
            left = max(cleared - sum((r.amount for r in refunds), Decimal('0')), Decimal('0'))
            if invoice.invoice_type == Invoice.INSPECTION and visit_done:
                kept += left
            else:
                known = min(kept_on(invoice), left)
                kept += known
                decide += left - known
            if invoice.status != Invoice.CANCELLED:
                decide += sum((p.amount for p in invoice.payments.all() if p.status == InvoicePayment.PENDING), Decimal('0'))
        return refund, decide, kept

    def kept_for(self):
        """Why money of a cancelled request is kept, in a few words."""
        from payments.models import Invoice
        from .models import Appointment
        why = {'fee': 'processing fee', 'materials': 'materials already bought', 'decision': "administrator's decision"}
        found = [why[k.kind] for i in self.invoices for k in i.kept_amounts.all() if k.amount]
        if (any(a.status == Appointment.STATUS_COMPLETED for a in self.inspections())
                and any(i.invoice_type == Invoice.INSPECTION and i.status == Invoice.PAID for i in self.invoices)):
            found.append('inspection fee')
        return ', '.join(dict.fromkeys(found))

    def receipts_pending(self):
        """The refund of a cancelled request waits for the review of the material receipts."""
        return any(k.waits_for_receipts for i in self.invoices for k in i.kept_amounts.all())

    def refund_owed(self):
        """Checked money on the request that has not been refunded yet (recorded refunds not sent count too)."""
        from payments.models import InvoicePayment, Refund
        owed = Decimal('0')
        for invoice in self.invoices:
            cleared = sum((p.amount for p in invoice.payments.all() if p.status == InvoicePayment.CLEARED), Decimal('0'))
            refunds = [r for r in invoice.refunds.all() if r.status != Refund.CANCELLED]
            owed += max(cleared - sum((r.amount for r in refunds), Decimal('0')), Decimal('0'))
            owed += sum((r.amount for r in refunds if r.status == Refund.PENDING), Decimal('0'))
        return owed


# ------------------------------------------------------------------ stage
# Job.waiting_on, set by Site Duty (payments/quotations.py) -> (who it waits on, what for)
_HOLDS = {
    'quotation_review': ('Admin', 'The additional materials are waiting for a check.'),
    'quotation_correction': ('Handyman', 'The additional material quotation needs a correction.'),
    'customer_decision': ('Customer', 'The customer decides about the additional materials.'),
    'additional_payment': ('Customer', 'The additional materials are waiting for payment.'),
    'material_confirmation': ('Handyman', 'The handyman checks the materials the customer supplied.'),
    'admin_decision': ('Admin', 'The administrator decides how the work continues.'),
}


def _job_hold(rec, job):
    """(reason, who it waits on) when the work is on hold, or None.
    - The job's own On hold status (Site Duty: e.g. additional materials waiting), with its reason. It is only
      released by the job going back to In progress, so nothing else here can release it.
    - An open complaint (the formal dispute).
    An open Help Centre ticket does not put the job on hold by itself: whether it stops the work is the
    administrator's decision (agreed with the Help Centre developer). Tickets show in the timeline."""
    from complaints.models import Complaint
    from jobs.models import Job
    if job.status == Job.ON_HOLD:
        who, what = _HOLDS.get(job.waiting_on, ('Admin', ''))
        if job.waiting_on == 'additional_payment':
            who = _extra_materials_waiting(rec) or 'Admin'       # Admin: a transfer to check, or no invoice yet
        return ' '.join(filter(None, [what, job.hold_reason.strip()])) or 'The job is on hold.', who
    if any(c.status != Complaint.RESOLVED for c in job.complaints.all()):
        return 'A complaint is open on the job.', 'Admin'
    return None


def _extra_materials_waiting(rec):
    """Who a higher material cost or extra materials wait on (not answered or not paid yet), or ''."""
    from payments.models import Invoice, InvoicePayment, Quotation
    statuses = {q.status for q in rec.quotations if q.quotation_type == Quotation.EXTRA}
    if Quotation.HELD in statuses:
        return 'Admin'
    if statuses & {Quotation.REVISION_REQUESTED, Quotation.RETURNED}:
        return 'Handyman'
    if Quotation.SENT in statuses:
        return 'Customer'
    unpaid = [i for i in rec.invoices if i.invoice_type == Invoice.ADDITIONAL and i.status == Invoice.ISSUED]
    if any(p.status == InvoicePayment.PENDING for i in unpaid for p in i.payments.all()):
        return 'Admin'                                          # a transfer to check
    return 'Customer' if unpaid else ''


def _job_stage(rec, job):
    """The stage once the job exists, or None when the job has not started and nothing is booked yet
    (then the earlier steps decide)."""
    from jobs.models import Job
    from payments.completion import JobCompletion
    from payments.payouts import HandymanPayout
    from .models import Appointment

    payout = getattr(job, 'payout', None)
    if payout is not None and payout.status == HandymanPayout.CONFIRMED:
        return make(CLOSED)
    hold = _job_hold(rec, job)
    if hold:
        return make(ON_HOLD, *hold)
    if job.status == Job.COMPLETED:
        completion = getattr(job, 'completion', None)
        if completion is not None and completion.status == JobCompletion.PROBLEM:
            return make(ON_HOLD, 'The customer reported a problem with the work.')
        if payout is not None:
            return make(AWAITING_PAYOUT, 'Paid; waiting for the handyman to confirm the payout.', 'Handyman')
        if completion is None or completion.is_confirmed:
            if completion is not None and completion.is_reviewed:
                return make(AWAITING_PAYOUT)
            return make(COMPLETED, 'Waiting for the administrator to review the job.', 'Admin')
        return make(COMPLETED, 'Waiting for the customer to confirm the work.')
    waiting = _extra_materials_waiting(rec)
    if waiting:
        return make(ON_HOLD, 'Extra materials are waiting for an answer or payment.', waiting)
    if job.status == Job.IN_PROGRESS:
        return make(IN_PROGRESS)
    # A job that has not started counts as Booked only once the service appointment is confirmed
    if rec.service_appointments(Appointment.STATUS_CONFIRMED):
        return make(BOOKED)
    return None


def _schedule_stage(rec):
    """Paid, no confirmed service date yet: who has to answer the date."""
    from .models import Appointment
    proposals = sorted(rec.service_appointments(Appointment.STATUS_PENDING), key=lambda a: (a.created_at, a.pk))
    if not proposals:
        return make(READY_TO_SCHEDULE)
    latest = proposals[-1]
    if latest.customer_response == Appointment.CUSTOMER_PENDING:
        return make(READY_TO_SCHEDULE, 'A date was proposed; waiting for the customer to answer.', 'Customer')
    if latest.customer_response == Appointment.CUSTOMER_REJECTED:
        return make(READY_TO_SCHEDULE, 'The customer declined the proposed date; waiting for a new date.', 'Handyman')
    return make(READY_TO_SCHEDULE, 'The customer accepted the date; waiting for it to be confirmed.', 'Admin')


def _quotation_stage(rec, quote):
    """The stage from the Service Quotation (or the older labour quotation)."""
    from payments.models import Quotation

    if quote.status == Quotation.ACCEPTED:
        extras = rec.extras_for(quote)
        if any(x.status == Quotation.REVISION_REQUESTED for x in extras):
            return make(QUOTATION_SENT, 'The customer asked for changes to the higher material cost.', 'Handyman')
        if any(x.status == Quotation.SENT for x in extras):
            return make(QUOTATION_SENT, 'The materials cost more than quoted; waiting for the customer.')
        if any(x.status == Quotation.HELD for x in extras):
            return make(QUOTATION_HELD, 'The higher material cost was held by a check.')
        if any(x.status == Quotation.RETURNED for x in extras):
            return make(QUOTATION_HELD, 'The higher material cost was returned to the handyman.', 'Handyman')
        payment = rec.payment_state()
        if payment != 'paid':
            if rec.refund_closed_invoice():
                return make(AWAITING_PAYMENT, 'A refund was recorded on the invoice, so no more payments are taken; '
                                              'the administrator decides what happens to the request.', 'Admin',
                            label='Refund recorded')
            if rec.payment_to_check():
                return make(AWAITING_PAYMENT, 'A payment is waiting to be checked.', 'Admin')
            if rec.invoice_missing():
                return make(AWAITING_PAYMENT, 'The invoice has not been issued yet.', 'Admin')
            return make(AWAITING_PAYMENT, 'Part of the payment is still due.' if payment == 'partial' else '')
        return _schedule_stage(rec)
    if quote.status == Quotation.HELD:
        return make(QUOTATION_HELD)
    if quote.status in (Quotation.SENT, Quotation.REVISED):
        return make(QUOTATION_SENT)
    if quote.status == Quotation.REVISION_REQUESTED:
        return make(QUOTING, 'The customer asked for changes; waiting for the new version.')
    if quote.status == Quotation.RETURNED:
        return make(QUOTING, 'The administrator returned the quotation to the handyman.')
    if quote.status == Quotation.DECLINED:
        return make(QUOTING, 'The customer declined the quotation.', 'Admin')
    if quote.status == Quotation.EXPIRED:
        return make(QUOTING, 'The quotation expired before the customer answered.', 'Admin')
    return make(QUOTING)                                                       # draft


def _choosing_another(rec, handyman_id):
    """The declined / choosing another stage for a handyman released by their quotation, saying how it ended."""
    from payments.models import Quotation
    closed = [q for q in rec.quotations if q.status in (Quotation.DECLINED, Quotation.EXPIRED)
              and q.labour_estimate_id and q.labour_estimate.handyman_id == handyman_id]
    how = 'expired' if closed and closed[-1].status == Quotation.EXPIRED else 'declined'
    note = ('The customer did not answer the quotation in time.' if how == 'expired'
            else 'The customer declined the quotation.')
    return Stage(DECLINED, f'Quotation {how} · Choosing another', STAGES[DECLINED][0], 'Customer', note)


def _without_released(rec):
    """Leave out what belongs to handymen whose quotation was declined or expired: the request moved on."""
    from payments.models import Quotation
    from .models import ServiceRequestAssignment
    gone = {a.handyman_id for a in rec.answers if a.status == ServiceRequestAssignment.STATUS_RELEASED}
    if not gone:
        return
    rec.quotations = [q for q in rec.quotations if not (
        q.status in (Quotation.DECLINED, Quotation.EXPIRED) and q.labour_estimate_id
        and q.labour_estimate.handyman_id in gone)]
    rec.estimates = [e for e in rec.estimates if e.handyman_id not in gone]
    rec.appointments = [a for a in rec.appointments if a.handyman_id not in gone]
    rec.inspection_asks = [a for a in rec.inspection_asks if a.handyman_id not in gone]
def _handyman_left(rec):
    """The handyman left the job (withdrew, or an administrator reassigned it) and nobody has taken it yet.
    Unpaid: the customer chooses another handyman. Paid: an administrator finds the next one, who sets his own price
    (bookings/cancellation.py)."""
    from .models import ServiceRequestAssignment as Offer
    if not any(a.status == Offer.STATUS_ENDED for a in rec.answers):
        return None
    latest = rec.answers[-1]
    if latest.status == Offer.STATUS_ACCEPTED:
        return None                                     # the new handyman took it: the usual steps go on
    paid = rec.job_money() or rec.payment_state() in ('paid', 'partial') or rec.payment_to_check()
    if latest.status == Offer.STATUS_SENT:
        return make(SUBMITTED, 'Offered to a new handyman, who sets his own price.' if paid else '')
    if latest.status == Offer.STATUS_ENDED:
        left = 'withdrew' if latest.ended_by_role == 'handyman' else 'replaced'
        gone = 'The handyman withdrew from the job.' if left == 'withdrew' else 'The handyman was taken off the job.'
        if latest.end_reason == Offer.END_PRICE:
            left, gone = 'price', "The customer declined the new handyman's price."
    else:                                               # the next handyman asked declined: a real decline
        left, gone = '', 'The new handyman declined the job.'
    if paid:
        return make(DECLINED, f'{gone} An administrator finds a new handyman.', 'Admin', left=left)
    return make(DECLINED, f'{gone} The customer chooses another handyman.', left=left)


def _fee_refunded(rec):
    """Same answer as payments.inspection_fee.fee_refunded, from the loaded records."""
    from payments.models import Invoice, InvoicePayment, Refund
    fee = next((i for i in rec.invoices if i.invoice_type == Invoice.INSPECTION and i.status == Invoice.PAID), None)
    if fee is None:
        return False
    kept = (sum(p.amount for p in fee.payments.all() if p.status == InvoicePayment.CLEARED)
            - sum(r.amount for r in fee.refunds.all() if r.status != Refund.CANCELLED))
    return kept < fee.total_amount


def _visit_stage(rec, visit):
    """Who acts next on a scheduled inspection visit."""
    from payments.models import Invoice, InvoicePayment, Refund
    from .models import Appointment
    if visit.status == Appointment.STATUS_CONFIRMED:
        return make(INSPECTION, 'The visit is confirmed; the handyman visits, then marks it as done.', 'Handyman')
    if visit.customer_response == Appointment.CUSTOMER_REJECTED:
        return make(INSPECTION, 'The customer declined the visit date; the administrator proposes another one.', 'Admin')
    if visit.customer_response != Appointment.CUSTOMER_ACCEPTED:
        return make(INSPECTION, 'Waiting for the customer to accept the visit date.', 'Customer')
    fee = next((i for i in rec.invoices if i.invoice_type == Invoice.INSPECTION
                and i.status in (Invoice.ISSUED, Invoice.PAID)), None)
    if fee is None:
        return make(INSPECTION, 'The visit has no fee invoice; the administrator issues it.', 'Admin')
    kept = (sum(p.amount for p in fee.payments.all() if p.status == InvoicePayment.CLEARED)
            - sum(r.amount for r in fee.refunds.all() if r.status != Refund.CANCELLED))
    if fee.status == Invoice.PAID and kept >= fee.total_amount:
        return make(INSPECTION, 'The fee is paid; the administrator confirms the visit.', 'Admin')
    if any(p.status == InvoicePayment.PENDING for p in fee.payments.all()):
        return make(INSPECTION, "The customer reported the fee transfer; the administrator checks it.", 'Admin')
    if fee.status == Invoice.PAID:
        return make(INSPECTION, 'The fee was partly refunded; the administrator sorts it out.', 'Admin')
    return make(INSPECTION, 'Waiting for the customer to pay the inspection fee.', 'Customer')


def _cancelled_stage(rec):
    """Cancelled: what happens to the money (review of 23 Dec). A refund due, money the administrator still has to
    decide on, and money kept for a reason are three different things."""
    refund, decide, kept = rec.cancelled_money()
    if rec.receipts_pending():
        return make(CANCELLED, 'Review the material receipts: the refund is then worked out by itself.', 'Admin', money='decide')
    if refund > 0:
        extra = f' MUR {decide:,.2f} more to decide on.' if decide > 0 else ''
        extra += f' MUR {kept:,.2f} kept: {rec.kept_for()}.' if kept > 0 else ''
        return make(CANCELLED, f'To be refunded: MUR {refund:,.2f}.{extra}', 'Admin', money='refund')
    if decide > 0:
        return make(CANCELLED, f'The administrator decides what happens to MUR {decide:,.2f}.', 'Admin', money='decide')
    if kept > 0:
        why = rec.kept_for()
        return make(CANCELLED, f'MUR {kept:,.2f} inspection fee kept: the visit took place.' if why == 'inspection fee'
                    else f'MUR {kept:,.2f} kept: {why}.', money='kept')
    return make(CANCELLED)


def stage_of(sr):
    """Where this service request has got to. See the module notes."""
    from jobs.models import Job
    from payments.models import LabourEstimate, Quotation
    from .models import Appointment, InspectionRequest, ServiceRequest, ServiceRequestAssignment

    if getattr(sr, 'is_archived', False):       # set by the page: in the archive of the person looking (archive app)
        return make(ARCHIVED)
    rec = _Records(sr)
    if sr.status == ServiceRequest.STATUS_CANCELLED:
        return _cancelled_stage(rec)
    live_jobs = [j for j in rec.jobs if j.status != Job.CANCELLED]
    if live_jobs:
        stage = _job_stage(rec, live_jobs[-1])
        if stage is not None:
            return stage
    if sr.status == ServiceRequest.STATUS_COMPLETED and not live_jobs:      # older requests without a job record
        return make(COMPLETED)
    if rec.service_appointments(Appointment.STATUS_CONFIRMED):
        return make(BOOKED)
    left = _handyman_left(rec)
    if left is not None:
        return left

    latest = rec.answers[-1] if rec.answers else None
    if latest and latest.status == ServiceRequestAssignment.STATUS_RELEASED:
        return _choosing_another(rec, latest.handyman_id)
    _without_released(rec)

    main = [q for q in rec.quotations if q.quotation_type in (Quotation.SERVICE, Quotation.LABOUR)
            and q.status not in (Quotation.CANCELLED, Quotation.REPLACED)]
    if main:
        return _quotation_stage(rec, main[-1])

    inspections = rec.inspections()
    open_visits = [a for a in inspections if a.status != Appointment.STATUS_COMPLETED]
    if open_visits:
        return _visit_stage(rec, max(open_visits, key=lambda a: a.pk))
    ask = rec.inspection_asks[0] if rec.inspection_asks and not inspections else None      # newest first
    if ask and ask.status == InspectionRequest.REQUESTED:
        return make(INSPECTION, 'The handyman asked for an inspection; waiting for the customer to accept or decline.', 'Customer')
    if ask and ask.status == InspectionRequest.ACCEPTED and _fee_refunded(rec):
        return make(ASSIGNED, "The inspection fee was refunded; waiting for the handyman's quotation.")
    if ask and ask.status == InspectionRequest.ACCEPTED:
        return make(INSPECTION, 'The customer accepted the inspection; the administrator schedules it.')

    if rec.estimates:                                           # requests started the earlier way
        estimate = rec.estimates[-1]
        if estimate.status == LabourEstimate.SUBMITTED:
            return make(QUOTING, 'The labour estimate is waiting for the administrator.', 'Admin')
        if estimate.status == LabourEstimate.APPROVED:
            return make(QUOTING, 'The labour estimate is approved; the quotation is being prepared.')
        return make(QUOTING, 'Waiting for a new labour estimate.')

    if sr.status == ServiceRequest.STATUS_REVIEWING or (latest and latest.status == ServiceRequestAssignment.STATUS_REJECTED):
        return make(DECLINED)
    if latest and latest.status == ServiceRequestAssignment.STATUS_ACCEPTED:
        if any(a.status == Appointment.STATUS_COMPLETED for a in inspections):
            return make(ASSIGNED, "The inspection is done; waiting for the handyman's quotation.")
        if ask and ask.status == InspectionRequest.DECLINED:
            return make(ASSIGNED, "The customer declined the inspection; waiting for the handyman's quotation.")
        return make(ASSIGNED, "Waiting for the handyman's quotation.")
    if latest is None or latest.status == ServiceRequestAssignment.STATUS_WITHDRAWN:
        return make(SUBMITTED, 'Not sent to a handyman yet.', 'Admin')
    if latest.status == ServiceRequestAssignment.STATUS_SENT and latest.sent_at <= (
            timezone.now() - timedelta(hours=settings.HANDYMAN_RESPONSE_HOURS)):
        from .handymen import other_handymen
        hours = settings.HANDYMAN_RESPONSE_HOURS
        if not other_handymen(sr):
            # No answer in time, but nobody else can be offered it: it stays with this handyman, who can still answer.
            return make(DECLINED, f'The handyman did not answer within {hours} hours and no other eligible handyman '
                        'exists for this request. They can still answer it, or the administrator can decline it.',
                        'Handyman', label='Handyman did not answer', unanswered=True, no_other=True)
        # No answer in time: the request is back with the customer (bookings.unanswered), like a declined one.
        return make(DECLINED, f'The handyman did not answer within {hours} hours; the customer can choose another.',
                    label='Handyman did not answer / choosing another', unanswered=True)
    return make(SUBMITTED)


def customer_stage(sr):
    """The stage as the customer may see it: a held quotation is still being prepared for them."""
    stage = stage_of(sr)
    if stage.key == QUOTATION_HELD:
        return make(QUOTING)
    if stage.waiting_on == 'Admin' and stage.key in (QUOTING, SUBMITTED, INSPECTION):
        return make(stage.key)                           # no notes about the administrator's checks
    return stage


# ------------------------------------------------------------------ timeline
def _name(user):
    return (user.get_full_name() or user.username) if user else 'the handyman'


_EVENT_DAY = re.compile(r'^(?:(\d{4}-\d{2}-\d{2}) \w+ -> )?(\d{4}-\d{2}-\d{2}) ')


def _visit_days(visit, logged):
    """[(event, the visit's date at that moment)]. The appointment keeps only its latest date, so the earlier ones
    come from the text saved with each event: "2026-12-01 morning" when proposed and
    "2026-12-01 morning -> 2026-12-05 afternoon. notes" when moved (bookings/services.py)."""
    from .models import AppointmentEvent

    def days(event):
        """(date before, date after) saved on a proposal or a move, else (None, None)."""
        found = None
        if event.event_type in (AppointmentEvent.CREATED, AppointmentEvent.RESCHEDULED,
                                AppointmentEvent.RESCHEDULE_ACCEPTED):
            found = _EVENT_DAY.match(f'{event.detail} ')
        try:
            return tuple(date.fromisoformat(d) if d else None for d in found.groups()) if found else (None, None)
        except ValueError:
            return None, None

    saved = [days(event) for event in logged]
    # Before the first saved date: the date the first move started from, else the appointment's own date
    day = next((before or after for before, after in saved if before or after), visit.appointment_date)
    out = []
    for event, (_, after) in zip(logged, saved):
        day = after or day
        out.append((event, day))
    return out


def timeline_of(sr):
    """What happened to the request, oldest first: [{when (aware datetime), text}]. Each line comes from a date
    saved on its record (sent, answered, confirmed...), so later status changes do not remove earlier events."""
    from payments.completion import JobCompletion
    from payments.models import InvoicePayment, Quotation, Refund
    from payments.payouts import HandymanPayout
    from .models import Appointment, AppointmentEvent, InspectionRequest, ServiceRequestAssignment

    rec = _Records(sr)
    events = [(sr.created_at, f'Request {sr.reference} submitted')]
    for answer in rec.answers:
        events.append((answer.sent_at, f'Sent to {_name(answer.handyman)}'))
        if answer.responded_at and answer.status in (ServiceRequestAssignment.STATUS_ACCEPTED, ServiceRequestAssignment.STATUS_ENDED):
            events.append((answer.responded_at, f'Accepted by {_name(answer.handyman)}'))
            if answer.ended_at and answer.end_reason != ServiceRequestAssignment.END_CUSTOMER_CANCELLED:
                name = _name(answer.handyman)
                events.append((answer.ended_at, f'{name} withdrew' if answer.ended_by_role == 'handyman' else
                               f'Price of {name} declined by the customer' if answer.end_reason == ServiceRequestAssignment.END_PRICE
                               else f'{name} replaced: {answer.get_end_reason_display().lower()}'))
        elif answer.responded_at and answer.status == ServiceRequestAssignment.STATUS_REJECTED:
            events.append((answer.responded_at, f'Declined by {_name(answer.handyman)}'))
    for ask in rec.inspection_asks:
        events.append((ask.created_at, 'Inspection requested by the handyman'))
        if ask.responded_at:             # still there if the inspection was closed after the customer accepted it
            answer = 'declined' if ask.status == InspectionRequest.DECLINED else 'accepted'
            events.append((ask.responded_at, f'Inspection {answer} by the customer'))
    replaced_by = {q.previous_id for q in rec.quotations if q.previous_id}
    for quote in rec.quotations:
        name = ('Quotation' if quote.quotation_type != Quotation.EXTRA else
                'Additional materials' if quote.on_site else 'Higher material cost')
        if quote.sent_at:
            events.append((quote.sent_at, f'{name} {quote.number} sent'))
        if quote.status == Quotation.EXPIRED and quote.valid_until:
            ended = timezone.make_aware(datetime.combine(quote.valid_until + timedelta(days=1), time.min))
            events.append((max(ended, quote.sent_at or ended), f'{name} {quote.number} expired'))
        if not quote.responded_at:
            continue
        if quote.status == Quotation.ACCEPTED or getattr(quote, 'payment', None) is not None:
            text = f'{name} {quote.number} accepted'
        elif quote.status == Quotation.DECLINED:
            text = f'{name} {quote.number} declined'
        elif quote.pk in replaced_by or quote.status == Quotation.REVISION_REQUESTED:
            text = f'Customer asked for changes on {quote.number}'
        else:
            text = f'{name} {quote.number} answered by the customer'
        events.append((quote.responded_at, text))
    for invoice in rec.invoices:
        events.append((invoice.issued_at, f'Invoice {invoice.number} issued'))
        for payment in invoice.payments.all():
            if payment.status == InvoicePayment.CLEARED and payment.cleared_at:
                events.append((payment.cleared_at, f'MUR {payment.amount:,.2f} already paid moved to {invoice.number}'
                               if payment.credit_from_id else f'Payment cleared on {invoice.number}'))
        for refund in invoice.refunds.all():
            if refund.status == Refund.COMPLETED and refund.completed_at and not (
                    refund.kind == Refund.CREDIT and refund.reason == Refund.NEW_PRICE):       # told by the payment above
                kind = 'Credit' if refund.kind == Refund.CREDIT else 'Refund'
                events.append((refund.completed_at, f'{kind} of MUR {refund.amount:,.2f} sent'))
    labels = {AppointmentEvent.CREATED: 'date proposed for {date}', AppointmentEvent.RESCHEDULED: 'moved to {date}',
              AppointmentEvent.RESCHEDULE_ACCEPTED: 'moved to {date}',
              AppointmentEvent.RESCHEDULE_DECLINED: 'move request declined',
              AppointmentEvent.CUSTOMER_ACCEPTED: 'date accepted by the customer',
              AppointmentEvent.CUSTOMER_REJECTED: 'date declined by the customer',
              AppointmentEvent.CONFIRMED: 'booked for {date}', AppointmentEvent.COMPLETED: 'visit done',
              AppointmentEvent.CANCELLED: 'cancelled'}
    for visit in rec.appointments:
        kind = 'Inspection' if visit.appointment_type == Appointment.TYPE_INSPECTION else 'Service'
        logged = list(visit.events.all())
        for event, day in _visit_days(visit, logged):
            text = labels.get(event.event_type)
            if text:
                events.append((event.created_at, f'{kind} {text.format(date=f"{day:%d %b %Y}")}'))
        if not any(e.event_type == AppointmentEvent.CONFIRMED for e in logged) and visit.confirmed_at:
            events.append((visit.confirmed_at, f'{kind} booked for {visit.appointment_date:%d %b %Y}'))
    for job in rec.jobs:
        logs = sorted(job.time_logs.all(), key=lambda t: t.arrived_at)
        if logs:
            events.append((logs[0].arrived_at, 'Work started'))
        if job.completed_at:
            events.append((job.completed_at, 'Work completed'))
        for complaint in job.complaints.all():
            events.append((complaint.created_at, f'Complaint {complaint.reference} opened'))
        for ticket in job.tickets.all():
            events.append((ticket.created_at, f'Help Centre ticket {ticket.reference} opened'))
        completion = getattr(job, 'completion', None)
        if completion is not None and completion.responded_at and completion.status == JobCompletion.CONFIRMED:
            events.append((completion.responded_at, 'Confirmed by the customer'))
        if completion is not None and completion.status == JobCompletion.PROBLEM and completion.responded_at:
            events.append((completion.responded_at, 'Problem reported by the customer'))
        if completion is not None and completion.reviewed_at:
            events.append((completion.reviewed_at, 'Reviewed by the administrator'))
        payout = getattr(job, 'payout', None)
        if payout is not None:
            events.append((payout.recorded_at, f'Payout {payout.number} paid on {payout.date_paid:%d %b %Y}'))
            if payout.confirmed_at and payout.status == HandymanPayout.CONFIRMED:
                events.append((payout.confirmed_at, 'Payout confirmed by the handyman'))
    events = [e for e in events if e[0] is not None]
    events.sort(key=lambda e: e[0])
    return [{'when': when, 'text': text} for when, text in events]
