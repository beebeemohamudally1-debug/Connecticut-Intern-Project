from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .models import Appointment, RescheduleRequest
from .rescheduling import _job_of, _side, answer_reschedule, request_reschedule, withdraw_reschedule


def _back(request):
    target = request.POST.get('next', '')
    if url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(target)
    return redirect('dashboard:assigned_jobs' if request.user.role == 'handyman' else 'customer_portal:appointments')


@require_POST
@login_required
def reschedule_ask(request, pk):
    appointment = get_object_or_404(Appointment.objects.select_related('service_request'), pk=pk)
    if not _side(appointment, request.user):
        raise PermissionDenied
    try:
        try:
            day = date.fromisoformat(request.POST.get('date', ''))
        except ValueError:
            raise ValidationError('Choose a valid date.')
        request_reschedule(appointment, request.user, day, request.POST.get('slot', ''), request.POST.get('reason', ''))
        messages.success(request, 'Your request was sent. The visit moves once the other side accepts it.')
    except ValidationError as problem:
        messages.error(request, ' '.join(problem.messages))
    except OperationalError:
        messages.error(request, 'The system is busy and your request was not sent. Please try again in a moment.')
    return _back(request)


@require_POST
@login_required
def reschedule_answer(request, pk):
    rr = get_object_or_404(RescheduleRequest.objects.select_related('appointment__service_request'), pk=pk)
    if not _side(rr.appointment, request.user):
        raise PermissionDenied
    action = request.POST.get('action')
    try:
        if action == 'withdraw':
            withdraw_reschedule(rr, request.user)
            messages.success(request, 'Your request was withdrawn.')
        elif action in ('accept', 'decline'):
            answer_reschedule(rr, request.user, action == 'accept')
            messages.success(request, 'The visit was moved to the new time.' if action == 'accept'
                             else 'You declined the request. The visit stays as it was.')
        else:
            messages.error(request, 'Choose accept, decline or withdraw.')
    except ValidationError as problem:
        messages.error(request, ' '.join(problem.messages))
    except OperationalError:
        messages.error(request, 'The system is busy and your answer was not saved. Please try again in a moment.')
    return _back(request)


@login_required
def reschedule_open(request, pk):
    """Open the job a request is about: the handyman's Assigned Jobs page at the CURRENT job (or request)."""
    appointment = get_object_or_404(Appointment.objects.select_related('service_request'), pk=pk)
    if not _side(appointment, request.user):
        raise PermissionDenied
    if request.user.pk != appointment.handyman_id:
        return redirect('customer_portal:appointments')
    job = _job_of(appointment)
    key = f'j{job.pk}' if job else f'r{appointment.service_request_id}'
    return redirect(reverse('dashboard:assigned_jobs') + f'?job={key}')
