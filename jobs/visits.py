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


def can_attempt(job):
    return (job.status in (Job.ASSIGNED, Job.IN_PROGRESS)
            and (job.scheduled_start is not None or job.status == Job.IN_PROGRESS)
            and not job.time_logs.filter(clocked_out_at__isnull=True).exists()
            and not pending_absence(job))


def visit_context(job):
    attempts = list(job.visit_attempts.select_related('time_log', 'reviewed_by'))
    pending = next((a for a in attempts if a.pending_review), None)
    travelling = next((a for a in attempts if a.status == VisitAttempt.TRAVELLING), None)
    return {
        'visit_attempts': attempts,
        'visit_exceptions': [a for a in attempts if a.status != VisitAttempt.ARRIVED],
        'pending_visit': pending,
        'travel_visit': travelling if job.is_open else None,
        'can_attempt_visit': can_attempt(job),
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
    job.visit_attempts.filter(status=VisitAttempt.TRAVELLING).update(
        status=VisitAttempt.ARRIVED, time_log=log,
    )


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
