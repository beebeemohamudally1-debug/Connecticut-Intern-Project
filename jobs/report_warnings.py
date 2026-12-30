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


def _completed_reporting_open(job, *, lock=False):
    """Use the same finalisation rule for actionable warnings and late submissions."""
    from payments.completion import JobCompletion
    from payments.payouts import HandymanPayout

    if lock:
        completion = JobCompletion.objects.select_for_update().filter(job_id=job.pk).first()
        return (completion is not None and not completion.is_reviewed
                and not HandymanPayout.objects.filter(job_id=job.pk).exists())
    # These reverse one-to-one relationships can be selected together in Work Progress.
    completion = getattr(job, 'completion', None)
    return (completion is not None and not completion.is_reviewed
            and getattr(job, 'payout', None) is None)


def missing_report_dates(job, *, logs=None, reports=None, now=None):
    """Outstanding work dates which can still be reported; finalised jobs are read-only."""
    from django.utils import timezone

    from .models import Job

    if job.status not in Job.OPEN_STATUSES + (Job.COMPLETED,):
        return []
    if job.status == Job.COMPLETED and not _completed_reporting_open(job):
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

    from .models import Job

    if job.handyman_id != user.pk:
        return 'Only the assigned handyman can submit this report.'
    if is_archived('jobs', job, user):
        return 'This job is in your archive. Unarchive it first to submit a report.'
    if job.is_open:
        return ''
    if job.status != Job.COMPLETED:
        return 'This job is no longer open.'
    if not _completed_reporting_open(job, lock=lock):
        return 'This job is already finalised or reviewed. Missing reports cannot be added.'
    return ''


def missing_report_context(job, user, *, logs=None, reports=None):
    dates = missing_report_dates(job, logs=logs, reports=reports)
    return {
        'missing_report_dates': dates,
        'missing_report_blocker': missing_report_blocker(job, user) if dates else '',
    }
