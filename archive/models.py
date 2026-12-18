from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class ArchiveEntry(models.Model):
    """One record in the archive of one portal. The record itself is not changed, so each portal's archive is
    independent: a customer, a handyman and the administrators each have their own entry for the same request.

    No entry: the record is in the normal lists. `archived_at` set: it is on the Archive page.
    `archived_at` empty: its owner unarchived it, so the automatic archive leaves it alone."""
    REQUESTS, APPOINTMENTS, JOBS, QUOTATIONS, COMPLAINTS, TICKETS, INVOICES = (
        'requests', 'appointments', 'jobs', 'quotations', 'complaints', 'tickets', 'invoices')
    KIND_CHOICES = [(REQUESTS, 'Request'), (APPOINTMENTS, 'Appointment'), (JOBS, 'Job'), (QUOTATIONS, 'Quotation'),
                    (COMPLAINTS, 'Complaint'), (TICKETS, 'Ticket'), (INVOICES, 'Invoice')]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                             related_name='archive_entries')       # empty = the administrators, who share one archive
    kind = models.CharField(max_length=12, choices=KIND_CHOICES)
    object_id = models.PositiveBigIntegerField()
    archived_at = models.DateTimeField(null=True, blank=True)
    automatic = models.BooleanField(default=False)                 # archived by the 30-day run, not with the button

    class Meta:
        verbose_name_plural = 'archive entries'
        constraints = [
            models.UniqueConstraint(fields=['kind', 'object_id', 'user'], name='one_archive_entry_per_user'),
            models.UniqueConstraint(fields=['kind', 'object_id'], condition=Q(user__isnull=True), name='one_archive_entry_for_admin'),
        ]

    def __str__(self):
        return f'{self.kind} {self.object_id}, {self.user or "administrators"}'


class ArchiveSchedule(models.Model):
    """One row: when the website archives old records again."""
    next_run_at = models.DateTimeField(default=timezone.now)
    last_run_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]

    def __str__(self):
        return f'Next archive run: {self.next_run_at:%d %b %Y}'
