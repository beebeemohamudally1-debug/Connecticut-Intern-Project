"""Visit updates do not change scheduling, materials, invoices or payouts.

Mutating helpers are called with the parent Job locked inside a transaction,
like the existing clock-in/out handlers. A reported lack of access is not proof
of fault and is not recorded as a paid TimeLog.
"""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from notifications.services import notify_admins, notify_user

from .models import Job, VisitAttempt, VisitLocationIssue


def pending_absence(job):
    return job.visit_attempts.filter(status=VisitAttempt.ABSENT, reviewed_at__isnull=True).exists()


def before_booked_date(job, now=None):
    """The local calendar date, not the slot time, controls new visit updates."""
    return (job.scheduled_start is not None
            and timezone.localdate(job.scheduled_start) > timezone.localdate(now))


def can_attempt(job, now=None):
    return (job.status in (Job.ASSIGNED, Job.IN_PROGRESS)
            and (job.scheduled_start is not None or job.status == Job.IN_PROGRESS)
            and not before_booked_date(job, now)
            and not job.time_logs.filter(clocked_out_at__isnull=True).exists()
            and not pending_absence(job))


def travel_is_stale(job, attempt, now):
    """Never display or link a previous day's departure as a current journey.

    Also expire departures recorded prematurely before this date rule existed.
    Bookings and working time are not changed.
    """
    return (attempt.departed_at is None
            or timezone.localdate(attempt.departed_at) != timezone.localdate(now)
            or (job.scheduled_start is not None
                and timezone.localdate(attempt.departed_at) < timezone.localdate(job.scheduled_start)))


def active_travel(job, now=None):
    """Call with the parent job locked. Persist expiration only on a write action."""
    now = now or timezone.now()
    attempt = job.visit_attempts.filter(status=VisitAttempt.TRAVELLING).first()
    if attempt and travel_is_stale(job, attempt, now):
        attempt.status = VisitAttempt.EXPIRED
        attempt.save(update_fields=['status'])
        return None
    return attempt


def visit_context(job):
    now = timezone.now()
    attempts = list(job.visit_attempts.select_related('time_log', 'reviewed_by'))
    pending = next((a for a in attempts if a.pending_review), None)
    travelling = None
    for attempt in attempts:
        # GET requests do not write to the database. Derive the expired display state
        # immediately, then persist it the next time a relevant action is submitted.
        attempt.travel_label = attempt.get_status_display()
        if attempt.status == VisitAttempt.TRAVELLING:
            if not job.is_open:
                attempt.travel_label = 'Travel recorded before job closed'
            elif travel_is_stale(job, attempt, now):
                attempt.travel_label = 'Travel update expired'
            elif job.status in (Job.ASSIGNED, Job.IN_PROGRESS):
                travelling = attempt
            else:
                attempt.travel_label = 'Travel recorded before job was put on hold'
    return {
        'visit_attempts': attempts,
        'visit_exceptions': [a for a in attempts if a.status != VisitAttempt.ARRIVED],
        'pending_visit': pending,
        'travel_visit': travelling,
        'can_attempt_visit': can_attempt(job, now),
        'visit_before_booking': before_booked_date(job, now),
    }


def customer_url(job):
    return reverse('jobs:detail', args=[job.pk])


def admin_url(job):
    return reverse('accounts_admin:work_progress_job', args=[job.pk])


def notify_visit(job, title, message):
    notify_user(job.customer, 'job', title, message, url=customer_url(job))
    notify_admins('job', title, message, url=admin_url(job))


def attach_arrival(job, log):
    """A direct clock-in is valid too; never invent a departure timestamp."""
    attempt = active_travel(job, log.arrived_at)
    if attempt:
        attempt.status, attempt.time_log = VisitAttempt.ARRIVED, log
        attempt.save(update_fields=['status', 'time_log'])


def record_location_issue(job, action, reason):
    """Deduplicate repeated failures for five minutes, preserving later attempts."""
    now = timezone.now()
    if job.location_issues.filter(action=action, reason=reason,
                                  recorded_at__gte=now - timedelta(minutes=5)).exists():
        return
    issue = VisitLocationIssue.objects.create(job=job, action=action, reason=reason)
    notify_admins('job', 'Visit location warning',
                  f'{job.reference}: {issue.get_action_display()} – {issue.get_reason_display()}. '
                  'No working-time change was made by this failed capture.',
                  url=admin_url(job))
