def handyman_user(request):
    """Adds the logged-in person's name and initials to every template (hc_uid, hc_name, hc_first, hc_initials)."""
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
    }
