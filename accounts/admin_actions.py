from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_POST

from dashboard.permissions import role_required

from .row_actions import back, open_work

User = get_user_model()


def _target(request, pk):
    """The customer or handyman an administrator acts on. Never an administrator, never yourself."""
    user = get_object_or_404(User, pk=pk, role__in=('customer', 'handyman'),
                             is_staff=False, is_superuser=False)
    if user.pk == request.user.pk:
        raise Http404
    return user


def _back(request, user):
    """The list the row action came from (?next=), else the person's page."""
    name = 'accounts_admin:handyman_profile' if user.role == 'handyman' else 'accounts_admin:customer_detail'
    return back(request, name, user.pk)


def _name(user):
    return user.get_full_name() or user.username


def _pending_review(user):
    """A handyman whose registration is still waiting for the administrator: decide it (approve or reject)
    on Registration Verification instead of suspending or deleting an account nobody has looked at yet."""
    from .models import HandymanProfile
    return (user.role == 'handyman'
            and HandymanProfile.objects.filter(user=user, status=HandymanProfile.STATUS_PENDING).exists())


def user_blockers(user, action, work=None):
    """Why the action cannot be done now ([] = it can). Suspend only refuses a registration not reviewed yet:
    open work is shown as a warning, since an account sometimes has to be stopped at once.
    work: open_work(user) when the caller already has it."""
    if _pending_review(user):
        return ['The registration has not been reviewed yet. Approve or reject it on Registration Verification first.']
    if action == 'delete':
        work = open_work(user) if work is None else work
        if work:
            return [f'{_name(user)} still has ' + '; '.join(work) + '. Finish, reassign or cancel them first.']
    return []


def _end_sessions(user):
    """Log the person out everywhere, so a suspended or deleted user cannot keep using the site."""
    for session in Session.objects.filter(expire_date__gte=timezone.now()):
        if session.get_decoded().get('_auth_user_id') == str(user.pk):
            session.delete()


@role_required('admin')
@require_POST
def suspend_user(request, pk):
    user = _target(request, pk)
    blocked = user_blockers(user, 'suspend')
    if blocked:
        messages.error(request, ' '.join(blocked))
    elif user.is_suspended or not user.is_active:
        messages.info(request, f'{_name(user)} is already suspended.')
    else:
        user.is_suspended = True
        user.save(update_fields=['is_suspended'])
        _end_sessions(user)
        messages.success(request, f'{_name(user)} was suspended and signed out.')
    return _back(request, user)


@role_required('admin')
@require_POST
def reactivate_user(request, pk):
    user = _target(request, pk)
    if not user.is_suspended and user.is_active:
        messages.info(request, f'{_name(user)} is already active.')
    else:
        user.is_suspended = False
        user.is_active = True
        user.save(update_fields=['is_suspended', 'is_active'])
        messages.success(request, f'{_name(user)} was reactivated.')
    return _back(request, user)


@role_required('admin')
@require_POST
def delete_user(request, pk):
    user = _target(request, pk)
    blocked = user_blockers(user, 'delete')
    if blocked:
        messages.error(request, ' '.join(blocked))
    elif not user.is_active:
        messages.info(request, f'{_name(user)} was already deleted.')
    else:
        user.is_active = False          # soft delete: related jobs, complaints and payments stay intact
        user.save(update_fields=['is_active'])
        _end_sessions(user)
        messages.success(request, f'{_name(user)} was deleted. Their records are kept, and the account can be reactivated.')
    return _back(request, user)