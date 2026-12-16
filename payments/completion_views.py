"""Buttons for completion and review: the customer confirms or reports a problem; the administrator reviews."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST
from django.urls import reverse

from jobs.models import Job

from .completion import JobCompletion


def _role(user, role):
    if getattr(user, 'role', None) != role:
        raise PermissionDenied


def _back(job):
    return redirect('jobs:detail', pk=job.pk)


@login_required
@require_POST
def completion_confirm(request, job_id):
    _role(request.user, 'customer')
    job = get_object_or_404(Job, pk=job_id, customer=request.user)
    completion = get_object_or_404(JobCompletion, job=job)
    try:
        completion.confirm(request.user)
        messages.success(request, 'Thank you. You confirmed that the job is complete.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return _back(job)


@login_required
@require_POST
def completion_problem(request, job_id):
    _role(request.user, 'customer')
    job = get_object_or_404(Job, pk=job_id, customer=request.user)
    completion = get_object_or_404(JobCompletion, job=job)
    try:
        completion.report_problem(request.user, request.POST.get('note'))
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
        return _back(job)
    messages.success(request, 'Your problem was reported. Please tell us the details in a complaint.')
    return redirect(f"{reverse('complaints:create')}?job={job.pk}")


@login_required
@require_POST
def completion_review(request, job_id):
    _role(request.user, 'admin')
    job = get_object_or_404(Job, pk=job_id)
    try:
        JobCompletion.review_job(request.user, job, request.POST.get('note', ''))
        messages.success(request, f'{job.reference} reviewed. It can now be paid out.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect(request.POST.get('next') or reverse('payments:payout_list'))


@login_required
@require_POST
def completion_close_problem(request, job_id):
    """The customer reported a problem but no complaint is open: the administrator lets the job go on."""
    _role(request.user, 'admin')
    job = get_object_or_404(Job, pk=job_id)
    completion = get_object_or_404(JobCompletion, job=job)
    if job.complaints.exclude(status='resolved').exists():
        messages.error(request, 'A complaint on this job is still open. Resolve it instead.')
    else:
        completion.settle_problem()
        messages.success(request, 'The problem was closed. The job can now be reviewed.')
    return _back(job)
