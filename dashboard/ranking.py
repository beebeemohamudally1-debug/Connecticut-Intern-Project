"""The order of every list of handymen a customer or administrator chooses from, and the weekly chart of the
Performance page. The measures themselves come from dashboard/performance.py, the one place they are worked out.

    rank(rows)        -> the rows sorted (bookings.handymen.handyman_choices, the reassign page)
    ranking_label()   -> how the lists are sorted, in words, for the pages that show it
    weekly_jobs(user) -> [{start, end, jobs, height, now}], the completed jobs of the last 12 weeks

HANDYMAN_RANKING_MODE in settings: 'stars' (default) = star rating first, then number of reviews, then name.
'score' = a combined score: 60% rating, 20% response rate, 20% on-time arrival, with this month's response rate and
on-time arrival from dashboard/performance.py. A rating with few reviews is pulled toward the average, and a missing
measure counts as the average, so new handymen are not punished."""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.utils import timezone

from jobs.models import Job

STARS, SCORE = 'stars', 'score'
WEIGHTS = {'rating': 0.6, 'response': 0.2, 'on_time': 0.2}
PRIOR_REVIEWS = 5           # a rating with few reviews is pulled toward the average, as if it had this many more
SCORE_PERIOD = 'month'      # the period of dashboard/performance.py the score reads
WEEKS = 12


def ranking_mode():
    """'stars' (the default), or 'score' when HANDYMAN_RANKING_MODE is set to it."""
    return SCORE if getattr(settings, 'HANDYMAN_RANKING_MODE', STARS) == SCORE else STARS


def ranking_label():
    return ('a combined score: 60% rating, 20% response rate, 20% on-time arrival' if ranking_mode() == SCORE
            else 'star rating first, then number of reviews, then name')


def _average(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def _scores(rows, today=None):
    """{user id: score from 0 to 1}. rows: dicts with user, rating and reviews (all approved reviews)."""
    from .performance import performance_for
    stats = {r['user'].pk: performance_for(r['user'], SCORE_PERIOD, today) for r in rows}
    reviews = sum(r['reviews'] for r in rows)
    mean = sum((r['rating'] or 0) * r['reviews'] for r in rows) / reviews if reviews else 0
    share = lambda value: None if value is None else value / 100        # performance.py gives whole percentages
    response = _average(share(s['response_rate']) for s in stats.values()) or 0
    on_time = _average(share(s['on_time_pct']) for s in stats.values()) or 0
    scores = {}
    for r in rows:
        s = stats[r['user'].pk]
        rating = ((r['rating'] or 0) * r['reviews'] + mean * PRIOR_REVIEWS) / (r['reviews'] + PRIOR_REVIEWS)
        mine_response, mine_on_time = share(s['response_rate']), share(s['on_time_pct'])
        scores[r['user'].pk] = (WEIGHTS['rating'] * rating / 5
                                + WEIGHTS['response'] * (response if mine_response is None else mine_response)
                                + WEIGHTS['on_time'] * (on_time if mine_on_time is None else mine_on_time))
    return scores


def rank(rows):
    """Sort handymen for a list. rows: dicts with user, name, rating and reviews (bookings.handymen)."""
    if ranking_mode() == SCORE and rows:
        scores = _scores(rows)
        return sorted(rows, key=lambda r: (-scores[r['user'].pk], -(r['rating'] or 0), r['name'].lower()))
    return sorted(rows, key=lambda r: (-(r['rating'] or 0), -r['reviews'], r['name'].lower()))


def weekly_jobs(user, weeks=WEEKS, now=None):
    """Completed jobs of each week, oldest first: {start, end, jobs, height (percent of the best week), now}."""
    today = timezone.localdate(now) if now else timezone.localdate()
    monday = today - timedelta(days=today.weekday())
    starts = [monday - timedelta(weeks=n) for n in range(weeks - 1, -1, -1)]
    counts = dict.fromkeys(starts, 0)
    first = timezone.make_aware(datetime.combine(starts[0], time()))
    for done in Job.objects.filter(handyman=user, status=Job.COMPLETED, completed_at__gte=first
                                   ).values_list('completed_at', flat=True):
        day = timezone.localtime(done).date()
        start = day - timedelta(days=day.weekday())
        if start in counts:
            counts[start] += 1
    best = max(counts.values()) or 1
    return [{'start': s, 'end': s + timedelta(days=6), 'jobs': n, 'height': round(n / best * 100), 'now': s == monday}
            for s, n in counts.items()]
