from functools import wraps
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.views.defaults import permission_denied


def role_required(*allowed_roles):
    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapper(request, *args, **kwargs):
            user = request.user

            if 'admin' in allowed_roles:
                allowed = (
                    user.is_staff
                    and (
                        user.is_superuser
                        or user.role == 'admin'
                    )
                )
            else:
                allowed = user.role in allowed_roles

            if not allowed:
                # A script gets data it can read; a person gets the 403 page, with a way back
                if 'application/json' in request.headers.get('Accept', ''):
                    return JsonResponse(
                        {'error': 'Access denied'},
                        status=403
                    )
                return permission_denied(request, PermissionDenied())

            return view_func(request, *args, **kwargs)

        return wrapper

    return decorator
