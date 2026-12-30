from django.core.exceptions import ObjectDoesNotExist


def _photo_url(user):
    """The handyman's photo for the top bar, or ''. Nobody else has one, so nobody else costs a query."""
    if getattr(user, 'role', '') != 'handyman':
        return ''
    try:
        return user.handyman_profile.photo_url
    except ObjectDoesNotExist:
        return ''


def handyman_user(request):
    """Adds the logged-in person's name, initials and photo to every template (hc_uid, hc_name, hc_first, hc_initials,
    hc_photo)."""
    u = getattr(request, 'user', None)
    if not u or not u.is_authenticated:
        return {}
    name = (u.get_full_name() or u.get_username() or '').strip().split('@')[0]
    parts = name.replace('.', ' ').replace('_', ' ').split()
    return {
        'hc_uid': u.pk,
        'hc_name': ' '.join(p.title() for p in parts) or 'User',
        'hc_first': parts[0].title() if parts else 'there',
        'hc_initials': ''.join(p[0] for p in parts[:2]).upper() or 'U',
        'hc_photo': _photo_url(u),
    }
