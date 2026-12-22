from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.models import User

from .models import ServiceRequest
from .thread import post_message


@require_POST
@login_required
def thread_post(request, pk):
    """Send a message in a request's question-and-reply thread (customer or handyman)."""
    sr = get_object_or_404(ServiceRequest, pk=pk)
    role = request.user.role
    if role == 'customer' and sr.customer_id != request.user.pk:
        raise PermissionDenied
    handyman, error = None, ''
    if role == 'customer' and 'handyman' in request.POST:
        value = request.POST.get('handyman', '').strip()
        handyman = User.objects.filter(pk=int(value), role='handyman').first() if value.isdigit() else None
        if handyman is None:                       # an id was sent but is not a handyman: never fall back to another one
            error = 'That handyman could not be found. Reload the page and try again.'
    try:
        if error:
            raise ValidationError(error)
        post_message(request.user, sr, request.POST.get('body', ''), handyman=handyman)
        messages.success(request, 'Message sent.')
    except ValidationError as problem:
        messages.error(request, ' '.join(problem.messages))
    except OperationalError:                       # the database was busy (many people writing at once)
        messages.error(request, 'The system is busy and your message was not sent. Please try again in a moment.')
    target = request.POST.get('next', '')
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        target = reverse('customer_portal:request_submitted', args=[pk]) if role == 'customer' \
            else reverse('dashboard:job_requests')
    return redirect(target)


@login_required
def thread_page(request, pk):
    """One request's conversation on its own page. For a handyman who was offered the request, whatever their answer;
    the customer and the administrator are sent to the request page, where the thread sits."""
    from .models import ServiceRequestAssignment
    sr = get_object_or_404(ServiceRequest, pk=pk)
    if request.user.role == 'handyman':
        if not ServiceRequestAssignment.objects.filter(service_request=sr, handyman=request.user).exists():
            raise PermissionDenied
        from django.shortcuts import render
        return render(request, 'bookings/thread_page.html', {'sr': sr})
    if request.user.role == 'customer' and sr.customer_id == request.user.pk:
        return redirect(reverse('customer_portal:request_submitted', args=[pk]) + '#thread-req-%d' % pk)
    if request.user.role == 'admin' or request.user.is_superuser:
        return redirect(reverse('bookings:admin_request_detail', args=[pk]) + '#thread-req-%d' % pk)
    raise PermissionDenied
