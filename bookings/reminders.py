"""Work-date reminders (spec 4.6): the day before the work, the customer and the handyman are each reminded.

Which days count as work dates
    a confirmed appointment (inspection or service) dated that day, and
    a job still assigned (not started) whose scheduled start falls on that day.
How early: settings.WORK_REMINDER_DAYS_BEFORE (default 1: the day before). The spec does not give the lead time,
so it is a plain setting, not a number fixed in code.

Edge cases
    started job       a service appointment whose job is already started, finished or cancelled is not reminded
                      (a confirmed appointment left behind by a cancelled job gets no reminder)
    rescheduled       the appointment goes back to pending (and its job is cancelled) until it is confirmed again, so
                      nothing is sent for the old date; the new date is reminded once it is confirmed
    reassigned        the handyman reminded is the one on the assigned job (else on the appointment); a new handyman
                      on the same date is reminded, and the customer is told who is coming
    twice             one reminder per request, date and handyman (a WorkReminder row), however often this runs,
                      and also when the appointment and the job fall on the same day
Run it once a day: python manage.py send_work_reminders (run_daily_tasks does it with the other daily jobs). A
missed day is not sent late."""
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


def _latest_job(sr):
    """The request's current job: the newest one, cancelled or not (a rescheduled appointment gets a new job when
    it is confirmed again, so the newest job is the one that counts)."""
    return Job.objects.filter(service_request=sr).select_related('handyman').order_by('-created_at', '-pk').first()


def work_on(day):
    """{service_request_id: {'request', 'handyman', 'slot'}} for work due on this day, one entry per request."""
    found = {}
    open_requests = (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED)
    for appt in (Appointment.objects.filter(appointment_date=day, status=Appointment.STATUS_CONFIRMED)
                 .select_related('service_request', 'service_request__customer', 'handyman').order_by('pk')):
        sr = appt.service_request
        if sr.status in open_requests:
            continue
        handyman = appt.handyman
        if appt.appointment_type == Appointment.TYPE_SERVICE:
            job = _latest_job(sr)
            if job is not None and job.status != Job.ASSIGNED:
                continue                                  # work started, finished or cancelled: nothing to remind
            if job is not None:
                handyman = job.handyman                   # the job follows a reassignment
        found.setdefault(sr.pk, {'request': sr, 'handyman': handyman, 'slot': appt.get_time_slot_display()})
    start, end = (timezone.make_aware(timezone.datetime.combine(d, timezone.datetime.min.time()))
                  for d in (day, day + timedelta(days=1)))
    for job in (Job.objects.filter(status=Job.ASSIGNED, scheduled_start__gte=start, scheduled_start__lt=end)
                .select_related('service_request', 'service_request__customer', 'handyman').order_by('pk')):
        sr = job.service_request
        if sr is None or sr.status in open_requests:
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
                WorkReminder.objects.create(service_request=sr, work_date=day, handyman=handyman)
                when = 'tomorrow' if day == today + timedelta(days=1) else ('today' if day == today else f'on {day:%d %b %Y}')
                detail = f'{when} ({day:%d %b %Y}, {slot})' if slot else f'{when} ({day:%d %b %Y})'
                who = handyman.get_full_name() or handyman.username
                notify_user(sr.customer, 'appointment', f'Reminder: work {when}',
                            f'{sr.reference}: {who} is due {detail}. Please make sure someone can give access.',
                            url=reverse('customer_portal:request_submitted', args=[sr.pk]))
                notify_user(handyman, 'appointment', f'Reminder: work {when}',
                            f'{sr.reference}: you are due at the customer {detail}.',
                            url=reverse('dashboard:assigned_jobs'))
        except IntegrityError:
            continue                       # this handyman was already reminded for this date
        sent.append((sr, day))
    return sent
