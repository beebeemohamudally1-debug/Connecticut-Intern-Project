from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from jobs.permissions import base_template_for, get_role, role_required
from jobs.views import jobs_for
from dashboard.pagination import paginate_complaints
from .forms import ComplaintForm, EnquiryForm, ReplyForm, ResolutionForm
from .models import Complaint, ComplaintEvidence, ComplaintLog, ComplaintMessage
from .signals import (complaint_enquiry_sent, complaint_response_received,
                      complaint_status_changed, complaint_submitted)

ALL_ROLES = ('admin', 'handyman', 'customer')


def complaints_for(user):
    """Admin: all complaints. Others: ones they submitted or that name them."""
    qs = Complaint.objects.select_related('submitted_by', 'against', 'job')
    if get_role(user) == 'admin':
        return qs
    return qs.filter(Q(submitted_by=user) | Q(against=user))


def _back(request, pk):
    """After an admin action, go back to the page the form came from (`next`), if it is on this site."""
    nxt = request.POST.get('next', '')
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect('complaints:detail', pk=pk)


def _errors(form):
    return '; '.join(e for errs in form.errors.values() for e in errs)


@role_required(*ALL_ROLES)
def complaint_list(request):
    role = get_role(request.user)
    items = complaints_for(request.user)
    status = request.GET.get('status', '')
    q = request.GET.get('q', '').strip()
    by = request.GET.get('by', '')
    if status in dict(Complaint.STATUS_CHOICES):
        items = items.filter(status=status)
    if q:
        items = items.filter(
            Q(reference__icontains=q) | Q(subject__icontains=q) | Q(job__reference__icontains=q) |
            Q(submitted_by__username__icontains=q) | Q(against__username__icontains=q))
    if role == 'admin' and by in ('customer', 'handyman'):
        items = items.filter(submitted_by__role=by)
    return render(request, 'complaints/complaint_list.html', {
        'base_template': base_template_for(request.user), 'role': role,
        'complaints': items, 'status_choices': Complaint.STATUS_CHOICES, 'f': request.GET,
        'user_id': request.user.pk,
    })


@role_required('customer', 'handyman')
def complaint_create(request):
    from django.urls import reverse

    role = get_role(request.user)
    if role == 'handyman':
        from urllib.parse import urlencode

        params = {
            'category': 'report_customer',
        }

        job_id = (
            request.POST.get('job')
            or request.GET.get('job')
            or ''
        )

        if job_id.isdigit():
            if jobs_for(request.user).filter(
                pk=int(job_id)
            ).exists():
                params['job'] = job_id

        messages.info(
            request,
            'Please use the Help Centre to report a customer.'
        )

        url = reverse('helpdesk:new')

        return redirect(
            f'{url}?{urlencode(params)}'
        )

    from_handyman_portal = (
        role == 'handyman'
        and request.POST.get('source') == 'handyman_portal'
    )

    jobs = jobs_for(request.user)

    form = ComplaintForm(
        request.POST or None,
        request.FILES or None,
        user=request.user,
        jobs=jobs
    )

    initial_job = request.GET.get('job')

    if request.method == 'GET' and initial_job and initial_job.isdigit():
        if jobs.filter(pk=int(initial_job)).exists():
            form.initial['job'] = int(initial_job)

    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            c = form.save(commit=False)
            c.submitted_by = request.user

            c.against = (
                c.job.handyman
                if role == 'customer'
                else c.job.customer
            )

            c.save()

            ComplaintLog.objects.create(
                complaint=c,
                actor=request.user,
                to_status=Complaint.PENDING,
                note='Complaint submitted'
            )

            if form.cleaned_data.get('evidence'):
                ComplaintEvidence.objects.create(
                    complaint=c,
                    uploaded_by=request.user,
                    file=form.cleaned_data['evidence']
                )

        complaint_submitted.send(
            sender=Complaint,
            complaint=c
        )

        messages.success(
            request,
            f'Complaint {c.reference} submitted.'
        )

        if from_handyman_portal:
            url = reverse('dashboard:report_customer')
            return redirect(f'{url}?complaint={c.pk}')

        return redirect('complaints:detail', pk=c.pk)

    if request.method == 'POST' and from_handyman_portal:
        complaints = complaints_for(request.user).order_by('-created_at', '-pk')
        selected = complaints.filter(
            submitted_by=request.user
        ).first()

        context = {
            'jobs': jobs,
            'form': form,
            'selected_complaint': selected,
        }

        context.update(
            paginate_complaints(request, complaints, selected)
        )

        if selected:
            context.update({
                'thread': _visible_messages(
                    selected, request.user, role
                ),
                'case_log': selected.log.select_related('actor'),
                'case_evidence': selected.evidence.filter(
                    uploaded_by=request.user
                ),
            })

            if not selected.is_resolved:
                context['reply_form'] = ReplyForm()

        return render(
            request,
            'dashboard/handyman_report_customer.html',
            context
        )

    return render(request, 'complaints/complaint_form.html', {
        'base_template': base_template_for(request.user),
        'role': role,
        'form': form,
    })

def _visible_messages(complaint, user, role):
    msgs = complaint.messages.select_related('author', 'recipient')
    if role == 'admin':
        return msgs
    # A party sees only their own responses and enquiries addressed to them,
    # never the other party's explanation.
    return msgs.filter(Q(author=user) | Q(recipient=user))


@role_required(*ALL_ROLES)
def complaint_detail(request, pk):
    complaint = get_object_or_404(complaints_for(request.user), pk=pk)
    role = get_role(request.user)
    ctx = {
        'base_template': base_template_for(request.user), 'role': role, 'c': complaint,
        'thread': _visible_messages(complaint, request.user, role),
        'log': complaint.log.select_related('actor'),
        'evidence': complaint.evidence.select_related('uploaded_by') if role == 'admin'
        else complaint.evidence.filter(uploaded_by=request.user),
    }
    if role == 'admin':
        if not complaint.is_resolved:
            ctx['enquiry_form'] = EnquiryForm(complaint=complaint)
            ctx['resolution_form'] = ResolutionForm(initial={'status': complaint.status})
    elif not complaint.is_resolved:
        ctx['reply_form'] = ReplyForm()
    return render(request, 'complaints/complaint_detail.html', ctx)


@require_POST
@role_required('customer', 'handyman')
def complaint_reply(request, pk):
    complaint = get_object_or_404(
        complaints_for(request.user), pk=pk
    )

    def reply_redirect():
        if (
            get_role(request.user) == 'handyman'
            and request.POST.get('source') == 'handyman_portal'
        ):
            from django.urls import reverse

            url = reverse('dashboard:report_customer')
            return redirect(f'{url}?complaint={pk}#case-wrap')

        return redirect('complaints:detail', pk=pk)

    if complaint.is_resolved:
        messages.error(
            request,
            'This complaint is resolved and can no longer be changed.'
        )
        return reply_redirect()

    form = ReplyForm(request.POST, request.FILES)

    if not form.is_valid():
        messages.error(request, _errors(form))
        return reply_redirect()

    with transaction.atomic():
        msg = ComplaintMessage.objects.create(
            complaint=complaint,
            author=request.user,
            kind=ComplaintMessage.RESPONSE,
            body=form.cleaned_data['body']
        )

        if form.cleaned_data.get('evidence'):
            ComplaintEvidence.objects.create(
                complaint=complaint,
                uploaded_by=request.user,
                file=form.cleaned_data['evidence']
            )

        complaint.save(update_fields=['updated_at'])

    complaint_response_received.send(
        sender=Complaint,
        complaint=complaint,
        message=msg
    )

    messages.success(
        request,
        'Your response was sent to the administrator.'
    )

    return reply_redirect()


@require_POST
@role_required('admin')
def complaint_enquiry(request, pk):
    complaint = get_object_or_404(Complaint, pk=pk)
    if complaint.is_resolved:
        messages.error(request, 'This complaint is resolved and can no longer be changed.')
        return _back(request, pk)
    form = EnquiryForm(request.POST, complaint=complaint)
    if not form.is_valid():
        messages.error(request, _errors(form))
        return _back(request, pk)
    with transaction.atomic():
        msg = ComplaintMessage.objects.create(
            complaint=complaint, author=request.user, recipient=form.cleaned_data['recipient'],
            kind=ComplaintMessage.ENQUIRY, body=form.cleaned_data['body'])
        if complaint.status == Complaint.PENDING:
            complaint.status = Complaint.IN_PROGRESS
            complaint.save(update_fields=['status', 'updated_at'])
            ComplaintLog.objects.create(
                complaint=complaint, actor=request.user, from_status=Complaint.PENDING,
                to_status=Complaint.IN_PROGRESS, note='Enquiry sent')
        else:
            complaint.save(update_fields=['updated_at'])
    complaint_enquiry_sent.send(sender=Complaint, complaint=complaint, message=msg)
    messages.success(request, 'Enquiry sent.')
    return _back(request, pk)


@require_POST
@role_required('admin')
def complaint_resolution(request, pk):
    complaint = get_object_or_404(Complaint, pk=pk)
    if complaint.is_resolved:
        messages.error(request, 'This complaint is resolved and can no longer be changed.')
        return _back(request, pk)
    form = ResolutionForm(request.POST)
    if not form.is_valid():
        messages.error(request, _errors(form))
        return _back(request, pk)
    old = complaint.status
    new = form.cleaned_data['status']
    outcome = form.cleaned_data['outcome'].strip()
    with transaction.atomic():
        complaint.status = new
        if outcome:
            complaint.outcome = outcome
        if new == Complaint.RESOLVED:
            complaint.resolved_by, complaint.resolved_at = request.user, timezone.now()
        complaint.save()
        ComplaintLog.objects.create(
            complaint=complaint, actor=request.user, from_status=old, to_status=new,
            note='Outcome recorded' if outcome else '')
    if new != old:
        complaint_status_changed.send(sender=Complaint, complaint=complaint)
    messages.success(request, 'Complaint updated.')
    return _back(request, pk)


@role_required(*ALL_ROLES)
def evidence_file(request, pk):
    """Evidence is visible to admins and to the person who uploaded it."""
    ev = get_object_or_404(ComplaintEvidence.objects.filter(
        complaint__in=complaints_for(request.user)), pk=pk)
    if get_role(request.user) != 'admin' and ev.uploaded_by_id != request.user.pk:
        raise Http404
    return FileResponse(ev.file.open('rb'))

@require_POST
@role_required('admin')
def complaint_internal_note(request, pk):
    complaint = get_object_or_404(Complaint, pk=pk)
    complaint.internal_notes = request.POST.get('internal_notes', '').strip()[:5000]
    complaint.save(update_fields=['internal_notes', 'updated_at'])
    messages.success(request, 'Internal notes saved.')
    return _back(request, pk)