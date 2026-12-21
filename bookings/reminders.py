"""Work-date reminders (spec 4.6): the day before the work, the customer and the handyman are each reminded.

Which days count as work dates
    a confirmed appointment (inspection or service) dated that day, and
    a job still assigned (not started) whose scheduled start falls on that day.
How early: settings.WORK_REMINDER_DAYS_BEFORE (default 1: the day before). The spec does not give the lead time,
so it is a plain setting, not a number fixed in code.
Each request is reminded once per work date (a WorkReminder row), however often this runs and even when the
appointment and the job fall on the same day. Run it once a day: python manage.py send_work_reminders
(run_daily_tasks does it with the other daily jobs). It is safe to run twice, and a missed day is not sent late."""
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job
from notifications.services import notify_user

from .models import Appointment, ServiceRequest, WorkReminder

DEFAULT_DAYS_BEFORE = 1


def days_before():
    try:
        return max(0, int(getattr(settings, 'WORK_REMINDER_DAYS_BEFORE', DEFAULT_DAYS_BEFORE)))
    except (TypeError, ValueError):
        return DEFAULT_DAYS_BEFORE


def work_on(day):
    """{service_request_id: {'request', 'handyman', 'slot'}} for work on this day, one entry per request."""
    found = {}
    for appt in (Appointment.objects.filter(appointment_date=day, status=Appointment.STATUS_CONFIRMED)
                 .select_related('service_request', 'service_request__customer', 'handyman').order_by('pk')):
        sr = appt.service_request
        if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
            continue
        found.setdefault(sr.pk, {'request': sr, 'handyman': appt.handyman, 'slot': appt.get_time_slot_display()})
    start, end = (timezone.make_aware(timezone.datetime.combine(d, timezone.datetime.min.time()))
                  for d in (day, day + timedelta(days=1)))
    for job in (Job.objects.filter(status=Job.ASSIGNED, scheduled_start__gte=start, scheduled_start__lt=end)
                .select_related('service_request', 'service_request__customer', 'handyman').order_by('pk')):
        sr = job.service_request
        if sr is None or sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
            continue
        found.setdefault(sr.pk, {'request': sr, 'handyman': job.handyman,
                                 'slot': timezone.localtime(job.scheduled_start).strftime('%H:%M')})
    return found


def send_work_reminders(today=None):
    """Send the reminders due today. Returns the list of (request, work date) reminded."""
    today = today or timezone.localdate()
    day = today + timedelta(days=days_before())
    sent = []
    for item in work_on(day).values():
        sr, handyman, slot = item['request'], item['handyman'], item['slot']
        try:
            with transaction.atomic():
                WorkReminder.objects.create(service_request=sr, work_date=day)
                when = 'tomorrow' if day == today + timedelta(days=1) else ('today' if day == today else f'on {day:%d %b %Y}')
                detail = f'{when} ({day:%d %b %Y}, {slot})' if slot else f'{when} ({day:%d %b %Y})'
                notify_user(sr.customer, 'appointment', f'Reminder: work {when}',
                            f'{sr.reference}: your handyman is due {detail}. Please make sure someone can give access.',
                            url=reverse('customer_portal:request_submitted', args=[sr.pk]))
                notify_user(handyman, 'appointment', f'Reminder: work {when}',
                            f'{sr.reference}: you are due at the customer {detail}.',
                            url=reverse('dashboard:assigned_jobs'))
        except IntegrityError:
            continue                       # already reminded for this date
        sent.append((sr, day))
    return sent
