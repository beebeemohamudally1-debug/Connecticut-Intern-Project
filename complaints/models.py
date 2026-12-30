from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator
from django.db import models

from jobs.models import Job, validate_file_size


class Complaint(models.Model):
    PENDING = 'pending'
    IN_PROGRESS = 'in_progress'
    RESOLVED = 'resolved'
    
    STATUS_CHOICES = [
        (PENDING, 'Pending'),
        (IN_PROGRESS, 'In progress'),
        (RESOLVED, 'Resolved'),
    ]

    OTHER = 'other'
    
    CATEGORY_CHOICES = [
        ('workmanship', 'Poor workmanship'),
        ('late', 'Late or did not arrive'),
        ('pricing', 'Pricing or payment'),
        ('damage', 'Damage to property'),
        ('conduct', 'Behaviour or conduct'),
        (OTHER, 'Other'),
    ]
    PREFERRED_OUTCOME_CHOICES = [
        ('', 'No preference'),
        ('refund', 'Refund'),
        ('redo', 'Redo the work'),
        ('apology', 'Apology'),
        ('penalty', 'Penalty for the other party'),
        ('other', 'Something else'),
    ]


    reference = models.CharField(max_length=20, unique=True, editable=False, blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='complaints_submitted')
    # The other party on the job: the handyman for a customer complaint,
    # the customer for a handyman complaint.
    against = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='complaints_received')
    job = models.ForeignKey(
        Job, on_delete=models.PROTECT, related_name='complaints')
    subject = models.CharField(max_length=120)
    description = models.TextField()
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default=OTHER)
    incident_date = models.DateField(null=True, blank=True)
    preferred_outcome = models.CharField(max_length=20, choices=PREFERRED_OUTCOME_CHOICES, blank=True)
    # Admin only. Never shown to the customer or handyman, and never written to ComplaintLog (parties can see the log).
    internal_notes = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PENDING)
    outcome = models.TextField(blank=True)
    # The disputed part of the job payment (spec 6.4). Only this amount is held from the handyman's payout.
    REWORK, REFUND, REJECTED = 'rework', 'refund', 'rejected'
    OUTCOME_TYPE_CHOICES = [
        (REWORK, 'Rework: the handyman fixes it, the amount stays held'),
        (REFUND, 'Refund: the disputed amount (or part of it) goes back to the customer'),
        (REJECTED, 'Rejected: nothing to refund, the amount is released'),
    ]
    disputed_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    outcome_type = models.CharField(max_length=10, choices=OUTCOME_TYPE_CHOICES, blank=True)
    refunded_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.reference} {self.subject}'

    def clean(self):
        if self.status == self.RESOLVED and not self.outcome.strip():
            raise ValidationError({'outcome': 'Record the investigation outcome before resolving.'})

    def save(self, *args, **kwargs):
        creating = self.pk is None
        super().save(*args, **kwargs)
        if creating and not self.reference:
            self.reference = f'CMP-{1000 + self.pk}'
            super().save(update_fields=['reference'])

    @property
    def is_resolved(self):
        return self.status == self.RESOLVED

    @property
    def released_amount(self):
        """The disputed money that goes to the handyman after the case is resolved."""
        if not self.is_resolved or self.disputed_amount is None:
            return 0
        return max(self.disputed_amount - self.refunded_amount, 0)

    @property
    def badge(self):
        return {self.PENDING: 'ye', self.IN_PROGRESS: 'bl', self.RESOLVED: 'gr'}[self.status]

    def is_party(self, user):
        return user.pk in (self.submitted_by_id, self.against_id)


class ComplaintMessage(models.Model):
    """Admin enquiries and the parties' responses (FR-A-11.5 to 11.12)."""
    ENQUIRY = 'enquiry'
    RESPONSE = 'response'
    KIND_CHOICES = [(ENQUIRY, 'Enquiry from administrator'), (RESPONSE, 'Response')]

    complaint = models.ForeignKey(Complaint, on_delete=models.PROTECT, related_name='messages')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    # Who an admin enquiry is addressed to. Empty for responses.
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']


class ComplaintEvidence(models.Model):
    """Supporting photos or documents (FR-H-7.8)."""
    complaint = models.ForeignKey(Complaint, on_delete=models.PROTECT, related_name='evidence')
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    file = models.FileField(
        upload_to='complaint_evidence/%Y/%m/',
        validators=[FileExtensionValidator(['jpg', 'jpeg', 'png', 'pdf']), validate_file_size])
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['uploaded_at']


class ComplaintLog(models.Model):
    """Append-only history of status changes (FR-A-11.4, NFR-H-11)."""
    complaint = models.ForeignKey(Complaint, on_delete=models.PROTECT, related_name='log')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    from_status = models.CharField(max_length=12, blank=True)
    to_status = models.CharField(max_length=12)
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
