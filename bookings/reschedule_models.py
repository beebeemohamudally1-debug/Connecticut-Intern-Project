"""A request to move a confirmed service visit to another day or slot (spec 4.7). Either the customer or the handyman
asks before the work starts; the other side must accept. It lives in its own module (imported by bookings/models.py)
so the shared models file stays as the scheduling code defines it."""
from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class RescheduleRequest(models.Model):
    PENDING, ACCEPTED, DECLINED, WITHDRAWN, LAPSED = 'pending', 'accepted', 'declined', 'withdrawn', 'lapsed'
    STATUS_CHOICES = [(PENDING, 'Waiting for an answer'), (ACCEPTED, 'Accepted'), (DECLINED, 'Declined'),
                      (WITHDRAWN, 'Withdrawn'), (LAPSED, 'No longer needed')]

    appointment = models.ForeignKey('bookings.Appointment', on_delete=models.CASCADE, related_name='reschedule_requests')
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='reschedule_requests')
    old_date = models.DateField()                       # the visit as it was when the request was made
    old_slot = models.CharField(max_length=10)
    new_date = models.DateField()
    new_slot = models.CharField(max_length=10)
    reason = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    created_at = models.DateTimeField(default=timezone.now)
    responded_at = models.DateTimeField(null=True, blank=True)
    responded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name='+')

    class Meta:
        app_label = 'bookings'
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['appointment'], condition=Q(status='pending'),
                                               name='one_pending_reschedule_per_appointment')]

    def __str__(self):
        return f'Reschedule {self.appointment_id}: {self.old_date} -> {self.new_date} ({self.status})'


from django.db.models.signals import post_save  # noqa: E402
from django.dispatch import receiver  # noqa: E402


@receiver(post_save, sender='bookings.Appointment')
def close_requests_when_the_visit_changes(sender, instance, created, **kwargs):
    """A request is only about the visit as it was when it was made. When the date, slot or status changes (the admin
    moves or cancels it, say), the request is closed for good, so moving the visit back cannot revive it."""
    if created:
        return
    from django.utils import timezone
    still_same = models.Q(old_date=instance.appointment_date, old_slot=instance.time_slot)
    open_ones = RescheduleRequest.objects.filter(appointment=instance, status=RescheduleRequest.PENDING)
    if instance.status != 'confirmed':
        stale = open_ones
    else:
        stale = open_ones.exclude(still_same)
    stale.update(status=RescheduleRequest.LAPSED, responded_at=timezone.now())
