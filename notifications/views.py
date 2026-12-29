
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST
from django.shortcuts import get_object_or_404
from .models import Notification


def is_admin_user(user):
    return (
        user.is_authenticated
        and user.is_staff
        and (user.is_superuser or user.role == 'admin')
    )
    


def admin_required(view_func):
    @login_required
    def wrapper(request, *args, **kwargs):
        if not is_admin_user(request.user):
            return JsonResponse(
                {'error': 'Access denied'},
                status=403
            )
        return view_func(request, *args, **kwargs)
    return wrapper


@require_GET
@admin_required
def notification_list(request):
    notifications = Notification.objects.filter(
        recipient=request.user
    )

    data = [
        {
            'id': n.id,
            'title': n.title,
            'message': n.message,
            'url': n.url,
            'type': n.notification_type,
            'is_read': n.is_read,
            'created_at': n.created_at.isoformat(),
        }
        for n in notifications
    ]

    return JsonResponse({'notifications': data})


@require_GET
@admin_required
def unread_count(request):
    count = Notification.objects.filter(
        recipient=request.user,
        is_read=False
    ).count()

    return JsonResponse({'unread_count': count})


@require_POST
@admin_required
def mark_as_read(request, notification_id):
    notification = get_object_or_404(
        Notification,
        id=notification_id,
        recipient=request.user
    )

    notification.is_read = True
    notification.save(update_fields=['is_read'])

    return JsonResponse({'success': True})


@require_POST
@admin_required
def mark_all_as_read(request):
    updated = Notification.objects.filter(
        recipient=request.user,
        is_read=False
    ).update(is_read=True)

    return JsonResponse({
        'success': True,
        'updated': updated
    })


@require_GET
@login_required
def my_notification_list(request):
    """Return only notifications addressed to the signed-in user."""
    notifications = Notification.objects.filter(recipient=request.user)
    return JsonResponse({'notifications': [
        {'id': n.pk, 'title': n.title, 'message': n.message, 'url': n.url,
         'type': n.notification_type, 'is_read': n.is_read,
         'created_at': n.created_at.isoformat()}
        for n in notifications
    ]})


@require_GET
@login_required
def my_unread_count(request):
    return JsonResponse({'unread_count': Notification.objects.filter(
        recipient=request.user, is_read=False,
    ).count()})


@require_POST
@login_required
def mark_my_notification_read(request, notification_id):
    notification = get_object_or_404(Notification, pk=notification_id, recipient=request.user)
    notification.is_read = True
    notification.save(update_fields=['is_read'])
    return JsonResponse({'success': True})


@require_POST
@login_required
def mark_my_notifications_read(request):
    updated = Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
    return JsonResponse({'success': True, 'updated': updated})



@require_POST
@admin_required
def delete_notification(request, notification_id):
    """Delete one of your own notifications (Notifications row action, section 6.12). Other people's copies
    of the same news are separate records and stay."""
    from django.contrib import messages
    from accounts.row_actions import back
    deleted, _ = Notification.objects.filter(id=notification_id, recipient=request.user).delete()
    if deleted:
        messages.success(request, 'Notification deleted.')
    else:
        messages.info(request, 'That notification was already deleted.')
    return back(request, 'accounts_admin:notifications')
