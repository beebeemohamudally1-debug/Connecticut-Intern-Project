"""Handyman payouts.

After a job is completed and the customer's job invoice is cleared, the administrator pays the
handyman offline and records it here. The handyman then confirms that he received the money.

Kept in its own module so the quotation, invoice and receipt models are not touched. The one
line that loads it is at the bottom of payments/models.py.
"""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator
from django.db import models, transaction
from django.db.models import Q, Sum
from django.utils import timezone

User = settings.AUTH_USER_MODEL
MAX_PROOF_BYTES = 5 * 1024 * 1024


def _require_role(user, role, message):
    if getattr(user, 'role', None) != role:
        raise ValidationError(message)


def _validate_proof_size(f):
    if f.size > MAX_PROOF_BYTES:
        raise ValidationError('The proof must be 5 MB or smaller.')


def _notify(user, title, message, url=''):
    """Best effort: a notification problem must never stop a payout."""
    try:
        from notifications.models import Notification
        Notification.objects.create(recipient=user, notification_type='job', title=title, message=message, url=url)
    except Exception:
        pass


def _money(value):
    return Decimal(value or 0).quantize(Decimal('0.01'))


# ============================================================ the payout calendar (settings, spec section 13)
# How often handymen are paid, on which day, and when a job must be reviewed to make that day's payout are open
# decisions. Weekly is the preferred cycle; the day and the cutoff are settings until the team agrees.
def payout_weekday():
    """Day of the week handymen are paid, 0 = Monday ... 6 = Sunday (PAYOUT_WEEKDAY, default Friday)."""
    return int(getattr(settings, 'PAYOUT_WEEKDAY', 4))


def payout_cutoff_days():
    """A job must be reviewed this many days before the payout day to be in that payout (PAYOUT_CUTOFF_DAYS)."""
    return int(getattr(settings, 'PAYOUT_CUTOFF_DAYS', 2))


def cycle_date_for(day):
    """The payout day of the cycle a date belongs to: the first payout weekday on or after that date."""
    return day + timedelta(days=(payout_weekday() - day.weekday()) % 7)


def payout_date_for(job):
    """The payout day a reviewed job will be paid on: the first cycle whose cutoff is not before the review."""
    completion = getattr(job, 'completion', None)
    reviewed = completion.reviewed_at if completion is not None else None
    reviewed_on = timezone.localtime(reviewed).date() if reviewed else timezone.localdate()
    return cycle_date_for(max(reviewed_on + timedelta(days=payout_cutoff_days()), timezone.localdate()))


# ============================================================ the model
class HandymanPayout(models.Model):
    """The payout to a handyman for one completed job, funded by the customer's cleared job invoice."""

    PAID, CONFIRMED = 'paid', 'confirmed'
    STATUS_CHOICES = [(PAID, 'Paid, waiting for confirmation'), (CONFIRMED, 'Confirmed by handyman')]
    METHOD_CHOICES = [('bank_transfer', 'Bank transfer')]      # bank transfer only (spec contract C4)

    number = models.CharField(max_length=20, unique=True, editable=False)
    # CASCADE on job and invoice so the demo data reset (seed_demo) can still delete jobs and invoices
    job = models.OneToOneField('jobs.Job', on_delete=models.CASCADE, related_name='payout')
    handyman = models.ForeignKey(User, on_delete=models.PROTECT, related_name='payouts')
    invoice = models.ForeignKey('payments.Invoice', on_delete=models.CASCADE, related_name='payouts')
    labour_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)        # MUR
    materials_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)     # MUR
    amount = models.DecimalField(max_digits=10, decimal_places=2)                          # labour + materials
    date_paid = models.DateField()
    method = models.CharField(max_length=15, choices=METHOD_CHOICES)
    reference = models.CharField(max_length=60, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PAID)
    batch = models.ForeignKey('payments.PayoutBatch', null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='payouts')           # the handyman's payout for the cycle
    recorded_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='payouts_recorded')
    recorded_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    proof_image = models.ImageField(
        upload_to='receipts/payouts/', blank=True,
        validators=[FileExtensionValidator(['jpg', 'jpeg', 'png']), _validate_proof_size])

    class Meta:
        ordering = ['-recorded_at']

    def __str__(self):
        return f'{self.number} - MUR {self.amount}'

    @property
    def is_confirmed(self):
        return self.status == self.CONFIRMED

    # ---- cross-check: what the customer paid against what the handyman receives ----
    @property
    def customer_paid(self):
        return self.invoice.total_amount

    @property
    def platform_margin(self):
        return self.customer_paid - self.amount

    @property
    def suggested(self):
        return suggested_amounts(self.job)

    @property
    def cross_check(self):
        """A short list of notes for the administrator. Empty means everything lines up."""
        notes = []
        labour, materials = self.suggested
        if labour is not None and self.labour_amount != labour:
            notes.append(f"Labour paid (MUR {self.labour_amount}) differs from the approved estimate (MUR {labour}).")
        if self.materials_amount != materials:
            notes.append(f"Materials paid (MUR {self.materials_amount}) differ from the approved receipts (MUR {materials}).")
        if self.platform_margin < 0:
            notes.append("The payout is more than the customer paid.")
        if self.amount > ceiling(self.invoice):
            notes.append("The payout is more than the labour (without the platform fee) plus the materials paid for.")
        return notes

    # ---- rules ----
    @classmethod
    def blocker(cls, job):
        """Why this job cannot be paid out yet. Returns (invoice, message); message is '' when it can."""
        from .models import Invoice
        if job.status != 'completed':
            return None, "The job has not been completed."
        if job.service_request_id is None:
            return None, "This job is not linked to a service request, so there is no customer payment to pay from."
        invoice = Invoice.objects.filter(request_id=job.service_request_id, invoice_type=Invoice.JOB, status=Invoice.PAID).first()
        if invoice is None:
            return None, "The customer's payment has not been cleared yet."
        if cls.objects.filter(job=job).exists():
            return invoice, "This job has already been paid out."
        from .completion import confirmation_blocker, review_blocker
        from .disputes import hold_blocker
        return invoice, confirmation_blocker(job) or review_blocker(job) or hold_blocker(job)

    @classmethod
    def record(cls, by, job, *, labour_amount, materials_amount, date_paid, method, reference=''):
        """The administrator records the offline payout."""
        from .models import DocumentCounter
        _require_role(by, 'admin', "Only an administrator can record a payout.")
        invoice, problem = cls.blocker(job)
        if problem:
            raise ValidationError(problem)
        labour, materials = _money(labour_amount), _money(materials_amount)
        if labour < 0 or materials < 0:
            raise ValidationError("Amounts cannot be negative.")
        total = labour + materials
        if total <= 0:
            raise ValidationError("The payout must be more than zero.")
        limit = payable_limit(job, invoice)
        if total > limit:
            raise ValidationError(
                f"The payout cannot be more than MUR {limit}: the labour without the platform fee plus the "
                "materials the customer paid for, less any refund and any amount still held.")
        if date_paid > timezone.localdate():
            raise ValidationError("The payment date cannot be in the future.")
        if method not in dict(cls.METHOD_CHOICES):
            raise ValidationError("Choose how the handyman was paid.")
        with transaction.atomic():
            batch = PayoutBatch.for_payment(job.handyman, date_paid)
            payout = cls.objects.create(
                number=DocumentCounter.next_number('PAY'), job=job, handyman=job.handyman, invoice=invoice,
                labour_amount=labour, materials_amount=materials, amount=total, batch=batch,
                date_paid=date_paid, method=method, reference=reference, recorded_by=by)
        from django.urls import reverse
        _notify(job.handyman, 'Payout recorded',
                f'A payout of MUR {total} for job {job.reference} was recorded in statement {batch.number}. '
                'Please confirm that you received it.',
                reverse('payments:payout_detail', args=[payout.pk]))
        return payout

    def confirm(self, by, proof=None):
        """The handyman confirms he received the payout, with an optional proof of payment."""
        if by != self.handyman:
            raise ValidationError("Only the handyman who was paid can confirm this payout.")
        if self.status != self.PAID:
            raise ValidationError("This payout has already been confirmed.")
        if proof:
            self.proof_image = proof
            try:
                self.full_clean(exclude=['number'])
            except ValidationError as error:
                raise ValidationError(' '.join(error.messages))
        with transaction.atomic():
            self.status, self.confirmed_at = self.CONFIRMED, timezone.now()
            self.save()
            # The jobs app has a "Finished work" payout stage for exactly this moment
            from jobs.models import Job
            Job.objects.filter(pk=self.job_id).update(payout_stage=Job.PAYOUT_FINISHED)
        try:
            from notifications.services import notify_admins
            notify_admins('job', 'Payout confirmed', f'{self.handyman} confirmed payout {self.number}.')
        except Exception:
            pass


# ============================================================ the weekly statement
class PayoutBatch(models.Model):
    """One statement per handyman and payout cycle. Each job paid out in the cycle is one line (its labour and
    its materials reimbursement are shown separately). A line is a HandymanPayout, and a job has only one,
    so a line can never be paid twice."""

    number = models.CharField(max_length=20, unique=True, editable=False)
    handyman = models.ForeignKey(User, on_delete=models.PROTECT, related_name='payout_batches')
    cycle_date = models.DateField()                       # the payout day of the cycle
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-cycle_date', '-pk']
        constraints = [models.UniqueConstraint(fields=['handyman', 'cycle_date'], name='one_payout_batch_per_cycle')]

    def __str__(self):
        return f'{self.number} - {self.handyman} - {self.cycle_date}'

    @classmethod
    def for_payment(cls, handyman, date_paid):
        """The handyman's statement for the cycle a payment date falls in (made when the first line is paid)."""
        from .models import DocumentCounter
        cycle = cycle_date_for(date_paid)
        batch = cls.objects.filter(handyman=handyman, cycle_date=cycle).first()
        if batch is None:
            batch = cls.objects.create(number=DocumentCounter.next_number('PST'), handyman=handyman, cycle_date=cycle)
        return batch

    @property
    def total(self):
        return _money(self.payouts.aggregate(t=Sum('amount'))['t'])

    @property
    def labour_total(self):
        return _money(self.payouts.aggregate(t=Sum('labour_amount'))['t'])

    @property
    def materials_total(self):
        return _money(self.payouts.aggregate(t=Sum('materials_amount'))['t'])

    @property
    def is_confirmed(self):
        return not self.payouts.filter(status=HandymanPayout.PAID).exists()

    def confirm(self, by, proof=None):
        """The handyman confirms every line of the statement at once."""
        if by != self.handyman:
            raise ValidationError("Only the handyman who was paid can confirm this statement.")
        waiting = list(self.payouts.filter(status=HandymanPayout.PAID))
        if not waiting:
            raise ValidationError("This statement has already been confirmed.")
        with transaction.atomic():
            for payout in waiting:
                payout.confirm(by, proof)


def ceiling(invoice):
    """The most the handyman can ever get from a job: the labour WITHOUT the platform fee (the fee is the
    platform's earning, spec 10), plus the materials the customer paid for, which are
      + the materials on the job invoice,
      + the extra materials invoices of the request that are paid (a higher material cost the customer approved),
      - the materials money refunded to the customer because it was not spent (spec 5.7a)."""
    from .models import Invoice, Refund
    extra = (Invoice.objects.filter(request_id=invoice.request_id, invoice_type=Invoice.ADDITIONAL, status=Invoice.PAID)
             .aggregate(t=Sum('materials_amount'))['t'])
    unused = (Refund.objects.filter(
        Q(invoice=invoice) | Q(invoice__request_id=invoice.request_id,
                              invoice__invoice_type=Invoice.ADDITIONAL,
                              invoice__status=Invoice.PAID),
        reason=Refund.UNUSED_MATERIALS,
    ).exclude(status=Refund.CANCELLED).aggregate(t=Sum('amount'))['t'])
    return invoice.labour_without_fee + invoice.materials_amount + _money(extra) - _money(unused)


def payable_limit(job, invoice=None):
    """What can still be paid for a job: the ceiling, less money refunded for a dispute, less the amount
    held while a complaint is open. Never below zero."""
    from .disputes import dispute_refunds, held_amount
    from .models import Invoice
    if invoice is None:
        invoice = Invoice.objects.filter(request_id=job.service_request_id, invoice_type=Invoice.JOB,
                                         status=Invoice.PAID).first()
    if invoice is None:
        return Decimal('0.00')
    return max(_money(ceiling(invoice) - dispute_refunds(job) - held_amount(job)), Decimal('0.00'))


def amounts_warning(job):
    """'' when the approved amounts (the estimate and the approved receipts), less any dispute refund, fit in what
    the customer paid for. Otherwise a sentence saying they do not, so nobody is paid less than the job is worth
    without noticing. (An amount held for an open dispute is not a warning: that is the hold doing its job.)"""
    from .disputes import dispute_refunds
    from .models import Invoice
    labour, materials = suggested_amounts(job)
    if labour is None:
        return "No approved labour estimate is linked: enter the labour amount yourself."
    invoice = Invoice.objects.filter(request_id=job.service_request_id, invoice_type=Invoice.JOB,
                                     status=Invoice.PAID).first()
    if invoice is None:
        return ""
    wanted = max(labour - dispute_refunds(job), Decimal('0')) + materials
    allowed = ceiling(invoice) - dispute_refunds(job)
    if wanted > allowed:
        return (f"The approved labour and receipts come to MUR {_money(wanted)}, but the customer paid for only "
                f"MUR {_money(allowed)} (labour without the fee plus materials). Check the receipts and the invoices.")
    return ""


def default_amounts(job):
    """(labour, materials) to prefill the payout form: the approved amounts, less a dispute refund, and never
    more than the limit. labour is None when no estimate is linked."""
    from .disputes import dispute_refunds
    labour, materials = suggested_amounts(job)
    if labour is None:
        return None, materials
    limit = payable_limit(job)
    labour = max(labour - dispute_refunds(job), Decimal('0'))
    materials = min(materials, limit)
    labour = min(labour, max(limit - materials, Decimal('0')))
    return _money(labour), _money(materials)


def payout_queue():
    """Every completed job with a cleared customer payment that has not been paid out, with what is needed
    before it can be paid: [{job, problem, labour, materials, limit, held, payout_date, can_review}].
    problem is '' when the administrator can pay it now."""
    from .disputes import held_amount
    rows = []
    for job in jobs_ready_for_payout().select_related('completion'):
        invoice, problem = HandymanPayout.blocker(job)
        labour, materials = suggested_amounts(job)
        held = held_amount(job)
        completion = getattr(job, 'completion', None)
        rows.append({
            'job': job, 'problem': problem, 'labour': labour, 'materials': materials, 'held': held,
            'limit': payable_limit(job, invoice), 'payout_date': payout_date_for(job),
            'warning': amounts_warning(job) if not problem else '',
            'can_review': bool(problem.startswith('The administrator has not reviewed')),
            'waiting_for_customer': completion is not None and completion.is_waiting,
        })
    return rows


# ============================================================ helpers other code can use
def suggested_amounts(job):
    """(labour, materials) the handyman should receive. labour is None when no estimate is linked.

    labour    = the handyman's approved labour estimate behind the labour quotation
    materials = the total of his approved material receipts on the request: the ones he uploaded himself, so after
                a reassignment each handyman is repaid what he bought (bookings/cancellation.py take_over)
    """
    from .models import Invoice, MaterialReceipt
    labour = None
    invoice = Invoice.objects.filter(request_id=job.service_request_id, invoice_type=Invoice.JOB).exclude(status=Invoice.CANCELLED).first()
    if invoice and invoice.labour_quotation_id and invoice.labour_quotation.labour_estimate_id:
        estimate = invoice.labour_quotation.labour_estimate
        if estimate.status == 'approved':
            labour = estimate.amount
    spent = MaterialReceipt.objects.filter(
        purchase_request__request_id=job.service_request_id, uploaded_by_id=job.handyman_id,
        status=MaterialReceipt.APPROVED).aggregate(total=Sum('amount_spent'))['total']
    return labour, _money(spent)


def jobs_ready_for_payout():
    """Completed jobs whose customer payment is cleared and that have not been paid out."""
    from jobs.models import Job
    from .models import Invoice
    return (Job.objects.filter(status='completed', payout__isnull=True, service_request__invoices__invoice_type=Invoice.JOB,
                               service_request__invoices__status=Invoice.PAID)
            .distinct().select_related('handyman', 'customer', 'service_request'))


def jobs_waiting_for_customer_payment():
    """Completed jobs where the customer has not cleared the job invoice yet."""
    from jobs.models import Job
    from .models import Invoice
    cleared = Invoice.objects.filter(invoice_type=Invoice.JOB, status=Invoice.PAID).values('request_id')
    return (Job.objects.filter(status='completed', payout__isnull=True).exclude(service_request_id__in=cleared)
            .select_related('handyman', 'customer'))


def handyman_earnings(handyman, year=None, month=None):
    """Figures for a handyman's earnings card. The dashboard owner can call this to show real numbers.

    paid_this_month         payouts paid in the month (default: this month), confirmed or not, in MUR
    confirmed_total         everything the handyman has confirmed receiving
    waiting_confirmation    paid out but not confirmed yet
    ready_for_payout        completed jobs the customer has paid for, waiting for the administrator
    waiting_for_customer    completed jobs the customer has not paid for yet
    """
    today = timezone.localdate()
    year, month = year or today.year, month or today.month
    mine = HandymanPayout.objects.filter(handyman=handyman)
    total = lambda qs: _money(qs.aggregate(t=Sum('amount'))['t'])
    from .disputes import held_amount
    from jobs.models import Job
    queue = [row for row in payout_queue() if row['job'].handyman_id == handyman.pk]
    ready_now = [row for row in queue if not row['problem']]
    held = _money(sum((held_amount(job) for job in Job.objects.filter(handyman=handyman, payout__isnull=True,
                                                                         complaints__isnull=False).distinct()), Decimal('0')))
    return {
        'held': held,                                          # disputed money kept back while a complaint is open
        'upcoming': _money(sum((row['limit'] for row in ready_now), Decimal('0'))),       # reviewed jobs, next payout
        'upcoming_reimbursement': _money(sum((row['materials'] or 0 for row in ready_now), Decimal('0'))),
        'reimbursed_total': _money(mine.aggregate(t=Sum('materials_amount'))['t']),      # materials paid back so far
        'next_payout_date': min((row['payout_date'] for row in ready_now), default=None),
        'paid_this_month': total(mine.filter(date_paid__year=year, date_paid__month=month)),
        'confirmed_total': total(mine.filter(status=HandymanPayout.CONFIRMED)),
        'waiting_confirmation': total(mine.filter(status=HandymanPayout.PAID)),
        'ready_for_payout': len(ready_now),
        'waiting_for_customer': jobs_waiting_for_customer_payment().filter(handyman=handyman).count(),
    }
