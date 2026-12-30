from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.db import IntegrityError, models, transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

User = settings.AUTH_USER_MODEL

# bookings.Appointment.clean() uses Quotation.ACCEPTED, Quotation.request and the
# reverse link `payment`. Do not rename them.

BANK_TRANSFER = 'bank_transfer'      # the only method accepted for new customer payments


def _require_role(user, role, message):
    if getattr(user, 'role', None) != role:
        raise ValidationError(message)


# ====================================================== labour estimates
class LabourEstimate(models.Model):
    """The handyman's labour cost estimate, reviewed by the administrator."""

    SUBMITTED, APPROVED, REJECTED, REVISION_REQUESTED = 'submitted', 'approved', 'rejected', 'revision_requested'
    STATUS_CHOICES = [
        (SUBMITTED, 'Submitted'),
        (APPROVED, 'Approved'),
        (REJECTED, 'Rejected'),
        (REVISION_REQUESTED, 'Revision requested'),
    ]

    request = models.ForeignKey('bookings.ServiceRequest', on_delete=models.PROTECT, related_name='labour_estimates')
    handyman = models.ForeignKey(User, on_delete=models.PROTECT, related_name='labour_estimates')
    amount = models.DecimalField(max_digits=10, decimal_places=2)          # MUR
    breakdown = models.TextField(blank=True)
    # Service Quotation: the labour part in separate fields (no hours)
    work_to_do = models.TextField(blank=True)
    parts_or_areas = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=SUBMITTED)
    admin_note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='estimates_reviewed')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Estimate {self.pk} - MUR {self.amount}"

    def _review(self, by, new_status, note=''):
        _require_role(by, 'admin', "Only an administrator can review an estimate.")
        if self.status != self.SUBMITTED:
            raise ValidationError("Only a submitted estimate can be reviewed.")
        if new_status != self.APPROVED and not note.strip():
            raise ValidationError("Please give a reason.")
        self.status, self.admin_note = new_status, note
        self.reviewed_by, self.reviewed_at = by, timezone.now()
        self.save()

    def approve(self, by):
        self._review(by, self.APPROVED)

    def reject(self, by, note):
        self._review(by, self.REJECTED, note)

    def request_revision(self, by, note):
        _require_role(by, 'admin', "Only an administrator can review an estimate.")
        if self.status not in (self.SUBMITTED, self.APPROVED):
            raise ValidationError("Only a submitted or approved estimate can be sent back for revision.")
        if not (note or '').strip():
            raise ValidationError("Please give the handyman a revision note.")
        self.status, self.admin_note = self.REVISION_REQUESTED, note.strip()
        self.reviewed_by, self.reviewed_at = by, timezone.now()
        self.save()

    def resubmit(self, by, amount, breakdown):
        if by != self.handyman:
            raise ValidationError("Only the handyman who made the estimate can revise it.")
        if self.status != self.REVISION_REQUESTED:
            raise ValidationError("Only an estimate with a revision request can be resubmitted.")
        self.amount, self.breakdown, self.status = amount, breakdown, self.SUBMITTED
        self.save()


# ============================================================ quotations
def quotation_base(service_request):
    """QT-<request digits>: SR-1029 gives QT-1029 (the request id when there is no reference)."""
    digits = ''.join(ch for ch in (service_request.reference or '') if ch.isdigit()) or str(service_request.pk)
    return f'QT-{digits}'


def highest_quotation_suffix(base, numbers):
    """The highest position used among these numbers: QT-1029 is 1, QT-1029-3 is 3, none is 0."""
    highest = 0
    for number in numbers:
        if number == base:
            highest = max(highest, 1)
        elif number.startswith(base + '-') and number[len(base) + 1:].isdigit():
            highest = max(highest, int(number[len(base) + 1:]))
    return highest


def numbered(base, position):
    return base if position == 1 else f'{base}-{position}'


def quotation_number(service_request, quotations):
    """The next quotation number worked out from the numbers given (a queryset or a list of numbers):
    one above the highest, so a gap is never filled. Quotation._next_number also uses the request's
    QuotationCounter, so a deleted highest number is not given out again either."""
    base = quotation_base(service_request)
    taken = quotations.exclude(number='').values_list('number', flat=True) if hasattr(quotations, 'exclude') else quotations
    return numbered(base, highest_quotation_suffix(base, taken) + 1)


class QuotationCounter(models.Model):
    """The last quotation position given out for a request (QT-1029-3 is 3). It never goes down, so a number
    is never given out twice, even after the quotation that had it is deleted."""

    request = models.OneToOneField('bookings.ServiceRequest', on_delete=models.CASCADE, related_name='quotation_counter')
    last = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.request} - last quotation position {self.last}"

    @classmethod
    def take_next(cls, service_request):
        """Move the counter on by one and return the new number. Call it inside the transaction that saves the
        quotation, so a save that fails gives the position back."""
        base = quotation_base(service_request)
        used = Quotation.objects.filter(request=service_request).exclude(number='').values_list('number', flat=True)
        highest = highest_quotation_suffix(base, used)
        counter, _ = cls.objects.get_or_create(request=service_request)
        # Never below a number that exists (a request from before the counter, or a number set by hand)
        cls.objects.filter(pk=counter.pk, last__lt=highest).update(last=highest)
        cls.objects.filter(pk=counter.pk).update(last=F('last') + 1)          # one step in the database
        counter.refresh_from_db()
        return numbered(base, counter.last)


class Quotation(models.Model):
    """A customer-facing quotation in MUR.

    SERVICE: the one quotation the handyman sends, with labour, material and fee lines (QuotationLine).
    FINAL: the final material quotation the system sends once the material receipts are approved: the
    actual material cost, one line per receipt. The customer only reads it (nothing to accept).
    EXTRA: a higher material cost. Before buying, the handyman sends the new material prices when they are
    higher than the approved quotation; the customer approves (the new total is used), asks for changes or
    declines (the request is cancelled when nothing is paid yet). total_amount is the difference,
    materials_amount the new total. The customer pays the difference on its own invoice before the extra is bought.
    LABOUR and MATERIAL: the older separate quotations made by the administrator, kept so
    existing records, payments and invoices still work."""

    DRAFT, SENT, REVISION_REQUESTED, REVISED = 'draft', 'sent', 'revision_requested', 'revised'
    ACCEPTED, DECLINED, CANCELLED = 'accepted', 'declined', 'cancelled'
    REPLACED = 'replaced'          # an earlier version of a Service Quotation, kept for history
    HELD = 'held'                  # a quotation check failed: waits for the administrator (not sent yet)
    RETURNED = 'returned'          # the administrator sent a held quotation back to the handyman to fix
    EXPIRED = 'expired'            # the customer did not answer a Service Quotation by valid_until
    STATUS_CHOICES = [
        (DRAFT, 'Draft'),
        (SENT, 'Sent to customer'),
        (REVISION_REQUESTED, 'Revision requested'),
        (REVISED, 'Revised'),
        (ACCEPTED, 'Accepted'),
        (DECLINED, 'Declined'),
        (CANCELLED, 'Cancelled'),
        (REPLACED, 'Replaced by a newer version'),
        (HELD, 'Held for the admin to check'),
        (RETURNED, 'Returned to the handyman'),
        (EXPIRED, 'Expired'),
    ]
    LABOUR, MATERIAL, SERVICE, FINAL, EXTRA = 'labour', 'material', 'service', 'final', 'extra'
    TYPE_CHOICES = [(LABOUR, 'Labour'), (MATERIAL, 'Material'), (SERVICE, 'Service quotation'),
                    (FINAL, 'Final material quotation'), (EXTRA, 'Higher material cost')]

    request = models.ForeignKey('bookings.ServiceRequest', on_delete=models.PROTECT, related_name='quotations')
    # QT-1029 for request SR-1029; a later quotation on the same request is QT-1029-2, QT-1029-3...
    # A new version of a quotation keeps its number (and gets the next revision_number). Set on save.
    number = models.CharField(max_length=30, blank=True, editable=False, db_index=True)
    quotation_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default=LABOUR)
    labour_estimate = models.ForeignKey(LabourEstimate, null=True, blank=True, on_delete=models.SET_NULL, related_name='quotations')
    work_description = models.TextField()
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)   # MUR, one fixed total
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=DRAFT)
    revision_number = models.PositiveIntegerField(default=1)
    customer_note = models.TextField(blank=True)       # the customer's revision request
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='quotations_created')
    created_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    # Amounts by line (MUR): total_amount = labour_amount + fee_amount + materials_amount
    labour_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    fee_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    fee_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    materials_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    handyman_note = models.TextField(blank=True)       # the handyman's note to the customer
    sent_at = models.DateTimeField(null=True, blank=True)
    previous = models.OneToOneField('self', null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='next_version')    # the version this one replaced
    based_on = models.OneToOneField('self', null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='final_material')  # FINAL: the Service Quotation it completes
    extra_for = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT,
                                  related_name='extra_costs')       # EXTRA: the Service Quotation it raises
    # Quotation checks (Service Quotations): the service the handyman priced, why it was held, and the
    # administrator's decision
    on_site = models.BooleanField(default=False)
    on_site_report = models.TextField(blank=True)

    SUPPLY_CHOICES = [
        ('', 'Awaiting decision'),
        ('pay', 'Approve and pay'),
        ('self_supply', 'Supply materials myself'),
        ('decline', 'Decline additional materials'),
    ]

    supply_decision = models.CharField(
        max_length=20,
        choices=SUPPLY_CHOICES,
        blank=True,
        default='',
    )
    materials_confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    hold_resolved_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    hold_resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name='resolved_material_holds',
    )
    service = models.ForeignKey('services.Service', null=True, blank=True, on_delete=models.SET_NULL,
                                related_name='quotations')
    hold_reasons = models.TextField(blank=True)        # one failed check per line
    checked_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='quotations_checked')
    checked_at = models.DateTimeField(null=True, blank=True)
    admin_note = models.TextField(blank=True)          # why the administrator returned it
    # Service Quotations: how long the work takes, compared with the labour amount (check_quotation)
    estimated_hours = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
                                          validators=[MinValueValidator(Decimal('0.01'))])
    # The last day the customer can accept it, set when it is sent. Empty: no limit (older quotations)
    valid_until = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['request', 'quotation_type'],
                condition=Q(
                    status__in=[
                        'draft', 'sent', 'revision_requested',
                        'revised', 'accepted', 'held', 'returned'
                    ]
                ) & ~Q(quotation_type='extra'),
                name='one_live_quotation_per_request_and_type',
            ),
            models.UniqueConstraint(
                fields=['request', 'quotation_type'],
                condition=Q(
                    quotation_type='extra',
                    status__in=[
                        'draft', 'sent', 'revision_requested',
                        'revised', 'held', 'returned'
                    ]
                ),
                name='one_pending_extra_quotation_per_request',
            ),
            models.UniqueConstraint(
                fields=['number', 'revision_number'],
                condition=~Q(number=''),
                name='unique_quotation_number_and_revision',
            ),
        ]

    def __str__(self):
        return f"{self.get_quotation_type_display()} quotation {self.number or self.pk} - MUR {self.total_amount}"

    NUMBER_TRIES = 5

    def save(self, *args, **kwargs):
        if self.number or not self.request_id:
            return super().save(*args, **kwargs)
        # A new number. The counter moves on in the same transaction as the save, so a refused save gives the
        # number back. If another quotation took the same number at the same moment, the database refuses
        # the save, so try again with the next number.
        for attempt in range(self.NUMBER_TRIES):
            try:
                with transaction.atomic():
                    self.number = self._next_number()
                    return super().save(*args, **kwargs)
            except IntegrityError:
                clash = Quotation.objects.filter(number=self.number, revision_number=self.revision_number
                                                 ).exclude(pk=self.pk).exists()
                self.number = ''
                if not clash or attempt == self.NUMBER_TRIES - 1:
                    raise

    def _next_number(self):
        """The quotation number: tied to the request (SR-1029 gives QT-1029, then QT-1029-2...)."""
        if self.previous_id:
            previous = Quotation.objects.filter(pk=self.previous_id).values_list('number', flat=True).first()
            if previous:
                return previous                      # a new version keeps the number
        return QuotationCounter.take_next(self.request)

    # ---- admin side ----
    def send(self):
        """Send a draft, re-issue a revised quotation, or send a held one the administrator approved."""
        if self.status not in (self.DRAFT, self.REVISED, self.HELD):
            raise ValidationError("Only a draft, revised or held quotation can be sent.")
        if self.status == self.REVISED:
            self.revision_number += 1
        self.status = self.SENT
        self.sent_at = timezone.now()
        if self.is_service:
            from site_settings.values import current
            self.valid_until = timezone.localdate() + timedelta(days=current().quotation_valid_days)
        self.save()

    @property
    def past_validity(self):
        """True when the customer can no longer accept it, even if expire_quotations has not run yet."""
        return self.status == self.SENT and self.valid_until is not None and self.valid_until < timezone.localdate()

    @property
    def hours_text(self):
        """'1 hour', '2.5 hours', or '' when no hours were given."""
        if not self.estimated_hours:
            return ''
        number = f'{self.estimated_hours:.2f}'.rstrip('0').rstrip('.')
        return f"{number} hour{'' if number == '1' else 's'}"

    @property
    def hourly_rate(self):
        """Labour (without the fee) per estimated hour, or None when no hours were given."""
        if not self.estimated_hours:
            return None
        return (self.labour_amount / self.estimated_hours).quantize(Decimal('0.01'))

    @property
    def is_service(self):
        return self.quotation_type == self.SERVICE

    @property
    def hold_reason_list(self):
        return [line for line in self.hold_reasons.splitlines() if line.strip()]

    @property
    def is_final(self):
        return self.quotation_type == self.FINAL

    @property
    def is_extra(self):
        return self.quotation_type == self.EXTRA

    @property
    def amount_due(self):
        """What the customer pays for this quotation. A Service Quotation is paid on its job invoice, so once the
        invoice is issued its amounts are locked (spec 3.1): the invoice total, whatever the receipts come to.
        Requests invoiced after the final material quotation (the earlier way) pay labour + fee + the final total."""
        if self.is_service:
            invoice = (self.request.invoices.filter(invoice_type=Invoice.JOB).exclude(status=Invoice.CANCELLED)
                       .order_by('-issued_at', '-pk').first())
            if invoice is not None:
                return invoice.total_amount
        final = getattr(self, 'final_material', None) if self.is_service else None
        if final is not None:
            return self.labour_amount + self.fee_amount + final.total_amount
        return self.total_amount

    @property
    def handyman(self):
        """The handyman who priced this quotation, or None (older quotations made by an administrator)."""
        return self.labour_estimate.handyman if self.labour_estimate_id else None

    def update(self, total_amount, work_description):
        if self.status not in (self.DRAFT, self.REVISED):
            raise ValidationError("Only a draft or revised quotation can be edited.")
        self.total_amount, self.work_description = total_amount, work_description
        self.save()

    def revise(self, by, total_amount, work_description):
        """The administrator answers a customer's revision request."""
        _require_role(by, 'admin', "Only an administrator can revise a quotation.")
        if self.status != self.REVISION_REQUESTED:
            raise ValidationError("Only a quotation with a revision request can be revised.")
        self.total_amount, self.work_description = total_amount, work_description
        self.status = self.REVISED
        self.save()

    @transaction.atomic
    def cancel(self, by):
        _require_role(
            by, 'admin',
            "Only an administrator can cancel a quotation."
        )

        if self.is_paid:
            raise ValidationError(
                "A paid quotation cannot be cancelled."
            )

        if self.status in (self.CANCELLED, self.DECLINED, self.EXPIRED):
            raise ValidationError(
                "This quotation is already closed."
            )

        if self.is_extra and self.on_site:
            from jobs.models import Job

            if self.status == self.REPLACED:
                raise ValidationError("An earlier version cannot be cancelled.")
            if self.material_invoices.filter(status=Invoice.PAID).exists():
                raise ValidationError("A paid additional quotation cannot be cancelled.")
            if self.materials_confirmed_at or self.hold_resolved_at:
                raise ValidationError("This additional material decision is already resolved.")
            if self.extra_for.extra_costs.exclude(status=self.REPLACED).filter(pk__gt=self.pk).exists():
                raise ValidationError("Only the latest additional material quotation can be cancelled.")

            invoices = Invoice.objects.filter(
                material_quotation=self,
                invoice_type=Invoice.ADDITIONAL,
                status=Invoice.ISSUED,
            )

            for invoice in invoices:
                invoice.cancel(by)

            Job.objects.filter(
                service_request=self.request,
                handyman=self.handyman,
                status=Job.ON_HOLD,
                waiting_on__in=[
                    'quotation_review',
                    'quotation_correction',
                    'customer_decision',
                    'additional_payment',
                    'material_confirmation',
                ],
            ).update(
                waiting_on='admin_decision',
                hold_reason=(
                    'The additional material quotation was cancelled. '
                    'Administrator instructions are required before '
                    'work can resume.'
                ),
            )

        self.status = self.CANCELLED
        self.save()

    # ---- customer side ----
    def accept(self, by):
        self._respond(by, self.ACCEPTED)

    def decline(self, by):
        self._respond(by, self.DECLINED)

    def request_revision(self, by, note):
        if not (note or '').strip():
            raise ValidationError("Please explain what should change.")
        self._respond(by, self.REVISION_REQUESTED, note)

    @transaction.atomic
    def _respond(self, by, new_status, note=''):
        if self.is_final:
            raise ValidationError("The final material quotation is for your information: there is nothing to answer.")
        if self.status != self.SENT:
            raise ValidationError("Only a sent quotation can be answered.")
        if by != self.request.customer:
            raise ValidationError("Only the customer who made the request can respond.")
        if self.past_validity and new_status != self.DECLINED:
            raise ValidationError(f"This quotation was valid until {self.valid_until:%d/%m/%Y} and has expired.")
        # Claim it in one statement: the expiry command or a second click may have closed it since it was loaded
        claim = Quotation.objects.filter(pk=self.pk, status=self.SENT)
        if new_status != self.DECLINED:
            claim = claim.filter(models.Q(valid_until__isnull=True) | models.Q(valid_until__gte=timezone.localdate()))
        if not claim.update(status=new_status):
            raise ValidationError("This quotation is no longer waiting for an answer. Reload the page.")
        self.status = new_status
        if note:
            self.customer_note = note
        self.responded_at = timezone.now()
        self.save()

    # ---- paid / unpaid state and payment readiness ----
    @property
    def is_paid(self):
        if self.is_final:          # paid together with its Service Quotation, on the same invoice
            return self.based_on_id is not None and self.based_on.is_paid
        if self.is_extra:
            # A higher cost the customer declined, or that was withdrawn or replaced, is not a paid quotation,
            # even when the job it belonged to is paid
            if self.status != self.ACCEPTED:
                return False
            # Paid on its own invoice for the difference (extra materials). Requests from the earlier way have none:
            # their job invoice, issued after the receipts, billed it.
            invoice = (self.material_invoices.filter(invoice_type=Invoice.ADDITIONAL)
                       .exclude(status=Invoice.CANCELLED).first())
            if invoice is not None:
                return invoice.status == Invoice.PAID
            if self.on_site:
                return False
            return self.extra_for_id is not None and self.extra_for.is_paid
        return hasattr(self, 'payment')

    @property
    def payment_state(self):
        return 'paid' if self.is_paid else 'unpaid'

    @property
    def readiness_issue(self):
        """Why this quotation cannot be paid yet. Empty text means it is ready."""
        if self.status != self.ACCEPTED:
            return "The quotation has not been accepted."
        if self.request.status == 'cancelled':
            return "The request is cancelled."
        if self.is_paid:
            return "It has already been paid."
        return ""

    @property
    def ready_for_payment(self):
        return not self.readiness_issue


def processing_fee_percent():
    """The processing fee added to labour, in percent: from the admin Settings page
    (else PROCESSING_FEE_PERCENT in settings.py, default 15)."""
    from site_settings.values import current
    return current().processing_fee_percent


class QuotationLine(models.Model):
    """One line of a quotation: labour, a material item, or the processing fee."""

    LABOUR, MATERIAL, FEE = 'labour', 'material', 'fee'
    TYPE_CHOICES = [(LABOUR, 'Labour'), (MATERIAL, 'Material'), (FEE, 'Processing fee')]

    quotation = models.ForeignKey(Quotation, on_delete=models.CASCADE, related_name='lines')
    line_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    description = models.TextField()
    quantity = models.DecimalField(max_digits=8, decimal_places=2, default=1,
                                   validators=[MinValueValidator(Decimal('0.01'))])
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal('0'))])
    total = models.DecimalField(max_digits=10, decimal_places=2)          # quantity x unit price, in MUR
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ['position', 'id']

    def __str__(self):
        return f"{self.get_line_type_display()}: {self.description[:40]} - MUR {self.total}"


class CustomerMaterial(models.Model):
    """One item the customer must supply for the job, listed by the handyman on the Service Quotation. After
    approving the quotation the customer adds a photo as proof that they have it."""

    quotation = models.ForeignKey(Quotation, on_delete=models.CASCADE, related_name='customer_materials')
    description = models.CharField(max_length=200)
    quantity = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    position = models.PositiveSmallIntegerField(default=0)
    # Private: opened only through payments.views.customer_material_photo
    photo = models.ImageField(upload_to='customer_material_photos/%Y/%m/', blank=True)
    photo_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['position', 'id']

    def __str__(self):
        return f"{self.quantity} x {self.description}"


def request_payment_state(service_request):
    """'none', 'unpaid', 'partial' or 'paid', across all accepted quotations of a request."""
    # A higher material cost has no Payment of its own: its invoice (extra materials) is checked below
    accepted = (Quotation.objects.filter(request=service_request, status=Quotation.ACCEPTED)
                .exclude(quotation_type=Quotation.EXTRA))
    if not accepted.exists():
        return 'none'
    unpaid = accepted.filter(payment__isnull=True).exists()
    paid = accepted.filter(payment__isnull=False).exists()
    if unpaid:
        if paid:
            return 'partial'
        # Money is confirmed against the job invoice, but not the full total yet
        started = Invoice.objects.filter(request=service_request, invoice_type=Invoice.JOB, status=Invoice.ISSUED,
                                         payments__status=InvoicePayment.CLEARED).exists()
        return 'partial' if started else 'unpaid'
    # The difference of an approved higher material cost is paid on its own invoice, before the extra is bought
    if Invoice.objects.filter(request=service_request, invoice_type=Invoice.ADDITIONAL, status=Invoice.ISSUED).exists():
        return 'partial'
    return 'paid'


def request_fully_paid(service_request):
    return request_payment_state(service_request) == 'paid'


# ============================================================== payments
class Payment(models.Model):
    """The full offline payment, recorded by an administrator. No online gateway."""

    # Bank transfer is the only method (spec contract C4). Migration 0900 turned older 'cash' rows into bank transfers.
    METHOD_CHOICES = [('bank_transfer', 'Bank transfer')]

    # OneToOne means a second full payment for the same quotation is rejected
    quotation = models.OneToOneField(Quotation, on_delete=models.PROTECT, related_name='payment')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    date_received = models.DateField()
    method = models.CharField(max_length=15, choices=METHOD_CHOICES)
    reference = models.CharField(max_length=60, blank=True)               # optional
    recorded_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='payments_recorded')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Payment {self.pk} - MUR {self.amount}"

    def clean(self):
        errors = {}
        q = self.quotation if self.quotation_id else None
        if q is not None:
            if q.status != Quotation.ACCEPTED:
                errors['quotation'] = "Payment can only be recorded for an accepted quotation."
            elif q.request.status == 'cancelled':
                errors['quotation'] = "Payment cannot be recorded for a cancelled request."
            if self.amount is not None and self.amount != q.amount_due:
                errors['amount'] = "The amount must equal the full quotation total."
        if self.recorded_by_id and getattr(self.recorded_by, 'role', None) != 'admin':
            errors['recorded_by'] = "Only an administrator can record a payment."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()          # always apply the rules, including duplicates
        super().save(*args, **kwargs)


# ============================================================= materials
def material_review_limit():
    """Material requests above this many MUR are held for the administrator instead of going
    straight to the customer. Override with MATERIAL_REVIEW_LIMIT in settings.py."""
    return Decimal(str(getattr(settings, 'MATERIAL_REVIEW_LIMIT', '10000.00')))


class MaterialPurchaseRequest(models.Model):
    """The handyman asks to buy materials before buying them.

    send_to_customer() sends it straight to the customer as a material quotation (no processing
    fee: the fee is on labour only). An unusual request is held instead, and the administrator
    forwards it to the customer, asks for a revision, or rejects it (forward / request_revision / reject).
    Receipts can only be uploaded once the customer has accepted the material quotation."""

    SUBMITTED, FORWARDED, REJECTED, REVISION_REQUESTED = 'submitted', 'forwarded', 'rejected', 'revision_requested'

    STATUS_CHOICES = [
        (SUBMITTED, 'Submitted'), (FORWARDED, 'Forwarded to customer'),
        (REJECTED, 'Rejected'), (REVISION_REQUESTED, 'Revision requested'),
    ]

    request = models.ForeignKey('bookings.ServiceRequest', on_delete=models.PROTECT, related_name='material_requests')
    handyman = models.ForeignKey(User, on_delete=models.PROTECT, related_name='material_requests')
    items = models.TextField()                                              # what to buy
    estimated_cost = models.DecimalField(max_digits=10, decimal_places=2)   # MUR
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=SUBMITTED)
    admin_note = models.TextField(blank=True)
    quotation = models.OneToOneField(Quotation, null=True, blank=True, on_delete=models.SET_NULL, related_name='purchase_request')
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='material_requests_reviewed')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Service Quotation: when the handyman said every receipt is uploaded (then only replacements)
    receipts_done_at = models.DateTimeField(null=True, blank=True)
    no_materials_purchased = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Material request {self.pk}"

    @property
    def unreplaced_receipt_ids(self):
        """Identify outstanding rejections using the same chronological replacement rule.

        Each later upload satisfies the oldest outstanding rejection. Explicitly
        closed receipts never create a replacement requirement.
        """
        events = []
        for receipt in self.receipts.all():
            events.append((receipt.created_at, 0, receipt.pk))
            if receipt.status == MaterialReceipt.REJECTED and receipt.replacement_required:
                events.append((receipt.reviewed_at or receipt.created_at, 1, receipt.pk))
        needed = []
        for _, event, pk in sorted(events):
            if event == 1:
                needed.append(pk)
            elif needed:
                needed.pop(0)
        return set(needed)

    @property
    def replacements_needed(self):
        """Rejected receipts not yet replaced, including rejections before completion."""
        return len(self.unreplaced_receipt_ids) if self.receipts_done_at else 0

    @property
    def upload_issue(self):
        """Why a receipt cannot be uploaded now. Empty text means it can."""
        quotation = self.quotation
        if self.request.status == 'cancelled':
            return "This request has been cancelled. Receipts cannot be uploaded."
        if self.estimated_cost <= 0:
            return "There are no approved material expenses to record."
        if quotation is None or quotation.status != Quotation.ACCEPTED:
            return "Receipts can be uploaded only after the customer accepts the quotation."
        if getattr(quotation, 'final_material', None) is not None:
            return "The final material quotation has already been sent."
        unpaid = (self.request.invoices.filter(status=Invoice.ISSUED,
                                               invoice_type__in=[Invoice.JOB, Invoice.ADDITIONAL])
                  .order_by('invoice_type').first())
        if unpaid is not None:
            if unpaid.invoice_type == Invoice.ADDITIONAL:
                return "The customer has not paid the invoice for the extra materials yet. Buy them once the payment is confirmed."
            return "The customer has not paid the invoice yet. Buy the materials once the payment is confirmed."
        if self.receipts_done_at and not self.replacements_needed:
            return "You said every receipt is uploaded. You can only replace a rejected receipt."
        if quotation.extra_costs.filter(
            status__in=[
                Quotation.DRAFT,
                Quotation.SENT,
                Quotation.REVISION_REQUESTED,
                Quotation.REVISED,
                Quotation.HELD,
                Quotation.RETURNED,
            ]
        ).exists():
            return "The customer has not answered the additional material quotation. Buy nothing until they do."

        if quotation.extra_costs.filter(
            on_site=True,
            status=Quotation.ACCEPTED,
            supply_decision='pay',
        ).exclude(
            material_invoices__invoice_type=Invoice.ADDITIONAL,
            material_invoices__status=Invoice.PAID,
        ).exists():
            return "Wait until the additional material payment is confirmed."

        return ""

    def _check(self, by):
        _require_role(by, 'admin', "Only an administrator can review a purchase request.")
        if self.status != self.SUBMITTED:
            raise ValidationError("Only a submitted purchase request can be reviewed.")
        if self.quotation_id:
            raise ValidationError("This material request already has a quotation. Review the quotation revision instead.")

    def hold_reason(self):
        """Why this request must wait for the administrator. Empty text means it can go straight to the customer."""
        limit = material_review_limit()
        if self.estimated_cost is not None and self.estimated_cost > limit:
            return f"Above MUR {limit:,.2f}, so the administrator checks it first."
        if Quotation.objects.filter(request=self.request, quotation_type=Quotation.MATERIAL,
                                    status__in=['draft', 'sent', 'revision_requested', 'revised', 'accepted']).exists():
            return "This request already has a material quotation, so the administrator handles the extra materials."
        return ""

    def send_to_customer(self):
        """Called after the handyman submits or revises the request.
        Returns the material quotation sent to the customer, or None when the request is held for the administrator."""
        if self.status != self.SUBMITTED:
            raise ValidationError("Only a submitted purchase request can be sent.")
        if self.hold_reason():
            return None
        quotation = Quotation(request=self.request, quotation_type=Quotation.MATERIAL, work_description=self.items,
                              total_amount=self.estimated_cost, created_by=self.handyman)
        with transaction.atomic():
            quotation.full_clean()
            quotation.save()
            quotation.send()
            self.quotation, self.status = quotation, self.FORWARDED
            self.reviewed_at = timezone.now()
            self.save()
        return quotation

    def forward(self, by, total=None):
        """Create and send a material quotation to the customer."""
        self._check(by)
        quotation = Quotation(request=self.request, quotation_type=Quotation.MATERIAL, work_description=self.items,
                              total_amount=total or self.estimated_cost, created_by=by)
        with transaction.atomic():
            quotation.full_clean()
            quotation.save()
            quotation.send()
            self.quotation, self.status = quotation, self.FORWARDED
            self.reviewed_by, self.reviewed_at = by, timezone.now()
            self.save()
        return quotation

    def reject(self, by, note):
        self._check(by)
        if not (note or '').strip():
            raise ValidationError("Please give a reason.")
        self.status, self.admin_note = self.REJECTED, note
        self.reviewed_by, self.reviewed_at = by, timezone.now()
        self.save()

    def request_revision(self, by, note):
        _require_role(by, 'admin', "Only an administrator can review a purchase request.")
        is_unquoted_request = self.status == self.SUBMITTED and not self.quotation_id
        is_customer_revision = (self.status == self.FORWARDED and self.quotation_id
                                and self.quotation.status == Quotation.REVISION_REQUESTED)
        if not (is_unquoted_request or is_customer_revision):
            raise ValidationError("Only a submitted request or a customer-requested quotation revision can be sent back.")
        if not (note or '').strip():
            raise ValidationError("Please give the handyman a revision note.")
        self.status, self.admin_note = self.REVISION_REQUESTED, note.strip()
        self.reviewed_by, self.reviewed_at = by, timezone.now()
        self.save()

    def resubmit(self, by, items, estimated_cost):
        if by != self.handyman:
            raise ValidationError("Only the handyman who made this request can revise it.")
        if self.status != self.REVISION_REQUESTED:
            raise ValidationError("Only a material request with a revision request can be resubmitted.")
        self.items, self.estimated_cost = items, estimated_cost
        self.status = self.SUBMITTED
        self.save()
    def complete_revision(self, by):
        _require_role(by, 'admin', "Only an administrator can review a purchase request.")
        if self.status != self.SUBMITTED or not self.quotation_id:
            raise ValidationError("Only a resubmitted material request can complete its revision.")
        self.status = self.FORWARDED
        self.reviewed_by, self.reviewed_at = by, timezone.now()
        self.save()

class MaterialReceipt(models.Model):
    """A receipt for materials the handyman bought, reviewed by the administrator."""

    SUBMITTED, APPROVED, REJECTED = 'submitted', 'approved', 'rejected'
    STATUS_CHOICES = [(SUBMITTED, 'Submitted'), (APPROVED, 'Approved'), (REJECTED, 'Rejected')]

    purchase_request = models.ForeignKey(MaterialPurchaseRequest, on_delete=models.PROTECT, related_name='receipts')
    uploaded_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='material_receipts')
    image = models.ImageField(upload_to='receipts/materials/')
    amount_spent = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=SUBMITTED)
    admin_note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='receipts_reviewed')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    replacement_required = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Receipt {self.pk} - MUR {self.amount_spent}"

    def clean(self):
        if self.purchase_request_id and self._state.adding:
            quotation = self.purchase_request.quotation
            if quotation is None or quotation.status != Quotation.ACCEPTED:
                raise ValidationError("Receipts can be uploaded only after the customer accepts the material quotation.")
            if quotation.is_service and self.purchase_request.upload_issue:
                raise ValidationError(self.purchase_request.upload_issue)

    def _review(self, by, new_status, note=''):
        _require_role(by, 'admin', "Only an administrator can review a receipt.")
        if self.status != self.SUBMITTED:
            raise ValidationError("Only a submitted receipt can be reviewed.")
        if new_status == self.REJECTED and not note.strip():
            raise ValidationError("Please give a reason.")
        self.status, self.admin_note = new_status, note
        self.reviewed_by, self.reviewed_at = by, timezone.now()
        self.save()

    def approve(self, by):
        self._review(by, self.APPROVED)

    def reject(self, by, note):
        self._review(by, self.REJECTED, note)

    def close_without_replacement(self, by, note):
        """Keep a rejected receipt excluded from payment, without requiring another upload."""
        _require_role(by, 'admin', "Only an administrator can close a rejected receipt.")
        note = (note or '').strip()
        if not note:
            raise ValidationError("Explain why a replacement receipt is not needed.")
        with transaction.atomic():
            receipt = type(self).objects.select_for_update().get(pk=self.pk)
            if receipt.status != self.REJECTED or not receipt.replacement_required:
                raise ValidationError("Only an unresolved rejected receipt can be closed.")
            purchase = receipt.purchase_request
            quotation = purchase.quotation
            if quotation is None or not quotation.is_service:
                raise ValidationError("This action is only for Service Quotation receipts.")
            if getattr(quotation, 'final_material', None) is not None:
                raise ValidationError("The final material quotation has already been sent.")
            if receipt.pk not in purchase.unreplaced_receipt_ids:
                raise ValidationError("This rejected receipt has already been replaced.")
            if not purchase.receipts.filter(status=self.APPROVED).exists():
                raise ValidationError("At least one approved receipt is required before closing a rejected receipt without replacement.")
            receipt.replacement_required = False
            receipt.admin_note = (receipt.admin_note + "\n" if receipt.admin_note else '') + (
                f"No replacement required ({by.get_username()}, {timezone.localdate():%d/%m/%Y}): {note}"
            )
            receipt.save(update_fields=['replacement_required', 'admin_note'])
            self.refresh_from_db()


# ================================================= invoices, receipts, numbering
# An Invoice sits on top of the quotations. It does not replace them:
#   * a JOB invoice bundles the accepted labour quotation and the accepted material quotation
#   * an INSPECTION invoice is the fixed fee for a visit before a job can be priced
# An invoice can be paid in several bank transfers. The administrator confirms each transfer on its own
# (InvoicePayment) and every confirmed transfer gets its own Receipt. Invoice.confirmed_total and
# Invoice.balance are the only place the amounts are worked out, so the invoice page, Payment History
# and the scheduling pages always agree.
# When the LAST transfer brings the balance to zero, one Payment row is also written for each
# quotation, so Quotation.is_paid, request_payment_state() and bookings.Appointment.clean()
# keep working exactly as before. Those rows are written once, so nothing is counted twice.

def inspection_fee():
    """The fixed inspection fee in MUR: from the admin Settings page (else INSPECTION_FEE, default 500)."""
    from site_settings.values import current
    return current().inspection_fee


def default_payment_instructions():
    """Bank name and account number from the admin Settings page (else PAYMENT_BANK_NAME and
    PAYMENT_ACCOUNT_NUMBER in settings.py, else placeholders)."""
    from site_settings.values import current
    site = current()
    bank, account = site.bank_name, site.account_number
    return (f"Pay by bank transfer to {bank}, account {account}, "
            "using the invoice number as the reference.")


def default_due_date():
    return timezone.localdate() + timedelta(days=5)


def invoice_quotations(service_request):
    """(labour, material) quotations to bill for a request. material may be None.
    A Service Quotation holds labour, fee and materials together, so it is returned as `labour`, with its
    final material quotation (the actual material cost) as `material` once the system has sent it."""
    quotations = service_request.quotations
    service = (quotations.filter(quotation_type=Quotation.SERVICE)
               .exclude(status__in=[Quotation.CANCELLED, Quotation.REPLACED]).order_by('-created_at').first())
    if service is not None:
        if service.status != Quotation.ACCEPTED:
            return None, None
        return service, getattr(service, 'final_material', None)
    labour = quotations.filter(quotation_type=Quotation.LABOUR, status=Quotation.ACCEPTED).order_by('-created_at').first()
    material = (quotations.filter(quotation_type=Quotation.MATERIAL)
                .exclude(status__in=[Quotation.CANCELLED, Quotation.DECLINED]).order_by('-created_at').first())
    return labour, material


def invoice_amounts(labour, material):
    """(labour part, materials) in MUR for a job invoice. Service Quotation: labour + fee, and the materials as
    quoted (spec 3.1). Only a request that already has its final material quotation (invoiced the earlier way)
    is billed the actual cost."""
    if labour is None:
        return Decimal('0'), Decimal('0')
    if labour.is_service:
        # Billed when the customer approves: the materials as quoted. Once the final material quotation exists
        # (older requests, invoiced after the receipts) the actual cost is billed instead.
        return labour.labour_amount + labour.fee_amount, (material.total_amount if material else labour.materials_amount)
    return labour.total_amount, (material.total_amount if material else Decimal('0'))


class DocumentCounter(models.Model):
    """Last number used per prefix and year, so INV-2026-0001, INV-2026-0002, ... never repeat."""

    prefix = models.CharField(max_length=8)
    year = models.PositiveIntegerField()
    last = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['prefix', 'year'], name='one_counter_per_prefix_and_year')]

    def __str__(self):
        return f"{self.prefix}-{self.year}: {self.last}"

    @classmethod
    def next_number(cls, prefix):
        year = timezone.localdate().year
        with transaction.atomic():
            counter, _ = cls.objects.get_or_create(prefix=prefix, year=year)
            cls.objects.filter(pk=counter.pk).update(last=F('last') + 1)   # atomic in the database
            counter.refresh_from_db()
        return f"{prefix}-{year}-{counter.last:04d}"


class Invoice(models.Model):
    """What the customer has to pay: a job invoice (INV) or an inspection fee (INS)."""

    JOB, INSPECTION, SUBSCRIPTION, ADDITIONAL = 'job', 'inspection', 'subscription', 'additional'
    TYPE_CHOICES = [(JOB, 'Job invoice'), (INSPECTION, 'Inspection fee'), (SUBSCRIPTION, 'Handyman subscription'),
                    (ADDITIONAL, 'Extra materials')]
    PREFIXES = {JOB: 'INV', INSPECTION: 'INS', SUBSCRIPTION: 'SUB', ADDITIONAL: 'ADD'}
    ISSUED, PAID, CANCELLED = 'issued', 'paid', 'cancelled'
    STATUS_CHOICES = [(ISSUED, 'Awaiting payment'), (PAID, 'Paid'), (CANCELLED, 'Cancelled')]

    number = models.CharField(max_length=20, unique=True, editable=False)
    invoice_type = models.CharField(max_length=12, choices=TYPE_CHOICES, default=JOB)
    # Job and inspection invoices belong to a service request. Subscription invoices belong to a subscription.
    request = models.ForeignKey('bookings.ServiceRequest', null=True, blank=True, on_delete=models.PROTECT, related_name='invoices')
    subscription = models.ForeignKey('payments.HandymanSubscription', null=True, blank=True, on_delete=models.PROTECT, related_name='invoices')
    subscription_plan = models.CharField(max_length=30, blank=True)    # the plan's code (payments/plans.py)
    plan_name = models.CharField(max_length=40, blank=True)            # the plan's name and length when this was issued:
    plan_months = models.PositiveSmallIntegerField(null=True, blank=True)    # a later edit of the plan changes nothing here
    period_start = models.DateField(null=True, blank=True)     # subscription: first and last day this payment covers
    period_end = models.DateField(null=True, blank=True)
    labour_quotation = models.ForeignKey(Quotation, null=True, blank=True, on_delete=models.PROTECT, related_name='labour_invoices')
    material_quotation = models.ForeignKey(Quotation, null=True, blank=True, on_delete=models.PROTECT, related_name='material_invoices')
    # Amounts are copied when the invoice is issued, so later edits cannot change a sent invoice
    labour_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)    # MUR
    materials_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)
    reason = models.TextField(blank=True)                    # inspection invoices: why a visit is needed
    payment_instructions = models.TextField(blank=True)
    due_date = models.DateField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=ISSUED)
    issued_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT, related_name='invoices_issued')   # empty = issued by the system
    issued_at = models.DateTimeField(auto_now_add=True)
    # A cancelled invoice whose money moved to the invoice of a new handyman's price (payments/new_price.py)
    replaced_by = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='replaces')

    class Meta:
        ordering = ['-issued_at']
        constraints = [
            models.UniqueConstraint(
                fields=['request', 'invoice_type'],
                condition=Q(
                    status__in=['issued', 'paid']
                ) & ~Q(invoice_type='additional'),
                name='one_live_invoice_per_request_and_type',
            ),
            models.UniqueConstraint(
                fields=['material_quotation'],
                condition=Q(
                    invoice_type='additional',
                    status__in=['issued', 'paid']
                ),
                name='one_live_invoice_per_extra_quotation',
            ),
            models.UniqueConstraint(
                fields=['subscription'],
                condition=Q(
                    invoice_type='subscription',
                    status='issued'
                ),
                name='one_open_invoice_per_subscription',
            ),
        ]

    def __str__(self):
        return f"{self.number} - MUR {self.total_amount}"

    @property
    def is_inspection(self):
        return self.invoice_type == self.INSPECTION

    @property
    def is_subscription(self):
        return self.invoice_type == self.SUBSCRIPTION

    @property
    def plan_label(self):
        """The plan's name as it was when this subscription invoice was issued."""
        return self.plan_name or self.subscription_plan.replace('-', ' ').capitalize() or 'Handyman'

    @property
    def is_additional(self):
        """The invoice for a higher material cost the customer approved (spec 5.5a, 5.12)."""
        return self.invoice_type == self.ADDITIONAL

    @property
    def is_overdue(self):
        return self.status == self.ISSUED and self.due_date < timezone.localdate() and not self.nothing_due

    @property
    def nothing_due(self):
        """Not paid in full, but no money is asked for: the job was cancelled, a refund was recorded, or a new handyman
        still has to send his price. The customer's pages, the administrator's pages and the PDF all follow this: no
        balance, no deadline and no bank details (the words for it are in payments/invoice_display.py)."""
        return self.status == self.ISSUED and (self.request_cancelled or self.closed_by_refund or self.on_pause)

    @property
    def on_pause(self):
        """The handyman left a job that is partly paid: nothing is due until the next one sends his own price, which
        gets a new invoice (payments/new_price.py)."""
        if (self.status != self.ISSUED or self.invoice_type not in (self.JOB, self.ADDITIONAL)
                or self.request_id is None or self.request_cancelled):
            return False
        if self.labour_quotation_id and self.labour_quotation.status == Quotation.CANCELLED:
            return True
        offers = set(self.request.handyman_responses.values_list('status', flat=True))
        return 'ended' in offers and 'accepted' not in offers

    @property
    def request_cancelled(self):
        """The job was cancelled after part of this was paid or reported: nothing more is owed, and the
        administrator handles the money already received (bookings/cancellation.py)."""
        return self.status == self.ISSUED and self.request_id is not None and self.request.status == 'cancelled'

    @property
    def processing_fee(self):
        """The processing fee included in labour_amount (0 when there is none)."""
        quotation = self.labour_quotation
        if self.invoice_type != self.JOB or quotation is None:
            return Decimal('0')
        fee = quotation.fee_amount or Decimal('0')
        return fee if 0 < fee < self.labour_amount else Decimal('0')

    @property
    def labour_without_fee(self):
        return self.labour_amount - self.processing_fee
    
    @property
    def handyman(self):
        """The handyman who accepted the request (or who owns the subscription), if any."""
        if self.is_subscription:
            return self.subscription.handyman
        from bookings.models import ServiceRequestAssignment      # local import avoids a circular import
        # On a cancelled request nobody is "accepted" any more: show the one who had the job
        wanted = ['accepted', 'ended'] if self.request.status == 'cancelled' else ['accepted']
        assignment = (ServiceRequestAssignment.objects.filter(service_request=self.request, status__in=wanted)
                      .select_related('handyman').order_by('status', '-sent_at').first())
        return assignment.handyman if assignment else None

    # ---- issuing ----
    @classmethod
    def _create(cls, by, service_request, invoice_type, due_date, **fields):
        if by is not None:          # None = the system issues it by itself (see issue_job_if_ready)
            _require_role(by, 'admin', "Only an administrator can issue an invoice.")
        if service_request.status == 'cancelled':
            raise ValidationError("The request is cancelled.")
        if due_date < timezone.localdate():
            raise ValidationError("The payment deadline cannot be in the past.")
        existing = cls.objects.filter(
            request=service_request,
            invoice_type=invoice_type,
            status__in=[cls.ISSUED, cls.PAID],
        )

        if invoice_type == cls.ADDITIONAL:
            extra = fields.get('material_quotation')
            if extra is None:
                raise ValidationError(
                    "An additional invoice requires a material quotation."
                )
            existing = existing.filter(material_quotation=extra)

        if existing.exists():
            raise ValidationError(
                "An invoice of this type already exists for this quotation or request."
            )
        with transaction.atomic():
            invoice = cls(request=service_request, invoice_type=invoice_type, due_date=due_date, issued_by=by, **fields)
            invoice.number = DocumentCounter.next_number(cls.PREFIXES[invoice_type])
            invoice.save()
        return invoice

    @classmethod
    def issue_job(cls, by, service_request, due_date, payment_instructions=''):
        """Bill the accepted labour quotation plus the accepted material quotation (if there is one)."""
        labour, material = invoice_quotations(service_request)
        if labour is None:
            raise ValidationError("The labour quotation has not been accepted by the customer.")
        if material is not None and not material.is_final and material.status != Quotation.ACCEPTED:
            raise ValidationError("The material quotation has not been accepted by the customer yet.")
        for quotation in (labour, material):
            if quotation is not None and quotation.is_paid:
                raise ValidationError("A quotation on this request has already been paid.")
        labour_part, materials = invoice_amounts(labour, material)   # Service: materials at the actual cost
        return cls._create(
            by, service_request, cls.JOB, due_date,
            labour_quotation=labour, material_quotation=material,
            labour_amount=labour_part, materials_amount=materials,
            total_amount=labour_part + materials,
            payment_instructions=payment_instructions or default_payment_instructions(),
        )

    @classmethod
    def issue_job_if_ready(cls, service_request):
        """Issue the job invoice by itself as soon as the customer has approved the Service Quotation (spec 3.1).
        It bills everything quoted: labour, the processing fee and the materials as quoted. Returns the new
        invoice, or None when there is nothing to issue (not approved, an older labour or material quotation,
        already invoiced, cancelled or paid).

        The older labour and material quotations stay with the administrator, who decides when to bill them.
        issued_by stays empty, which means the system issued it."""
        labour, _ = invoice_quotations(service_request)
        if labour is None or not labour.is_service:
            return None
        try:
            return cls.issue_job(None, service_request, default_due_date())
        except ValidationError:
            return None
        except IntegrityError:
            return None             # two requests at the same moment: the other one issued it

    @classmethod
    def issue_additional(cls, by, extra, due_date):
        """Bill the difference of a higher material cost the customer approved (spec 5.5a, 5.12). The handyman
        buys the extra materials only once this invoice is paid. extra.total_amount is the difference."""
        if not extra.is_extra or extra.status != Quotation.ACCEPTED:
            raise ValidationError("The customer has not approved this higher material cost.")
        return cls._create(
            by, extra.request, cls.ADDITIONAL, due_date,
            labour_quotation=extra.extra_for, material_quotation=extra,
            labour_amount=Decimal('0'), materials_amount=extra.total_amount, total_amount=extra.total_amount,
            reason=extra.handyman_note, payment_instructions=default_payment_instructions(),
        )

    @classmethod
    def issue_additional_if_ready(cls, extra):
        """issue_additional by the system, right after the customer approves. None when nothing was issued."""
        try:
            return cls.issue_additional(None, extra, default_due_date())
        except (ValidationError, IntegrityError):
            return None

    @classmethod
    def issue_inspection(cls, by, service_request, due_date, reason, fee=None):
        """Bill the inspection fee for a visit before the job can be priced: the fee the customer agreed to, else
        the one in Settings."""
        if not (reason or '').strip():
            raise ValidationError("Please give the reason for the inspection.")
        fee = inspection_fee() if fee is None else fee
        return cls._create(
            by, service_request, cls.INSPECTION, due_date,
            total_amount=fee, reason=reason, payment_instructions=default_payment_instructions(),
        )

    # ---- what has been paid: the one place every page reads ----
    @property
    def cleared_payments(self):
        """Confirmed transfers, oldest first."""
        return self.payments.filter(status=InvoicePayment.CLEARED).order_by('date_received', 'pk')

    @property
    def pending_payments(self):
        """Transfers the customer reported that no administrator has confirmed yet."""
        return self.payments.filter(status=InvoicePayment.PENDING).order_by('created_at', 'pk')

    @property
    def confirmed_total(self):
        return self.payments.filter(status=InvoicePayment.CLEARED).aggregate(total=Sum('amount'))['total'] or Decimal('0')

    @property
    def balance(self):
        """What the customer still owes: invoice total minus confirmed transfers."""
        return max(self.total_amount - self.confirmed_total, Decimal('0'))

    @property
    def refunded_total(self):
        """Money already refunded or credited on this invoice (cancelled ones do not count)."""
        return (self.refunds.exclude(status=Refund.CANCELLED).aggregate(total=Sum('amount'))['total']
                or Decimal('0'))

    @property
    def refundable(self):
        """Confirmed money that has not been refunded or credited yet. The balance and the receipts do not
        change when a refund is recorded: a refund is a separate record against the original payment."""
        return max(self.confirmed_total - self.refunded_total, Decimal('0'))

    @property
    def payment_state(self):
        """'unpaid', 'partial', 'paid' or 'cancelled'."""
        if self.status == self.PAID:
            return 'paid'
        if self.status == self.CANCELLED:
            return 'cancelled'
        return 'partial' if self.confirmed_total > 0 else 'unpaid'

    @property
    def status_label(self):
        state = self.payment_state
        if state == 'paid':
            return 'Paid'
        if state == 'cancelled':
            return f'Replaced by {self.replaced_by.number}' if self.replaced_by_id else 'Cancelled'
        if self.request_cancelled:
            return 'Job cancelled'
        if self.on_pause:
            return 'Waiting for the new price'
        if self.is_overdue:
            return 'Overdue'
        return 'Partly paid' if state == 'partial' else 'Awaiting payment'

    # Older code asked for "the" payment and "the" receipt of an invoice. These keep it working: they
    # return the latest one, or raise AttributeError (so hasattr() and templates treat it as missing).
    @property
    def invoice_payment(self):
        payment = self.payments.order_by('-created_at', '-pk').first()
        if payment is None:
            raise AttributeError('This invoice has no payment yet.')
        return payment

    @property
    def receipt(self):
        receipt = self.receipts.order_by('-issued_at', '-pk').first()
        if receipt is None:
            raise AttributeError('This invoice has no receipt yet.')
        return receipt

    # ---- payment ----
    def confirm_payment(self, by, *, amount, date_received, reference, token=None, submission=None):
        """Confirm ONE bank transfer and issue its receipt. Returns (payment, created).

        * Only the amount actually received is recorded, so a part payment is fine for a job invoice.
        * The same `token` (one per page load) can only ever create one payment: a refresh or a double
          click returns the payment that already exists with created=False.
        * The same bank reference cannot be confirmed twice on one invoice. Two real transfers of the
          same amount have different bank references, so they can both be recorded.
        * `submission` is a transfer the customer reported (pending). It is confirmed instead of
          creating a second row.
        """
        _require_role(by, 'admin', "Only an administrator can confirm a payment.")
        if token:
            earlier = InvoicePayment.objects.filter(token=token).first()
            if earlier is not None:
                if earlier.invoice_id != self.pk:
                    raise ValidationError("This confirmation belongs to another invoice.")
                return earlier, False
        try:
            with transaction.atomic():          # the payment and its receipt are saved together or not at all
                invoice = Invoice.objects.select_for_update().get(pk=self.pk)
                payment = invoice._confirm(by, amount, date_received, (reference or '').strip(), token, submission)
        except IntegrityError:
            earlier = InvoicePayment.objects.filter(token=token).first() if token else None
            if earlier is not None:
                return earlier, False           # two clicks at the same moment: the other one won
            raise ValidationError("A payment with this bank reference is already confirmed for this invoice.")
        self.refresh_from_db()
        return payment, True

    REFUND_CLOSED_MESSAGE = ("A refund was recorded on this invoice, so it takes no more payments. If the payment "
                             "should count, cancel the refund first; if it was already completed, return the money "
                             "to the customer.")
    JOB_CANCELLED_MESSAGE = ("This job was cancelled, so nothing is owed. Only a transfer the customer reported can "
                             "still be confirmed, so that it can be refunded.")

    @property
    def closed_by_refund(self):
        """Not paid in full, but a refund was recorded: money is going back, so no more payments are taken."""
        return self.status == self.ISSUED and self.refunds.exclude(status=Refund.CANCELLED).exists()

    @property
    def refuses_payments(self):
        """Nothing can be confirmed on it. On a cancelled job a transfer the customer reported still has to be checked:
        the administrator confirms that one, so that it can be refunded, or closes it (bookings/cancellation.py)."""
        if self.request_cancelled:
            return not self.pending_payments.exists()
        return self.closed_by_refund

    @property
    def refusal(self):
        """Why refuses_payments, for the administrator."""
        return self.JOB_CANCELLED_MESSAGE if self.request_cancelled else self.REFUND_CLOSED_MESSAGE

    def _confirm(self, by, amount, date_received, reference, token, submission):
        if self.status != self.ISSUED:
            raise ValidationError("A payment can only be confirmed for an invoice that is awaiting payment.")
        # On a cancelled job only the reported transfer itself, never another payment while it waits
        if self.refuses_payments or self.request_cancelled and submission is None:
            raise ValidationError(self.refusal)
        if amount is None or amount <= 0:
            raise ValidationError("The amount must be greater than zero.")
        if amount.as_tuple().exponent < -2:
            raise ValidationError("The amount can have at most two decimal places.")
        if date_received is None or date_received > timezone.localdate():
            raise ValidationError("The transfer date cannot be in the future.")
        if not reference:
            raise ValidationError("Enter the bank transfer reference.")
        if self.payments.filter(status=InvoicePayment.CLEARED, reference__iexact=reference).exists():
            raise ValidationError("A payment with this bank reference is already confirmed for this invoice.")
        remaining = self.balance
        if amount > remaining:
            raise ValidationError(
                f"The amount is more than the remaining balance of MUR {remaining:,.2f}. "
                "Confirm only what this invoice needs; any excess has to be handled as a refund or credit.")
        if self.invoice_type != self.JOB and amount != remaining:
            raise ValidationError(f"This invoice must be paid in one transfer of MUR {remaining:,.2f}.")
        if submission is not None:
            if submission.invoice_id != self.pk or submission.status != InvoicePayment.PENDING:
                raise ValidationError("That reported transfer cannot be confirmed.")
            payment = submission
        else:
            payment = InvoicePayment(invoice=self)
        payment.amount, payment.date_received, payment.reference = amount, date_received, reference
        payment.method, payment.received = BANK_TRANSFER, True
        payment.status, payment.recorded_by = InvoicePayment.CLEARED, by
        payment.cleared_at, payment.token = timezone.now(), token
        payment.save()
        balance_after = remaining - amount
        # The receipt keeps the position on the day it was issued, even after later transfers
        Receipt.objects.create(invoice=self, payment=payment, number=DocumentCounter.next_number('RCT'),
                               amount=amount, balance_after=balance_after)
        if balance_after == 0:
            self._mark_paid(by, payment)
        return payment

    def record_payment(self, by, *, amount, date_received, method=BANK_TRANSFER, reference='', received=True, clear=False):
        """The old entry point, kept so older callers keep working. Use confirm_payment for new code.
        Whatever `method` is passed, the payment is a bank transfer. Without clear=True the transfer is only
        saved as 'Awaiting verification' and the balance does not change."""
        reference = reference or f"{self.number}-{self.payments.count() + 1}"
        if clear and received:
            return self.confirm_payment(by, amount=amount, date_received=date_received, reference=reference)[0]
        _require_role(by, 'admin', "Only an administrator can record a payment.")
        if self.status != self.ISSUED:
            raise ValidationError("A payment can only be recorded for an invoice that is awaiting payment.")
        if self.closed_by_refund or self.request_cancelled:
            raise ValidationError(self.refusal)
        return InvoicePayment.objects.create(invoice=self, amount=amount, date_received=date_received,
                                             method=BANK_TRANSFER, reference=reference, status=InvoicePayment.PENDING)

    def _mark_paid(self, by, payment):
        # On a cancelled request the money is only confirmed so it can be refunded: the quotation is not "paid"
        # or the handyman was replaced (on_pause) and the money counts towards the next one's price
        if self.invoice_type == self.JOB and not self.request_cancelled and not self.on_pause:
            # Keep the existing payment ledger in step: one Payment per quotation, written once, when
            # the invoice is paid in full
            for quotation in (self.labour_quotation, self.material_quotation):
                if quotation is None or quotation.is_final:
                    continue
                if quotation.is_paid:
                    raise ValidationError("A quotation on this invoice has already been paid.")
                Payment(
                    quotation=quotation,
                    amount=quotation.amount_due,
                    date_received=payment.date_received,
                    method=payment.method,
                    reference=payment.reference,
                    recorded_by=by,
                ).save()

        if self.invoice_type == self.SUBSCRIPTION:
            # Paying extends the handyman's listing: the receipt shows the period that is now covered
            self.period_start, self.period_end = self.subscription.activate_after_payment(
                self.subscription_plan or None, self.plan_months)
            self.save(update_fields=['period_start', 'period_end'])

        self.status = self.PAID
        self.save(update_fields=['status'])

        # A transfer the customer reported but nobody confirmed is not needed once the invoice is paid in full
        self.payments.filter(
            status=InvoicePayment.PENDING
        ).update(
            status=InvoicePayment.CLOSED
        )

        if self.invoice_type == self.ADDITIONAL:
            extra = self.material_quotation

            if (
                extra is not None
                and extra.on_site
                and extra.supply_decision == 'pay'
                and extra.status == Quotation.ACCEPTED
            ):
                from jobs.models import Job

                # Reopen receipt uploads for the newly paid materials.
                # Existing receipts are preserved.
                MaterialPurchaseRequest.objects.filter(
                    quotation=extra.extra_for,
                    handyman=extra.handyman,
                ).update(
                    receipts_done_at=None,
                    no_materials_purchased=False,
                )

                other_unpaid = Invoice.objects.filter(
                    request_id=self.request_id,
                    invoice_type=self.ADDITIONAL,
                    status=self.ISSUED,
                ).exists()

                if not other_unpaid:
                    Job.objects.filter(
                        service_request_id=self.request_id,
                        handyman=extra.handyman,
                        status=Job.ON_HOLD,
                        waiting_on='additional_payment',
                    ).update(
                        status=Job.IN_PROGRESS,
                        hold_reason='',
                        waiting_on='',
                    )

    def record_refund(self, by, *, amount, kind, reason, note='', payment=None):
        """Record a refund (money sent back) or a credit (kept for the customer's next payment), against this
        invoice and, when given, against the confirmed transfer it comes from. Returns the Refund.

        * Only confirmed money can be refunded, and never more than is left after earlier refunds.
        * With `payment`, the refunds of that one transfer cannot add up to more than the transfer.
        * It starts as 'being processed'. The administrator completes it when the money has been sent."""
        _require_role(by, 'admin', "Only an administrator can record a refund or credit.")
        if self.is_subscription or self.request_id is None:
            raise ValidationError("Refunds and credits are only for job and inspection invoices, not subscriptions.")
        if amount is None or amount <= 0:
            raise ValidationError("The amount must be greater than zero.")
        if amount.as_tuple().exponent < -2:
            raise ValidationError("The amount can have at most two decimal places.")
        if kind not in dict(Refund.KIND_CHOICES) or reason not in dict(Refund.REASON_CHOICES):
            raise ValidationError("Choose a valid type and reason.")
        with transaction.atomic():
            invoice = Invoice.objects.select_for_update().get(pk=self.pk)
            available = invoice.refundable
            if available <= 0:
                raise ValidationError("No confirmed money is left on this invoice to refund or credit.")
            if amount > available:
                raise ValidationError(f"The amount is more than the MUR {available:,.2f} that can still be "
                                      "refunded or credited on this invoice.")
            if payment is not None:
                if payment.invoice_id != invoice.pk or payment.status != InvoicePayment.CLEARED:
                    raise ValidationError("Choose a confirmed transfer of this invoice.")
                taken = (payment.refunds.exclude(status=Refund.CANCELLED).aggregate(total=Sum('amount'))['total']
                         or Decimal('0'))
                if amount > payment.amount - taken:
                    raise ValidationError(f"The amount is more than the MUR {payment.amount - taken:,.2f} left "
                                          "on that transfer.")
            return Refund.objects.create(invoice=invoice, payment=payment, kind=kind, reason=reason,
                                         amount=amount, note=(note or '').strip(), created_by=by)

    def _close_report(self, payment, result):
        payment.status = InvoicePayment.CLOSED
        payment.save(update_fields=['status'])
        if payment.submitted_by_id:
            from notifications.services import notify_user          # local import avoids a circular import
            notify_user(payment.submitted_by, 'other', f'Transfer for {self.number} closed',
                        f'The transfer of MUR {payment.amount:,.2f} you reported for invoice {self.number} '
                        f'did not arrive, {result}. Contact us if you did pay.')

    @transaction.atomic
    def close_report(self, by, payment):
        """The administrator checked the bank and one reported transfer never arrived. The invoice stays as it is
        (use cancel() to cancel an unpaid one)."""
        _require_role(by, 'admin', "Only an administrator can close a reported transfer.")
        type(self).objects.select_for_update().get(pk=self.pk)
        payment.refresh_from_db()
        if payment.invoice_id != self.pk or payment.status != InvoicePayment.PENDING:
            raise ValidationError("This transfer is not waiting to be checked any more.")
        self._close_report(payment, 'so it was closed')

    @transaction.atomic
    def cancel(self, by, no_money_received=False):
        """no_money_received: the administrator checked the bank and the transfers reported on this invoice never
        arrived. They are then closed, and whoever reported them is told. Without it, a reported transfer blocks
        the cancellation, so it is never left unanswered on a cancelled invoice."""
        _require_role(
            by, 'admin',
            "Only an administrator can cancel an invoice."
        )
        locked = type(self).objects.select_for_update().get(pk=self.pk)     # a payment recorded at this moment
        self.status = locked.status

        if self.status != self.ISSUED:
            raise ValidationError(
                "Only an invoice that is awaiting payment "
                "can be cancelled."
            )

        if self.cleared_payments.exists():
            raise ValidationError(
                "Money has already been confirmed on this invoice, "
                "so it cannot be cancelled. Handle the paid amount "
                "as a refund or credit first."
            )

        reported = list(self.pending_payments)
        if reported and not no_money_received:
            raise ValidationError(
                f"A transfer of MUR {reported[0].amount:,.2f} was reported on this invoice and is not checked yet. "
                "Check the bank first. If the money arrived, record the payment and refund it. If it did not, "
                "tick \"No money arrived\" and cancel again."
            )
        for payment in reported:
            self._close_report(payment, 'so it was closed and the invoice was cancelled')

        self.status = self.CANCELLED
        self.save(update_fields=['status'])

        extra = self.material_quotation

        if (
            self.invoice_type == self.ADDITIONAL
            and extra is not None
            and extra.is_extra
            and extra.on_site
        ):
            from jobs.models import Job

            extra.status = Quotation.CANCELLED
            extra.save(update_fields=['status'])

            Job.objects.filter(
                service_request=extra.request,
                handyman=extra.handyman,
                status=Job.ON_HOLD,
                waiting_on='additional_payment',
            ).update(
                waiting_on='admin_decision',
                hold_reason=(
                    'The additional material invoice was cancelled. '
                    'Administrator instructions are required before '
                    'work can resume.'
                ),
            )


class InvoicePayment(models.Model):
    """One bank transfer against an invoice. An invoice can have several.

    PENDING  = the customer reported a transfer (reference and optional proof); nobody has checked the bank yet.
    CLEARED  = an administrator checked the bank and confirmed the amount actually received.
    CLOSED   = a report that was still waiting when the invoice was paid in full by other transfers, or when an
               administrator cancelled the invoice after checking that the money never arrived. It is kept for the
               record, but it no longer needs checking and it does not count towards the balance."""

    PENDING, CLEARED, CLOSED = 'pending', 'cleared', 'closed'
    STATUS_CHOICES = [(PENDING, 'Awaiting verification'), (CLEARED, 'Confirmed'), (CLOSED, 'Closed')]

    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name='payments')
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))])
    date_received = models.DateField()
    # Bank transfer is the only method
    method = models.CharField(max_length=15, choices=Payment.METHOD_CHOICES, default=BANK_TRANSFER)
    reference = models.CharField(max_length=60, blank=True)
    received = models.BooleanField(default=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    # The administrator who confirmed the transfer (empty while it is only reported by the customer)
    recorded_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT, related_name='invoice_payments_recorded')
    submitted_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    proof = models.FileField(upload_to='transfers/', blank=True,
                             validators=[FileExtensionValidator(['jpg', 'jpeg', 'png', 'pdf'])])
    # One-time number made when the confirm page opens. It makes a refresh or double click harmless.
    token = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    # Not a new transfer: money of a replaced invoice that counts towards this one (payments/new_price.py). It has no
    # receipt of its own, and reports of money received leave it out: the original transfer is already counted.
    credit_from = models.OneToOneField('payments.Refund', null=True, blank=True, on_delete=models.PROTECT,
                                       related_name='credited_as')

    class Meta:
        constraints = [
            # The same bank reference cannot be confirmed twice on one invoice
            models.UniqueConstraint(
                fields=['invoice', 'reference'],
                condition=Q(status='cleared') & ~Q(reference=''),
                name='one_confirmed_payment_per_bank_reference',
            ),
        ]

    def __str__(self):
        return f"{self.invoice.number} - MUR {self.amount} ({self.get_status_display()})"

    @property
    def is_cleared(self):
        return self.status == self.CLEARED


class Receipt(models.Model):
    """Issued automatically for each confirmed transfer. It shows the balance left AFTER that transfer
    and never changes, so the order in which the customer paid can always be reconstructed."""

    number = models.CharField(max_length=20, unique=True, editable=False)
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name='receipts')
    payment = models.OneToOneField(InvoicePayment, on_delete=models.PROTECT, related_name='receipt')
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)           # received in this transfer
    balance_after = models.DecimalField(max_digits=10, decimal_places=2, default=0)    # still owing after it
    issued_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-issued_at']

    def __str__(self):
        return f"{self.number} for {self.invoice.number}"


class Refund(models.Model):
    """Money given back to a customer, recorded against the original payment: a refund (sent back by bank
    transfer) or a credit (kept for the customer's next payment). The customer sees it in Payment History.

    PENDING   = recorded by the administrator, the money has not been sent or applied yet.
    COMPLETED = the refund was sent (with its bank reference) or the credit was applied.
    CANCELLED = recorded by mistake or no longer needed. It does not count against the refundable amount."""

    REFUND, CREDIT = 'refund', 'credit'
    KIND_CHOICES = [(REFUND, 'Refund'), (CREDIT, 'Credit')]
    CANCELLED_JOB, DISPUTE, UNUSED_MATERIALS, OVERPAYMENT, NEW_PRICE, OTHER = (
        'cancelled_job', 'dispute', 'unused_materials', 'overpayment', 'new_price', 'other')
    REASON_CHOICES = [(CANCELLED_JOB, 'Cancelled paid job'), (DISPUTE, 'Dispute outcome'), (NEW_PRICE, "New handyman's price"),
                      (UNUSED_MATERIALS, 'Unused materials'), (OVERPAYMENT, 'Overpayment'), (OTHER, 'Other')]
    PENDING, COMPLETED, CANCELLED = 'pending', 'completed', 'cancelled'
    STATUS_CHOICES = [(PENDING, 'Being processed'), (COMPLETED, 'Completed'), (CANCELLED, 'Cancelled')]

    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name='refunds')
    payment = models.ForeignKey(InvoicePayment, null=True, blank=True, on_delete=models.PROTECT,
                                related_name='refunds')            # the confirmed transfer it comes from
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=REFUND)
    reason = models.CharField(max_length=20, choices=REASON_CHOICES)
    amount = models.DecimalField(max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal('0.01'))])
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    note = models.TextField(blank=True)
    reference = models.CharField(max_length=60, blank=True)         # bank reference of the refund transfer
    # Empty when the system recorded it by itself (the unused part of the material money)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT, related_name='refunds_recorded')
    created_at = models.DateTimeField(auto_now_add=True)
    completed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f"{self.get_kind_display()} MUR {self.amount} on {self.invoice.number} ({self.get_status_display()})"

    @property
    def customer_status(self):
        """The wording the customer sees in Payment History."""
        if self.status == self.COMPLETED:
            return 'Refunded' if self.kind == self.REFUND else 'Credit applied'
        if self.status == self.CANCELLED:
            return 'Cancelled'
        return 'Refund being processed' if self.kind == self.REFUND else 'Credit being applied'

    def complete(self, by, reference=''):
        _require_role(by, 'admin', "Only an administrator can complete a refund or credit.")
        if self.status != self.PENDING:
            raise ValidationError("Only a refund or credit that is being processed can be completed.")
        reference = (reference or '').strip()
        if self.kind == self.REFUND and not reference:
            raise ValidationError("Enter the bank transfer reference of the refund.")
        self.status, self.reference = self.COMPLETED, reference
        self.completed_by, self.completed_at = by, timezone.now()
        self.save(update_fields=['status', 'reference', 'completed_by', 'completed_at'])

    def cancel(self, by):
        _require_role(by, 'admin', "Only an administrator can cancel a refund or credit.")
        if self.status != self.PENDING:
            raise ValidationError("Only a refund or credit that is being processed can be cancelled.")
        self.status = self.CANCELLED
        self.save(update_fields=['status'])


from .payouts import HandymanPayout, PayoutBatch  # noqa: E402,F401
from .completion import JobCompletion  # noqa: E402,F401
from .bank_details import HandymanBankDetails  # noqa: E402,F401
from .kept import KeptAmount  # noqa: E402,F401
from .plans import SubscriptionPlan  # noqa: E402,F401
from .subscriptions import HandymanSubscription, SubscriptionReminder  # noqa: E402,F401


class Penalty(models.Model):
    """A fixed penalty for a missed appointment or inspection, recorded by an administrator."""
    MISSED_APPOINTMENT, MISSED_INSPECTION = 'missed_appointment', 'missed_inspection'
    REASON_CHOICES = [(MISSED_APPOINTMENT, 'Missed appointment'), (MISSED_INSPECTION, 'Missed inspection')]
    UNPAID, PAID = 'unpaid', 'paid'
    STATUS_CHOICES = [(UNPAID, 'Unpaid'), (PAID, 'Paid')]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='penalties')
    request = models.ForeignKey('bookings.ServiceRequest', null=True, blank=True,
                                on_delete=models.SET_NULL, related_name='penalties')
    reason = models.CharField(max_length=20, choices=REASON_CHOICES)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=UNPAID)
    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    issued_at = models.DateTimeField(default=timezone.now)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-issued_at']

    def __str__(self):
        return f'{self.user} · {self.get_reason_display()} · MUR {self.amount}'

    @property
    def is_paid(self):
        return self.status == self.PAID

    def mark_paid(self):
        if self.is_paid:
            raise ValidationError('This penalty is already paid.')
        self.status, self.paid_at = self.PAID, timezone.now()
        self.save(update_fields=['status', 'paid_at'])

class AdditionalMaterialEvidence(models.Model):
    quotation = models.ForeignKey(
        Quotation,
        on_delete=models.PROTECT,
        related_name='on_site_evidence',
    )

    image = models.ImageField(
        upload_to='additional_material_evidence/%Y/%m/',
    )

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
    )

    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'Additional material evidence #{self.pk}'