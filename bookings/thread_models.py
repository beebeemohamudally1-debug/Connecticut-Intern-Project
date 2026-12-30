"""Models for the request question-and-reply thread and the work-date reminders. They live in their own module
(imported by bookings/models.py) so the shared models file stays as the scheduling and request code define it."""
from django.conf import settings
from django.db import models
from django.utils import timezone


class RequestMessage(models.Model):
    """One message in the question-and-reply thread between a customer and one handyman about a request
    (spec 1.8): the handyman asks for more information, the customer replies on the same request, and the
    administrator can read it. Each handyman offered the request has a thread of their own with the customer."""
    service_request = models.ForeignKey('bookings.ServiceRequest', on_delete=models.CASCADE, related_name='thread_messages')
    handyman = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='request_threads',
        limit_choices_to={'role': 'handyman'})            # the handyman this conversation is with
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='request_messages')
    body = models.TextField(max_length=1000)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'bookings'
        ordering = ['created_at', 'pk']
        indexes = [models.Index(fields=['service_request', 'handyman', 'created_at'])]

    def __str__(self):
        return f'{self.service_request.reference} · {self.author} · {self.created_at:%d/%m/%Y %H:%M}'


class WorkReminder(models.Model):
    """Record that the reminder for one request's work date was sent to one handyman, so it goes out once however
    often the daily task runs. A new date (rescheduled) or a new handyman (reassigned) is a new reminder."""
    service_request = models.ForeignKey('bookings.ServiceRequest', on_delete=models.CASCADE, related_name='work_reminders')
    handyman = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    work_date = models.DateField()
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'bookings'
        constraints = [models.UniqueConstraint(
            fields=['service_request', 'work_date', 'handyman'], name='one_reminder_per_date_and_handyman')]

    def __str__(self):
        return f'{self.service_request.reference} reminder for {self.work_date:%d/%m/%Y}'
