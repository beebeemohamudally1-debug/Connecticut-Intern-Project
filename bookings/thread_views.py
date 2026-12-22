from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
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
    target = request.POST.get('next', '')
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        target = reverse('customer_portal:request_submitted', args=[pk]) if role == 'customer' \
            else reverse('dashboard:job_requests')
    return redirect(target)
