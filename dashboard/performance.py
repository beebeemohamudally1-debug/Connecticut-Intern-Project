"""A handyman's performance measures (spec 6.8 and the Handyman Portal spec), for a reporting period.

Periods: this week (Monday to Sunday), last week, this month, last month. Every measure belongs to the period in
which its event happened: a job counts in the period it was completed, a response in the period it was given, a
review in the period it was written, a complaint in the period it was resolved.

Not available is not zero. A measure with nothing to measure comes back as None and the page shows "No data". A
count (jobs completed, upheld complaints) is a real 0 when nothing happened.

Invalid timestamps are left out of the averages (and counted, so the page can say so): a visit with no clock-out
or one that ends before it starts, a response given before the request was sent.

On time: the first visit of a job counts as on time when the handyman clocked in no later than the start of the
booked slot plus settings.ARRIVAL_GRACE_MINUTES (default 15). Slots start at 08:00 (morning) and 13:00 (afternoon),
as bookings.services sets the job's scheduled start. The spec gives no grace time, so it is a setting.

Cancelled jobs: the job record does not say who cancelled, so the cancellation rate is the share of the handyman's
jobs of the period that ended cancelled, whoever cancelled.

Not here, on purpose: the combined ranking score. Which measures count, their weights and how new handymen rank
are open team decisions (spec section 13), so nothing is combined or ranked."""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db.models import Avg
from django.utils import timezone

from bookings.models import ServiceRequestAssignment
from complaints.models import Complaint
from jobs.models import Job, TimeLog
from reviews.models import Review

PERIODS = [('week', 'This week'), ('last_week', 'Last week'), ('month', 'This month'), ('last_month', 'Last month')]
DEFAULT_GRACE_MINUTES = 15


def grace_minutes():
    try:
        return max(0, int(getattr(settings, 'ARRIVAL_GRACE_MINUTES', DEFAULT_GRACE_MINUTES)))
    except (TypeError, ValueError):
        return DEFAULT_GRACE_MINUTES


def period_bounds(period, today=None):
    """(first day, day after the last day, label) of a reporting period. An unknown period is this week."""
    today = today or timezone.localdate()
    week = today - timedelta(days=today.weekday())
    first_of_month = today.replace(day=1)
    if period == 'last_week':
        return week - timedelta(days=7), week, 'Last week'
    if period == 'month':
        nxt = (first_of_month + timedelta(days=32)).replace(day=1)
        return first_of_month, nxt, 'This month'
    if period == 'last_month':
        return (first_of_month - timedelta(days=1)).replace(day=1), first_of_month, 'Last month'
    return week, week + timedelta(days=7), 'This week'


def _aware(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def valid_visits(job):
    """Finished visits with a sensible clock-in and clock-out (out is not before in)."""
    return [v for v in job.time_logs.all() if v.clocked_out_at and v.arrived_at and v.clocked_out_at >= v.arrived_at]


def performance_for(handyman, period='week', today=None):
    first, after, label = period_bounds(period, today)
    start, end = _aware(first), _aware(after)
    jobs = Job.objects.filter(handyman=handyman)

    # Jobs completed in the period, with their visits
    completed = list(jobs.filter(status=Job.COMPLETED, completed_at__gte=start, completed_at__lt=end)
                     .prefetch_related('time_logs'))
    totals, one_visit, with_visits, bad_visits = [], 0, 0, 0
    for job in completed:
        good = valid_visits(job)
        bad_visits += len(job.time_logs.all()) - len(good)
        if not good:
            continue
        with_visits += 1
        totals.append(sum((v.clocked_out_at - v.arrived_at for v in good), timedelta()))
        one_visit += len(good) == 1
    avg_time = sum(totals, timedelta()) / len(totals) if totals else None

    # On-time arrival: first visit of each job against the booked slot, for visits that happened in the period
    on_time = late = 0
    grace = timedelta(minutes=grace_minutes())
    firsts = {}
    for visit in (TimeLog.objects.filter(job__handyman=handyman, job__scheduled_start__isnull=False,
                                         arrived_at__gte=start, arrived_at__lt=end)
                  .select_related('job').order_by('arrived_at')):
        firsts.setdefault(visit.job_id, visit)
    for visit in firsts.values():
        if visit.arrived_at <= visit.job.scheduled_start + grace:
            on_time += 1
        else:
            late += 1
    arrivals = on_time + late

    # Responses given in the period
    answered = list(ServiceRequestAssignment.objects.filter(
        handyman=handyman, responded_at__gte=start, responded_at__lt=end,
        status__in=(ServiceRequestAssignment.STATUS_ACCEPTED, ServiceRequestAssignment.STATUS_REJECTED)))
    accepted = sum(a.status == ServiceRequestAssignment.STATUS_ACCEPTED for a in answered)
    gaps = [a.responded_at - a.sent_at for a in answered if a.sent_at and a.responded_at >= a.sent_at]
    bad_gaps = len(answered) - len(gaps)
    avg_gap = sum(gaps, timedelta()) / len(gaps) if gaps else None
    # Response rate: of the requests offered in the period (not withdrawn by the office), how many were answered
    offers = ServiceRequestAssignment.objects.filter(handyman=handyman, sent_at__gte=start, sent_at__lt=end) \
        .exclude(status=ServiceRequestAssignment.STATUS_WITHDRAWN)
    offered = offers.count()
    offers_answered = offers.exclude(status=ServiceRequestAssignment.STATUS_SENT).count()

    # Cancellations among the jobs given to the handyman in the period
    given = jobs.filter(created_at__gte=start, created_at__lt=end)
    given_n = given.count()
    cancelled_n = given.filter(status=Job.CANCELLED).count()

    reviews = Review.objects.filter(job__handyman=handyman, status=Review.APPROVED,
                                    created_at__gte=start, created_at__lt=end).aggregate(avg=Avg('rating'))
    review_n = Review.objects.filter(job__handyman=handyman, status=Review.APPROVED,
                                     created_at__gte=start, created_at__lt=end).count()

    upheld = Complaint.objects.filter(
        against=handyman, status=Complaint.RESOLVED, resolved_at__gte=start, resolved_at__lt=end,
        outcome_type__in=(Complaint.REWORK, Complaint.REFUND)).count()

    return {
        'period': period if period in dict(PERIODS) else 'week', 'label': label,
        'first': first, 'last': after - timedelta(days=1), 'periods': PERIODS,
        'completed': len(completed),
        'avg_time': _label(avg_time), 'avg_time_jobs': len(totals), 'bad_visits': bad_visits,
        'one_visit_pct': _pct(one_visit, with_visits), 'one_visit': one_visit, 'one_visit_of': with_visits,
        'on_time_pct': _pct(on_time, arrivals), 'on_time': on_time, 'arrivals': arrivals, 'grace': grace_minutes(),
        'avg_response': _label(avg_gap), 'response_n': len(gaps), 'bad_gaps': bad_gaps,
        'response_rate': _pct(offers_answered, offered), 'offered': offered, 'offers_answered': offers_answered,
        'acceptance_rate': _pct(accepted, len(answered)), 'accepted': accepted, 'answered': len(answered),
        'cancellation_rate': _pct(cancelled_n, given_n), 'cancelled': cancelled_n, 'jobs_given': given_n,
        'average_rating': round(reviews['avg'], 1) if reviews['avg'] is not None else None, 'review_count': review_n,
        'upheld_complaints': upheld,
    }


def _pct(part, whole):
    return round(100 * part / whole) if whole else None


def _label(delta):
    """'2 h 05 min', '40 min' or '3 days'. None stays None (no data)."""
    if delta is None:
        return None
    minutes = max(0, round(delta.total_seconds() / 60))
    hours, mins = divmod(minutes, 60)
    if hours >= 48:
        return f'{round(hours / 24)} days'
    return f'{hours} h {mins:02d} min' if hours else f'{mins} min'
