from django.conf import settings
from django.db import models, transaction

from jobs.models import Job

NEVER_DELETED = 'Help Centre tickets are never deleted. Close them instead.'


class TicketQuerySet(models.QuerySet):
    def delete(self):
        raise RuntimeError(NEVER_DELETED)

    def needing_admin(self):
        """Tickets waiting for an administrator: nobody answered yet, or the user replied after an answer."""
        return self.filter(status__in=[Ticket.OPEN, Ticket.WAITING_ADMIN])


class Ticket(models.Model):
    # Status: where the conversation is. The outcome is set only when an administrator closes it.
    OPEN = 'open'                    # new, nobody has answered yet
    WAITING_ADMIN = 'waiting_admin'  # the user replied after an answer
    ANSWERED = 'answered'            # an administrator replied
    CLOSED = 'closed'                # finished: no more replies, never deleted
    STATUS_CHOICES = [
        (OPEN, 'Open'),
        (WAITING_ADMIN, 'Waiting for admin'),
        (ANSWERED, 'Answered'),
        (CLOSED, 'Closed'),
    ]

    RESOLVED = 'resolved'
    DENIED = 'denied'
    OUTCOME_CHOICES = [(RESOLVED, 'Resolved'), (DENIED, 'Denied')]

    CATEGORY_CHOICES = [
        ('general', 'General question'),
        ('payment', 'Payment or invoice'),
        ('job', 'Job or appointment'),
        ('cancellation', 'Cancellation or refund'),
        ('no_show', 'Handyman did not show up'),
        ('payout', 'Payout not received'),
        ('report_customer', 'Report a customer'),
        ('technical', 'Technical problem'),
        ('other', 'Other'),
    ]
    # Some ticket types are offered to one role only.
    CATEGORIES_BY_ROLE = {
        'customer': ['general', 'payment', 'job', 'cancellation', 'no_show', 'technical', 'other'],
        'handyman': ['general', 'payment', 'job', 'payout', 'report_customer', 'technical', 'other'],
    }

    reference = models.CharField(max_length=20, unique=True, editable=False, blank=True)
    opened_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='tickets')
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='general')
    subject = models.CharField(max_length=120)
    job = models.ForeignKey(Job, null=True, blank=True, on_delete=models.SET_NULL, related_name='tickets')
    status = models.CharField(max_length=14, choices=STATUS_CHOICES, default=OPEN)
    outcome = models.CharField(max_length=10, choices=OUTCOME_CHOICES, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    closed_at = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)   # set by the monthly archive, never deleted
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TicketQuerySet.as_manager()

    class Meta:
        ordering = ['-updated_at', '-pk']

    def __str__(self):
        return f'{self.reference} {self.subject}'

    @transaction.atomic
    def save(self, *args, **kwargs):
        creating = self.pk is None
        super().save(*args, **kwargs)

        if creating and not self.reference:
            self.reference = f'HLP-{1000 + self.pk}'
            super().save(update_fields=['reference'])

    def delete(self, *args, **kwargs):
        raise RuntimeError(NEVER_DELETED)

    @property
    def is_closed(self):
        return self.status == self.CLOSED

    @property
    def needs_admin(self):
        return self.status in (self.OPEN, self.WAITING_ADMIN)

    @property
    def badge(self):
        return {self.OPEN: 'ye', self.WAITING_ADMIN: 'ye', self.ANSWERED: 'bl', self.CLOSED: 'gr'}[self.status]

    @property
    def status_label(self):
        """'Closed' becomes 'Resolved' or 'Denied' when an administrator gave an outcome."""
        if self.is_closed and self.outcome:
            return self.get_outcome_display()
        return self.get_status_display()

class TicketMessageQuerySet(models.QuerySet):
    def delete(self):
        raise RuntimeError(NEVER_DELETED)

class TicketMessage(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.PROTECT, related_name='messages')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    from_admin = models.BooleanField(default=False)   # saved, so history stays right if a role changes
    body = models.TextField(max_length=5000)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TicketMessageQuerySet.as_manager()

    class Meta:
        ordering = ['created_at', 'pk']

    def delete(self, *args, **kwargs):
        raise RuntimeError(NEVER_DELETED)