"""Daily-report warnings are derived from recorded time on site, never stored as manual flags."""
from datetime import timedelta


def unreported_work_dates(intervals, reported, *, now, tz, include_today=False):
    """Elapsed local work dates of positive-duration intervals, without a matching report.

    Intervals are bounded by the caller. An interval ending at midnight does not
    include the next day. A completed job's final day can be due immediately.
    """
    today = now.astimezone(tz).date()
    cutoff = today if include_today else today - timedelta(days=1)
    covered = set()
    for start, end in intervals:
        end = min(end, now)
        if end <= start:
            continue
        day = start.astimezone(tz).date()
        last = min((end - timedelta(microseconds=1)).astimezone(tz).date(), cutoff)
        while day <= last:
            covered.add(day)
            day += timedelta(days=1)
    return sorted(covered.difference(reported))


def missing_report_dates(job, *, logs=None, reports=None, now=None):
    """Use the actual TimeLog intervals, not the appointment or elapsed calendar days."""
    from django.utils import timezone

    from .models import Job

    if job.status not in Job.OPEN_STATUSES + (Job.COMPLETED,):
        return []
    now = now or timezone.now()
    logs = job.time_logs.all() if logs is None else logs
    reports = job.reports.all() if reports is None else reports
    intervals = []
    for log in logs:
        end = log.clocked_out_at
        if job.status == Job.COMPLETED:
            if job.completed_at:
                end = min(end or job.completed_at, job.completed_at)
            elif end is None:
                # Don't extend an incomplete historical record to the present.
                continue
        intervals.append((log.arrived_at, end or now))
    return unreported_work_dates(
        intervals, (r.report_date for r in reports), now=now,
        tz=timezone.get_current_timezone(), include_today=job.status == Job.COMPLETED,
    )


def missing_report_blocker(job, user, *, lock=False):
    """A late report is a new historical entry, not permission to edit reviewed work."""
    from archive.services import is_archived
    from payments.completion import JobCompletion
    from payments.payouts import HandymanPayout

    from .models import Job

    if job.handyman_id != user.pk:
        return 'Only the assigned handyman can submit this report.'
    if is_archived('jobs', job, user):
        return 'This job is in your archive. Unarchive it first to submit a report.'
    if job.is_open:
        return ''
    if job.status != Job.COMPLETED:
        return 'This job is no longer open.'
    completions = JobCompletion.objects.filter(job=job)
    if lock:
        completions = completions.select_for_update()
    completion = completions.first()
    if completion is None or completion.is_reviewed or HandymanPayout.objects.filter(job=job).exists():
        return 'This job is already finalised or reviewed. Contact the administrator about missing reports.'
    return ''


def missing_report_context(job, user, *, logs=None, reports=None):
    dates = missing_report_dates(job, logs=logs, reports=reports)
    return {
        'missing_report_dates': dates,
        'missing_report_blocker': missing_report_blocker(job, user) if dates else '',
    }
