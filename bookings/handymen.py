"""Which handymen can be offered a request. Shared by the request pages and the workflow."""
from django.db.models import Avg, Count, Q

from accounts.models import HandymanProfile
from jobs.models import Job
from services.models import ServiceCategory
from payments.subscriptions import has_active_subscription, subscribed_handymen
from reviews.models import Review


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
    """Eligible handymen as the pickers show them, best rated first (dashboard.performance.rank).
    The page narrows this list to the chosen category and region."""
    approved = Q(user__handyman_jobs__review__status=Review.APPROVED)
    profiles = (eligible_profiles()
                .annotate(rating=Avg('user__handyman_jobs__review__rating', filter=approved),
                          reviews=Count('user__handyman_jobs__review', filter=approved),
                          jobs=Count('user__handyman_jobs', filter=Q(user__handyman_jobs__status=Job.COMPLETED), distinct=True))
                .select_related('user').prefetch_related('categories', 'service_areas'))
    choices = []
    for p in profiles:
        name = p.user.get_full_name() or p.user.username
        words = name.split()
        choices.append({'id': str(p.user_id), 'user': p.user, 'name': name,
                        'initials': ''.join(w[0] for w in (words[:1] + words[1:][-1:])).upper(),
                        'photo': p.photo_url, 'availability': p.get_availability_display(),
                        'experience': p.years_experience,
                        'bio': p.bio, 'rating': p.rating, 'reviews': p.reviews, 'jobs': p.jobs,
                        'categories': [c.name for c in p.categories.all()],
                        'regions': [a.name for a in p.service_areas.all()]})
    from dashboard.performance import rank          # local import avoids a circular import
    return rank(choices)


def other_handymen(sr):
    """Eligible handymen who have not been offered this request yet, for its category. A request with an
    old free-text category matches no list entry, so every eligible handyman is offered for it."""
    offered = {str(pk) for pk in sr.handyman_responses.values_list('handyman_id', flat=True)}
    choices = [c for c in handyman_choices() if c['id'] not in offered]
    category = sr.service_category or 'Any'
    if ServiceCategory.objects.filter(name=category).exists():
        return [c for c in choices if category in c['categories']]
    return [{**c, 'categories': c['categories'] + [category]} for c in choices]
