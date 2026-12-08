from urllib.parse import urlencode

from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse

from .models import Service


def _approved_professionals(region=''):
    """Approved, active, non-suspended professionals; limited to one service area when `region` is given."""
    from accounts.models import HandymanProfile
    qs = HandymanProfile.objects.filter(
        status=HandymanProfile.STATUS_ACTIVE, user__is_active=True, user__is_suspended=False)
    if region:
        qs = qs.filter(service_areas__name__iexact=region)
    return qs.distinct()


def service_search(request):
    """JSON search used by the landing page. GET params (all optional): q, category, region.

    `region` keeps only services that at least one approved professional covers in that area.
    Each result carries `professionals` (how many approved professionals offer it, within the region
    if one was given) and `url` (the public results page, pre-filtered).
    """
    qs = Service.objects.active().search(request.GET.get('q'))
    category = (request.GET.get('category') or '').strip()
    region = (request.GET.get('region') or '').strip()
    if category:
        qs = qs.filter(category__name__iexact=category)
    pros = _approved_professionals(region)
    if region:
        qs = qs.filter(Q(handymen__in=pros) | Q(category__handymen__in=pros)).distinct()
    results = []
    for s in qs.select_related('category')[:60]:
        params = {'category': s.category.name}
        if region:
            params['region'] = region
        results.append({
            'id': s.pk, 'name': s.name, 'category': s.category.name,
            'description': s.description,
            'professionals': pros.filter(Q(services=s) | Q(categories=s.category)).distinct().count(),
            'url': f"{reverse('services:results')}?{urlencode(params)}",
        })
    return JsonResponse({'results': results})


def service_results(request):
    """Public page: approved professionals filtered by category, area and skill (all optional GET params)."""
    from accounts.models import HandymanProfile
    from .models import ServiceArea, ServiceCategory, Skill

    category = request.GET.get('category', '').strip()
    region = request.GET.get('region', '').strip()
    q = request.GET.get('q', '').strip()
    no_match = False
    if q and not category:
        # a free-text search from the landing page: use the category of the best matching service
        match = Service.objects.active().search(q).select_related('category').first()
        category = match.category.name if match else ''
        no_match = match is None
    skills_sel = request.GET.getlist('skill')
    areas_sel = request.GET.getlist('area')
    qs = HandymanProfile.objects.filter(status=HandymanProfile.STATUS_ACTIVE, user__is_active=True, user__is_suspended=False).select_related('user')
    if category:
        qs = qs.filter(categories__name__iexact=category)
    if region:
        qs = qs.filter(service_areas__name__iexact=region)
    if skills_sel:
        qs = qs.filter(skills__name__in=skills_sel)
    if areas_sel:
        qs = qs.filter(service_areas__name__in=areas_sel)
    if no_match:
        qs = qs.none()
    qs = qs.distinct()
    pros = []
    for p in qs[:30]:
        name = p.user.get_full_name() or p.user.username
        parts = name.split()
        pros.append({'id': p.user_id, 'name': name, 'initials': ''.join(w[0] for w in (parts[:1] + parts[-1:])).upper()[:2],
                     'summary': p.bio or 'Verified professional on HandyConnect.', 'verified': True})
    cat_obj = ServiceCategory.objects.filter(name__iexact=category).first()
    skills = Skill.objects.filter(is_active=True, **({'category': cat_obj} if cat_obj else {}))
    return render(request, 'services/service_results.html', {
        'category': category, 'region': region, 'f': request.GET, 'professionals': pros, 'total': len(pros), 'shown': len(pros),
        'categories': list(ServiceCategory.objects.filter(is_active=True).values_list('name', flat=True)),
        'regions': list(ServiceArea.objects.filter(is_active=True).values_list('name', flat=True)),
        'skills': [{'label': s.name, 'checked': s.name in skills_sel} for s in skills],
        'areas': [{'label': a.name, 'checked': a.name in areas_sel} for a in ServiceArea.objects.filter(is_active=True)]})
