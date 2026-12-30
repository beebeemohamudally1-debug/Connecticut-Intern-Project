"""Which handymen can be offered a request. Shared by the request pages and the workflow."""
from django.db.models import Avg, Count, Q

from accounts.models import HandymanProfile
from jobs.models import Job
from services.models import ServiceCategory
from payments.subscriptions import has_active_subscription, subscribed_handymen
from reviews.models import Review


def available_on(availability, day):
    """True when a handyman who usually works `availability` can be asked for `day` (a date).
    'On request' means they agree each job themselves, so no date is ruled out."""
    if day is None:
        return True
    if availability == HandymanProfile.WEEKDAYS:
        return day.weekday() < 5
    if availability == HandymanProfile.WEEKENDS:
        return day.weekday() >= 5
    return True


def open_job_counts():
    """{handyman id: open jobs}. A request the handyman accepted and that is not booked yet counts,
    and so does every job that is not finished (assigned, in progress or on hold)."""
    from jobs.models import Job
    from .models import ServiceRequest, ServiceRequestAssignment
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


def forward_block(handyman):
    """Why a request cannot be sent to this handyman ('' when it can): not approved, or no paid subscription."""
    if handyman is None:
        return 'none'
    if not (handyman.is_active and not getattr(handyman, 'is_suspended', False)
            and HandymanProfile.objects.filter(user=handyman, status=HandymanProfile.STATUS_ACTIVE).exists()):
        return 'approval'
    return '' if has_active_subscription(handyman) else 'subscription'


def eligible_profiles():
    """Approved, active, not suspended and subscribed."""
    return HandymanProfile.objects.filter(
        status=HandymanProfile.STATUS_ACTIVE, user__in=subscribed_handymen(), user__is_suspended=False)


def handyman_choices():
    """Eligible handymen as the pickers show them, best rated first (dashboard.ranking.rank).
    The page narrows this list to the chosen category and region."""
    approved = Q(user__handyman_jobs__review__status=Review.APPROVED)
    profiles = (eligible_profiles()
                .annotate(rating=Avg('user__handyman_jobs__review__rating', filter=approved),
                          reviews=Count('user__handyman_jobs__review', filter=approved),
                          jobs=Count('user__handyman_jobs', filter=Q(user__handyman_jobs__status=Job.COMPLETED), distinct=True))
                .select_related('user').prefetch_related('categories', 'service_areas'))
    limit, open_jobs = job_limit(), open_job_counts()
    choices = []
    for p in profiles:
        if limit and open_jobs.get(p.user_id, 0) >= limit:
            continue                                    # fully booked: not offered to customers
        name = p.user.get_full_name() or p.user.username
        words = name.split()
        choices.append({'id': str(p.user_id), 'user': p.user, 'name': name,
                        'initials': ''.join(w[0] for w in (words[:1] + words[1:][-1:])).upper(),
                        'photo': p.photo_url, 'availability': p.get_availability_display(),
                        'availability_code': p.availability,
                        'experience': p.years_experience,
                        'bio': p.bio, 'rating': p.rating, 'reviews': p.reviews, 'jobs': p.jobs,
                        'categories': [c.name for c in p.categories.all()],
                        'regions': [a.name for a in p.service_areas.all()]})
    from dashboard.ranking import rank          # local import avoids a circular import
    return rank(choices)


def other_handymen(sr):
    """Eligible handymen who have not been offered this request yet, for its category and preferred day.
    A request with an old free-text category matches no list entry, so every eligible handyman is
    offered for it."""
    offered = {str(pk) for pk in sr.handyman_responses.values_list('handyman_id', flat=True)}
    choices = [c for c in handyman_choices() if c['id'] not in offered
               and available_on(c['availability_code'], sr.preferred_date)]
    category = sr.service_category or 'Any'
    if ServiceCategory.objects.filter(name=category).exists():
        return [c for c in choices if category in c['categories']]
    return [{**c, 'categories': c['categories'] + [category]} for c in choices]