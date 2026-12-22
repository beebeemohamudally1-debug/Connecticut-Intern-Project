"""How a handyman is doing, from the records the site already has. Nothing is saved: every number is worked out when
a page opens, so it can always be checked by hand.

    performance_of(user)          -> Performance, for one handyman
    performance_for([user ids])   -> {user id: Performance}, with the same few queries for one or for fifty
    weekly_jobs(user)             -> [(Monday, completed jobs)], the last 12 weeks
    rank(rows)                    -> the order of every list of handymen a customer or administrator chooses from

The period is the last PERIOD_DAYS days. The star rating uses every approved review. A percentage needs at least
MIN_RECORDS records: below that the pages say "Not enough data yet", never 0%."""
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db.models import Avg, Count, Min, Q
from django.utils import timezone

from bookings.models import ServiceRequestAssignment as Offer
from complaints.models import Complaint
from jobs.models import Job
from reviews.models import Review

PERIOD_DAYS = 90
MIN_RECORDS = 3
ON_TIME_MINUTES = 15             # clocked in at most this long after the planned start
NOT_ENOUGH = 'Not enough data yet'
WEEKS = 12


def duration_text(value):
    """'3 h 15 min', '2 days 4 h', 'Under 1 min'."""
    minutes = round(value.total_seconds() / 60)
    if minutes < 1:
        return 'Under 1 min'
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    parts = [f'{days} day{"" if days == 1 else "s"}'] if days else []
    if hours:
        parts.append(f'{hours} h')
    if minutes and not days:
        parts.append(f'{minutes} min')
    return ' '.join(parts)


def _plural(number, word):
    return f'{number} {word}{"" if number == 1 else "s"}'


@dataclass
class Performance:
    """The counts behind every measure. The properties turn them into what the pages show."""
    jobs_week: int = 0
    jobs_month: int = 0
    rating: float = None                  # average of the approved reviews
    reviews: int = 0
    offers_answered: int = 0
    offers_counted: int = 0               # answered, or left without an answer past the limit
    response_times: list = field(default_factory=list)
    work_times: list = field(default_factory=list)       # time on site of each completed job that recorded it
    arrivals: int = 0
    arrivals_on_time: int = 0
    accepted: int = 0
    left: int = 0                         # withdrew after accepting
    no_shows: int = 0
    upheld: int = 0                       # complaints decided for the customer

    # ---- as a share between 0 and 1, or None while there are too few records
    @staticmethod
    def _share(part, whole):
        return part / whole if whole >= MIN_RECORDS else None

    @property
    def response_rate(self):
        return self._share(self.offers_answered, self.offers_counted)

    @property
    def on_time_rate(self):
        return self._share(self.arrivals_on_time, self.arrivals)

    @property
    def broken_rate(self):
        return self._share(self.left + self.no_shows, self.accepted)

    @property
    def response_time(self):
        return sum(self.response_times, timedelta()) / len(self.response_times) if self.response_times else None

    @property
    def completion_time(self):
        return sum(self.work_times, timedelta()) / len(self.work_times) if self.work_times else None

    # ---- what the pages show
    def _percent(self, key, label, share, detail, how, good_low=False):
        percent = None if share is None else round(share * 100)
        return {'key': key, 'label': label, 'value': NOT_ENOUGH if percent is None else f'{percent}%',
                'detail': detail, 'how': how, 'percent': percent, 'empty': percent is None, 'good_low': good_low}

    def _plain(self, key, label, value, detail, how, empty=False):
        return {'key': key, 'label': label, 'value': value, 'detail': detail, 'how': how, 'percent': None, 'empty': empty}

    @property
    def measures(self):
        """Every measure, in the order of the Performance page: {key, label, value, detail, how, percent, empty}."""
        hours = settings.HANDYMAN_RESPONSE_HOURS
        broken = self.left + self.no_shows
        return {m['key']: m for m in [
            self._plain('week', 'Jobs this week', str(self.jobs_week), 'Completed since Monday',
                        'Jobs you submitted as completed since Monday.'),
            self._plain('month', 'Jobs this month', str(self.jobs_month), 'Completed since the 1st',
                        'Jobs you submitted as completed since the first day of the month.'),
            self._plain('completion', 'Average completion time',
                        duration_text(self.completion_time) if self.work_times else NOT_ENOUGH,
                        f'From {_plural(len(self.work_times), "job")}' if self.work_times else 'No completed job with recorded time',
                        'The time between clocking in and out, added up for each completed job, then averaged. Jobs '
                        'with no recorded time are left out.', empty=not self.work_times),
            self._plain('rating', 'Average rating', f'{self.rating:.1f} out of 5' if self.reviews else 'No reviews yet',
                        _plural(self.reviews, 'review') if self.reviews else 'Customers can review a finished job',
                        'The average of every customer review the administrator approved, not only the recent ones.',
                        empty=not self.reviews),
            self._plain('complaints', 'Complaints upheld', str(self.upheld) if self.upheld else 'None',
                        f'In the last {PERIOD_DAYS} days',
                        'Complaints against you where the administrator decided on rework or a refund.'),
            self._percent('response', 'Response rate', self.response_rate,
                          f'{self.offers_answered} of {_plural(self.offers_counted, "request")} answered',
                          f'Requests you accepted or declined, out of those you answered or left for more than {hours} '
                          'hours. New requests and requests taken back earlier do not count.'),
            self._plain('response_time', 'Average response time',
                        duration_text(self.response_time) if self.response_times else NOT_ENOUGH,
                        f'From {_plural(len(self.response_times), "answer")}' if self.response_times else 'No request answered yet',
                        'The time from receiving a request to answering it.', empty=not self.response_times),
            self._percent('on_time', 'On-time arrival', self.on_time_rate,
                          f'{self.arrivals_on_time} of {_plural(self.arrivals, "job")}',
                          f'Jobs where you clocked in for the first time no later than {ON_TIME_MINUTES} minutes after the '
                          'planned start.'),
            self._percent('left', 'Withdrawals and no-shows', self.broken_rate,
                          f'{broken} of {_plural(self.accepted, "accepted job")}',
                          'Jobs you accepted and then withdrew from, or did not show up for. Jobs the customer cancelled '
                          'do not count against you. Lower is better.', good_low=True),
        ]}


def _midnight(day):
    return timezone.make_aware(datetime.combine(day, time()))


def performance_for(handymen, now=None):
    ids = [getattr(h, 'pk', h) for h in handymen]
    now = now or timezone.now()
    today = timezone.localtime(now).date()
    since = now - timedelta(days=PERIOD_DAYS)
    week, month = _midnight(today - timedelta(days=today.weekday())), _midnight(today.replace(day=1))
    out = {pk: Performance() for pk in ids}

    done = Job.objects.filter(handyman__in=ids, status=Job.COMPLETED, completed_at__gte=min(since, week, month),
                              completed_at__lte=now).prefetch_related('time_logs')
    for job in done:
        p = out[job.handyman_id]
        p.jobs_week += job.completed_at >= week
        p.jobs_month += job.completed_at >= month
        if job.completed_at >= since and job.time_taken is not None:
            p.work_times.append(job.time_taken)

    for row in (Review.objects.filter(job__handyman__in=ids, status=Review.APPROVED).values('job__handyman')
                .annotate(average=Avg('rating'), number=Count('pk')).order_by()):
        p = out[row['job__handyman']]
        p.rating, p.reviews = row['average'], row['number']

    limit = timedelta(hours=settings.HANDYMAN_RESPONSE_HOURS)
    for o in (Offer.objects.filter(handyman__in=ids).filter(Q(sent_at__gte=since) | Q(responded_at__gte=since))
              .only('handyman_id', 'status', 'sent_at', 'responded_at', 'ended_at', 'ended_by_role', 'end_reason')):
        p = out[o.handyman_id]
        if o.sent_at >= since:
            if o.responded_at:
                p.offers_answered += 1
                p.offers_counted += 1
                p.response_times.append(max(o.responded_at - o.sent_at, timedelta()))
            elif (o.ended_at or now) - o.sent_at > limit and (o.status == Offer.STATUS_SENT or o.ended_at):
                p.offers_counted += 1              # nobody answered in time, or it was taken back after the limit
        if o.responded_at and o.responded_at >= since and o.status in (Offer.STATUS_ACCEPTED, Offer.STATUS_ENDED):
            p.accepted += 1
            if o.status == Offer.STATUS_ENDED:
                if o.end_reason == Offer.END_NO_SHOW:
                    p.no_shows += 1
                elif o.ended_by_role == 'handyman':
                    p.left += 1

    grace = timedelta(minutes=ON_TIME_MINUTES)
    for job in (Job.objects.filter(handyman__in=ids, scheduled_start__isnull=False)
                .annotate(arrived=Min('time_logs__arrived_at')).filter(arrived__gte=since, arrived__lte=now)
                .values('handyman_id', 'scheduled_start', 'arrived')):
        p = out[job['handyman_id']]
        p.arrivals += 1
        p.arrivals_on_time += job['arrived'] <= job['scheduled_start'] + grace

    for row in (Complaint.objects.filter(against__in=ids, status=Complaint.RESOLVED, resolved_at__gte=since,
                                         outcome_type__in=[Complaint.REWORK, Complaint.REFUND])
                .values('against').annotate(number=Count('pk')).order_by()):
        out[row['against']].upheld = row['number']
    return out


def performance_of(user, now=None):
    return performance_for([user], now)[user.pk]


def weekly_jobs(user, weeks=WEEKS, now=None):
    """Completed jobs of each week, oldest first: {start, end, jobs, height (percent of the best week), now}."""
    today = timezone.localtime(now or timezone.now()).date()
    monday = today - timedelta(days=today.weekday())
    starts = [monday - timedelta(weeks=n) for n in range(weeks - 1, -1, -1)]
    counts = dict.fromkeys(starts, 0)
    for done in Job.objects.filter(handyman=user, status=Job.COMPLETED, completed_at__gte=_midnight(starts[0])
                                   ).values_list('completed_at', flat=True):
        day = timezone.localtime(done).date()
        start = day - timedelta(days=day.weekday())
        if start in counts:
            counts[start] += 1
    best = max(counts.values()) or 1
    return [{'start': s, 'end': s + timedelta(days=6), 'jobs': n, 'height': round(n / best * 100), 'now': s == monday}
            for s, n in counts.items()]


# ------------------------------------------------------------------ ranking
STARS, SCORE = 'stars', 'score'
WEIGHTS = {'rating': 0.6, 'response': 0.2, 'on_time': 0.2}
PRIOR_REVIEWS = 5           # a rating with few reviews is pulled toward the average, as if it had this many more


def ranking_mode():
    """'stars' (the default), or 'score' when HANDYMAN_RANKING_MODE is set to it."""
    return SCORE if getattr(settings, 'HANDYMAN_RANKING_MODE', STARS) == SCORE else STARS


def ranking_label():
    return ('a combined score: 60% rating, 20% response rate, 20% on-time arrival' if ranking_mode() == SCORE
            else 'star rating first, then number of reviews, then name')


def _average(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _scores(rows):
    """{user id: score from 0 to 1}. A missing measure counts as the average, so new handymen are not punished."""
    stats = performance_for([r['user'] for r in rows])
    reviews = sum(p.reviews for p in stats.values())
    mean = sum(p.rating * p.reviews for p in stats.values() if p.reviews) / reviews if reviews else 0
    response, on_time = (_average(getattr(p, name) for p in stats.values()) or 0 for name in ('response_rate', 'on_time_rate'))
    scores = {}
    for pk, p in stats.items():
        rating = ((p.rating or 0) * p.reviews + mean * PRIOR_REVIEWS) / (p.reviews + PRIOR_REVIEWS)
        scores[pk] = (WEIGHTS['rating'] * rating / 5
                      + WEIGHTS['response'] * (response if p.response_rate is None else p.response_rate)
                      + WEIGHTS['on_time'] * (on_time if p.on_time_rate is None else p.on_time_rate))
    return scores


def rank(rows):
    """Sort handymen for a list. rows: dicts with user, name, rating and reviews (bookings.handymen)."""
    if ranking_mode() == SCORE and rows:
        scores = _scores(rows)
        return sorted(rows, key=lambda r: (-scores[r['user'].pk], -(r['rating'] or 0), r['name'].lower()))
    return sorted(rows, key=lambda r: (-(r['rating'] or 0), -r['reviews'], r['name'].lower()))
