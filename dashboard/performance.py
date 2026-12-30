"""A handyman's performance measures (spec 6.8 and the Handyman Portal spec), for a reporting period.

Periods: this week (Monday to Sunday), last week, this month, last month. Every measure belongs to the period in
which its event happened (see each one below).

Not available is not zero. A measure with nothing to measure comes back as None and the page shows "No data". A
count (jobs completed, upheld complaints) is a real 0 when nothing happened. Records that cannot be used are never
guessed at: they are left out of that measure and counted (the *_excluded numbers), and the page says how many and
why, also when every record was left out.

Visits (time logs). A visit is valid when it has a clock-in and a clock-out that is not before it.
  Jobs completed        completed jobs whose completion date is in the period.
  Average time on site  the total of ALL visits of a completed job, averaged over the jobs. A job with any invalid
                        visit has no trustworthy total (a partial total would understate it), so it is left out.
  Completed in one visit  counted from the real number of visits recorded (valid or not): 1 visit is one visit,
                        2 or more is not, whatever their timestamps. The one exception is a job whose single visit
                        is invalid: that is left out, since it is not known whether the visit really happened once.
  On-time arrival       the FIRST visit of the job, found over all its visits before the period is applied. The job
                        counts in the period in which that first arrival happened. On time = clocked in no later
                        than the booked slot start plus settings.ARRIVAL_GRACE_MINUTES (default 15). Slots start at
                        09:00 and 13:00 (bookings/slots.py), as bookings.services sets the job's scheduled start. Jobs with no booked
                        start are left out.
Responses (request assignments).
  Average response time sent to answered, over answers given in the period. Answers with no sent or answer time, or
                        answered before they were sent, are left out of the average.
  Acceptance rate       accepted / (accepted + declined) among answers given in the period. An answer with no
                        answer time cannot be placed in a period and is left out. A request the handyman accepted and
                        then left (withdrew, replaced, or the request was cancelled) is still an acceptance: it stays
                        in the acceptance rate and the response time of the period he answered in.
  Response rate         of the requests offered in the period (by their sent time, which is always recorded, and not
                        withdrawn by the office), the share that has been answered, whether or not the answer time
                        was recorded (so a missing answer time does not make an answered request look unanswered).
Cancellation rate       of the jobs given to the handyman in the period (job created in the period), the share that
                        is cancelled now. The denominator is every job given in the period, whatever became of it;
                        a job cancelled later still counts against the period it was given in. The job record does
                        not say who cancelled, so customer and office cancellations are included.
                        Withdrawals (spec 6.8) count too: a request the handyman accepted and then withdrew from
                        (ended_by_role 'handyman', in the period of ended_at), or lost because he sent no quotation in
                        time (bookings/deadlines.py), is one cancelled piece of work. When it
                        also had a job given in the period, that job is counted once, not twice.
Reviews                 approved reviews written in the period. Upheld complaints: complaints against the handyman
                        resolved in the period with an outcome in settings.UPHELD_COMPLAINT_OUTCOMES (default rework
                        and refund).

Not here, on purpose: the combined ranking score. Which measures count, their weights and how new handymen rank
are open team decisions (spec section 13), so nothing is combined or ranked."""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db.models import Avg, Q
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


def _is_valid(visit):
    return bool(visit.arrived_at and visit.clocked_out_at and visit.clocked_out_at >= visit.arrived_at)


def valid_visits(job):
    """Finished visits with a sensible clock-in and clock-out (out is not before in)."""
    return [v for v in job.time_logs.all() if _is_valid(v)]


def upheld_outcomes():
    value = getattr(settings, 'UPHELD_COMPLAINT_OUTCOMES', None)
    return tuple(value) if value else (Complaint.REWORK, Complaint.REFUND)


def performance_for(handyman, period='week', today=None):
    first, after, label = period_bounds(period, today)
    start, end = _aware(first), _aware(after)
    jobs = Job.objects.filter(handyman=handyman)

    # Jobs completed in the period, with every visit recorded for them
    completed = list(jobs.filter(status=Job.COMPLETED, completed_at__gte=start, completed_at__lt=end)
                     .prefetch_related('time_logs'))
    totals, one_visit, one_visit_of = [], 0, 0
    time_excluded = visit_excluded = 0
    invalid_visits = 0
    for job in completed:
        logs = list(job.time_logs.all())
        good = [v for v in logs if _is_valid(v)]
        invalid_visits += len(logs) - len(good)
        if len(good) == len(logs) and logs:
            totals.append(sum((v.clocked_out_at - v.arrived_at for v in good), timedelta()))
        else:
            time_excluded += 1                              # no visits, or some invalid: no trustworthy total
        if not logs or (len(logs) == 1 and not good):
            visit_excluded += 1                             # nothing recorded, or one visit that cannot be trusted
        else:
            one_visit_of += 1
            one_visit += len(logs) == 1
    avg_time = sum(totals, timedelta()) / len(totals) if totals else None

    # On-time arrival: the first visit of each job, found over all of its visits, then placed in the period
    grace = timedelta(minutes=grace_minutes())
    on_time = late = arrival_excluded = 0
    first_visits = {}
    candidate_jobs = set(TimeLog.objects.filter(job__handyman=handyman, arrived_at__gte=start, arrived_at__lt=end)
                         .values_list('job_id', flat=True))
    for visit in (TimeLog.objects.filter(job_id__in=candidate_jobs, arrived_at__isnull=False)
                  .select_related('job').order_by('arrived_at', 'pk')):
        first_visits.setdefault(visit.job_id, visit)
    for visit in first_visits.values():
        if not (start <= visit.arrived_at < end):
            continue                                        # the first visit was in another period
        if visit.job.scheduled_start is None:
            arrival_excluded += 1                           # no booked slot to compare with
        elif visit.arrived_at <= visit.job.scheduled_start + grace:
            on_time += 1
        else:
            late += 1
    arrivals = on_time + late

    # Responses given in the period
    # ENDED: he accepted, then left or the request ended. Still an acceptance (review of 23 Dec)
    took = (ServiceRequestAssignment.STATUS_ACCEPTED, ServiceRequestAssignment.STATUS_ENDED)
    answers = ServiceRequestAssignment.objects.filter(
        handyman=handyman, status__in=took + (ServiceRequestAssignment.STATUS_REJECTED,))
    answered = list(answers.filter(responded_at__gte=start, responded_at__lt=end))
    untimed_answers = answers.filter(responded_at__isnull=True).count()     # answered, but when is not recorded
    accepted = sum(a.status in took for a in answered)
    gaps = [a.responded_at - a.sent_at for a in answered if a.sent_at and a.responded_at >= a.sent_at]
    bad_gaps = len(answered) - len(gaps)
    avg_gap = sum(gaps, timedelta()) / len(gaps) if gaps else None
    # Response rate: of the requests offered in the period (not withdrawn by the office), how many were answered
    offers = ServiceRequestAssignment.objects.filter(handyman=handyman, sent_at__gte=start, sent_at__lt=end) \
        .exclude(status=ServiceRequestAssignment.STATUS_WITHDRAWN)
    offered = offers.count()
    offers_answered = offers.exclude(status=ServiceRequestAssignment.STATUS_SENT).count()

    # Cancellation: jobs given in the period, and how many of them are cancelled now
    given = jobs.filter(created_at__gte=start, created_at__lt=end)
    given_n = given.count()
    cancelled_n = given.filter(status=Job.CANCELLED).count()
    # Withdrawals in the period: each is one cancelled piece of work, unless its job is already counted above
    withdrew = ServiceRequestAssignment.objects.filter(
        Q(ended_by_role='handyman') | Q(end_reason=ServiceRequestAssignment.END_NO_QUOTATION),
        handyman=handyman, status=ServiceRequestAssignment.STATUS_ENDED, ended_at__gte=start, ended_at__lt=end)
    withdrawals = withdrew.count()
    # Older jobs have no request. A NULL inside NOT IN matches nothing, so they would hide every withdrawal
    with_job = given.filter(service_request__isnull=False).values('service_request_id')
    extra = withdrew.exclude(service_request_id__in=with_job).count()
    given_n += extra
    cancelled_n += extra

    reviews = Review.objects.filter(job__handyman=handyman, status=Review.APPROVED,
                                    created_at__gte=start, created_at__lt=end)
    rating = reviews.aggregate(avg=Avg('rating'))['avg']

    upheld = Complaint.objects.filter(
        against=handyman, status=Complaint.RESOLVED, resolved_at__gte=start, resolved_at__lt=end,
        outcome_type__in=upheld_outcomes()).count()

    return {
        'period': period if period in dict(PERIODS) else 'week', 'label': label,
        'first': first, 'last': after - timedelta(days=1), 'periods': PERIODS,
        'completed': len(completed),
        'avg_time': _label(avg_time), 'avg_time_jobs': len(totals), 'time_excluded': time_excluded,
        'invalid_visits': invalid_visits,
        'one_visit_pct': _pct(one_visit, one_visit_of), 'one_visit': one_visit, 'one_visit_of': one_visit_of,
        'visit_excluded': visit_excluded,
        'on_time_pct': _pct(on_time, arrivals), 'on_time': on_time, 'arrivals': arrivals, 'grace': grace_minutes(),
        'arrival_excluded': arrival_excluded,
        'avg_response': _label(avg_gap), 'response_n': len(gaps), 'bad_gaps': bad_gaps,
        'response_rate': _pct(offers_answered, offered), 'offered': offered, 'offers_answered': offers_answered,
        'acceptance_rate': _pct(accepted, len(answered)), 'accepted': accepted, 'answered': len(answered),
        'untimed_answers': untimed_answers,
        'cancellation_rate': _pct(cancelled_n, given_n), 'cancelled': cancelled_n, 'jobs_given': given_n,
        'withdrawals': withdrawals,
        'average_rating': round(rating, 1) if rating is not None else None, 'review_count': reviews.count(),
        'upheld_complaints': upheld, 'upheld_text': ' or '.join(upheld_outcomes()),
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
