"""Which handymen can be offered a request. Shared by the request pages and the workflow.

A customer sees a handyman who is approved, subscribed, taking new jobs (not paused), below the job limit, right for the
service, and who usually works on the preferred day. An administrator who reassigns a job also sees the handymen at the
limit and those who usually work on other days, marked as such: other_handymen(sr, for_admin=True).

A list of requests wraps its view in @one_pool(), so the handymen are read once for the whole page."""
from contextlib import contextmanager
from contextvars import ContextVar

from django.db.models import Avg, Count, Q
from django.utils import timezone

from accounts.models import HandymanProfile
from jobs.models import Job
from services.models import ServiceCategory
from payments.subscriptions import has_active_subscription, subscribed_handymen
from reviews.models import Review

from .models import ServiceRequest, ServiceRequestAssignment


def available_on(availability, day):
    """True when a handyman who usually works `availability` can be asked for `day` (a date).
    'On request' means they agree each job themselves, so no date is ruled out. A preferred day that has passed rules
    nobody out either: the handyman proposes the real date."""
    if day is None or day < timezone.localdate():
        return True
    if availability == HandymanProfile.WEEKDAYS:
        return day.weekday() < 5
    if availability == HandymanProfile.WEEKENDS:
        return day.weekday() >= 5
    return True


def open_job_counts():
    """{handyman id: open jobs}. A request the handyman accepted and that is not booked yet counts,
    and so does every job that is not finished (assigned, in progress or on hold). Call it once for a list."""
    counts = {}
    jobs = Job.objects.filter(status__in=Job.OPEN_STATUSES).values('handyman').annotate(n=Count('pk'))
    waiting = (ServiceRequestAssignment.objects
               .filter(status=ServiceRequestAssignment.STATUS_ACCEPTED,
                       service_request__status=ServiceRequest.STATUS_ASSIGNED)
               .values('handyman').annotate(n=Count('service_request', distinct=True)))
    for rows in (jobs, waiting):
        for row in rows:
            counts[row['handyman']] = counts.get(row['handyman'], 0) + row['n']
    return counts


def job_limit():
    """The most open jobs one handyman can hold (None: no limit), from the Settings page."""
    from site_settings.values import current
    return current().handyman_job_limit


def job_limit_reached(handyman):
    limit = job_limit()
    return bool(limit) and open_job_counts().get(handyman.pk, 0) >= limit


_pool = ContextVar('handyman_pool', default=None)


@contextmanager
def one_pool():
    """Read the handymen once while a list of requests is worked out. Only for pages that change nothing."""
    token = _pool.set({} if _pool.get() is None else _pool.get())
    try:
        yield
    finally:
        _pool.reset(token)


def _from_pool(key, read):
    pool = _pool.get()
    if pool is None:
        return read()
    if key not in pool:
        pool[key] = read()
    return pool[key]


def was_asked(sr, handyman):
    """True when this handyman cannot be asked again: he has the offer now, accepted it, declined it or left the job.
    An offer that was only taken back before he answered does not count (constraint one_handyman_offer_per_request)."""
    return sr.handyman_responses.filter(handyman=handyman, status__in=ServiceRequestAssignment.ASKED).exists()


def not_paused():
    """Filter for HandymanProfile: the handymen who take new jobs. Same rule as HandymanProfile.is_paused."""
    return Q(paused=False) | Q(paused_until__lte=timezone.localdate())


def is_paused(handyman):
    return HandymanProfile.objects.filter(user=handyman).exclude(not_paused()).exists()


def refusal(handyman):
    """Why this handyman cannot be sent a new request now, in a sentence ('' when he can). An offer that is already
    with him is not affected by a pause: he can still accept it."""
    if forward_block(handyman):
        return 'That handyman cannot take new requests. Choose another one.'
    if is_paused(handyman):
        return 'That handyman is not taking new jobs right now. Choose another one.'
    if job_limit_reached(handyman):
        return 'That handyman is fully booked right now. Choose another one.'
    return ''


def forward_block(handyman):
    """Why a request cannot be sent to this handyman ('' when it can): not approved, or no paid subscription."""
    if handyman is None:
        return 'none'
    if not (handyman.is_active and not getattr(handyman, 'is_suspended', False)
            and HandymanProfile.objects.filter(user=handyman, status=HandymanProfile.STATUS_ACTIVE).exists()):
        return 'approval'
    return '' if has_active_subscription(handyman) else 'subscription'


def eligible_profiles():
    """Approved, active, not suspended, subscribed and not paused."""
    return HandymanProfile.objects.filter(
        not_paused(), status=HandymanProfile.STATUS_ACTIVE, user__in=subscribed_handymen(), user__is_suspended=False)


def handyman_choices(include_full=False):
    """Eligible handymen as the pickers show them, best rated first (dashboard.ranking.rank).
    The page narrows this list to the chosen category and region. include_full: also those at the job limit."""
    approved = Q(user__handyman_jobs__review__status=Review.APPROVED)
    profiles = (eligible_profiles()
                .annotate(rating=Avg('user__handyman_jobs__review__rating', filter=approved),
                          reviews=Count('user__handyman_jobs__review', filter=approved),
                          jobs=Count('user__handyman_jobs', filter=Q(user__handyman_jobs__status=Job.COMPLETED), distinct=True))
                .select_related('user').prefetch_related('categories', 'service_areas'))
    limit, open_jobs = job_limit(), open_job_counts()
    choices = []
    for p in profiles:
        full = bool(limit) and open_jobs.get(p.user_id, 0) >= limit
        if full and not include_full:
            continue                                    # fully booked: not offered to customers
        name = p.user.get_full_name() or p.user.username
        words = name.split()
        choices.append({'id': str(p.user_id), 'user': p.user, 'name': name,
                        'initials': ''.join(w[0] for w in (words[:1] + words[1:][-1:])).upper(),
                        'photo': p.photo_url, 'availability': p.get_availability_display(),
                        'availability_code': p.availability,
                        'full': full, 'open_jobs': open_jobs.get(p.user_id, 0),
                        'experience': p.years_experience,
                        'bio': p.bio, 'rating': p.rating, 'reviews': p.reviews, 'jobs': p.jobs,
                        'categories': [c.name for c in p.categories.all()],
                        'regions': [a.name for a in p.service_areas.all()]})
    from dashboard.ranking import rank          # local import avoids a circular import
    return rank(choices)


def other_handymen(sr, for_admin=False):
    """Eligible handymen who can still be asked for this request (was_asked), for its category and preferred day.
    A request with an old free-text category matches no list entry, so every eligible handyman is
    offered for it. for_admin: see the top of this file."""
    asked = {str(a.handyman_id) for a in sr.handyman_responses.all() if a.status in ServiceRequestAssignment.ASKED}
    choices = [{**c, 'off_day': not available_on(c['availability_code'], sr.preferred_date)}
               for c in _from_pool(('choices', for_admin), lambda: handyman_choices(include_full=for_admin))
               if c['id'] not in asked]
    if not for_admin:
        choices = [c for c in choices if not c['off_day']]
    category = sr.service_category or 'Any'
    if category in _from_pool('categories', lambda: set(ServiceCategory.objects.values_list('name', flat=True))):
        return [c for c in choices if category in c['categories']]
    return [{**c, 'categories': c['categories'] + [category]} for c in choices]
