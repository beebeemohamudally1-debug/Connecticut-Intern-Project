"""Template context shared by the public pages (landing page, policies, help, results)."""
from django.urls import reverse


def public_nav(request):
    """`nav_dashboard_url`: where the signed-in user's own area is, so the public nav can offer "My account".

    Empty for visitors. The destination is the same one the login screen uses for each role.
    """
    user = getattr(request, 'user', None)
    if not user or not user.is_authenticated:
        return {'nav_dashboard_url': ''}
    from .views import _landing
    try:
        return {'nav_dashboard_url': reverse(_landing(user))}
    except Exception:  # never let the public nav break a page
        return {'nav_dashboard_url': ''}
