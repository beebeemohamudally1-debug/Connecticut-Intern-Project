"""A handyman's performance measures (gaps list: jobs this week, average rating, response rate, completion time).
Shown as cards on the handyman dashboard. Each measure is None when there is nothing to measure yet, which is not
the same as zero, and the card says so.

Not here, on purpose: the combined ranking score. Which measures count, their weights and how new handymen rank
are open team decisions (spec section 13), so nothing is combined or ranked."""
from datetime import timedelta

from django.db.models import Avg, Count, F, Q
from django.utils import timezone

from bookings.models import ServiceRequestAssignment
from jobs.models import Job
from reviews.models import Review


def _week_start(today):
    return today - timedelta(days=today.weekday())          # Monday


def performance_for(handyman, today=None):
    today = today or timezone.localdate()
    week_start = _week_start(today)
    week_end = week_start + timedelta(days=7)
    jobs = Job.objects.filter(handyman=handyman)

    start, end = (timezone.make_aware(timezone.datetime.combine(d, timezone.datetime.min.time())) for d in (week_start, week_end))
    this_week = jobs.exclude(status=Job.CANCELLED).filter(
        Q(scheduled_start__gte=start, scheduled_start__lt=end) | Q(completed_at__gte=start, completed_at__lt=end)).distinct()
    done_week = jobs.filter(status=Job.COMPLETED, completed_at__gte=start, completed_at__lt=end).count()

    rated = Review.objects.filter(job__handyman=handyman, status=Review.APPROVED).aggregate(avg=Avg('rating'), n=Count('pk'))

    # Response: every request offered to the handyman except those the office withdrew
    offers = ServiceRequestAssignment.objects.filter(handyman=handyman).exclude(status=ServiceRequestAssignment.STATUS_WITHDRAWN)
    offered = offers.count()
    answered = offers.exclude(status=ServiceRequestAssignment.STATUS_SENT).filter(responded_at__isnull=False)
    answered_n = answered.count()
    gap = answered.filter(sent_at__isnull=False).aggregate(avg=Avg(F('responded_at') - F('sent_at')))['avg']

    # Completion time: average time on site of completed jobs that have recorded visits
    times = [job.time_taken for job in jobs.filter(status=Job.COMPLETED).prefetch_related('time_logs') if job.time_taken]
    avg_time = sum(times, timedelta()) / len(times) if times else None

    return {
        'jobs_this_week': this_week.count(), 'completed_this_week': done_week,
        'average_rating': round(rated['avg'], 1) if rated['avg'] is not None else None, 'rating_count': rated['n'],
        'response_rate': round(100 * answered_n / offered) if offered else None,
        'offered': offered, 'answered': answered_n,
        'response_time': _label(gap), 'completion_time': _label(avg_time), 'completion_count': len(times),
    }


def _label(delta):
    if delta is None:
        return None
    minutes = max(0, round(delta.total_seconds() / 60))
    hours, mins = divmod(minutes, 60)
    if hours >= 48:
        return f'{round(hours / 24)} days'
    return f'{hours} h {mins:02d} min' if hours else f'{mins} min'
