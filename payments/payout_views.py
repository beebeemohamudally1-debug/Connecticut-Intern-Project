"""Pages for handyman payouts: the administrator's list and record form, and the handyman's earnings."""
from functools import wraps

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from dashboard.pagination import paginate as handyman_paginate
from accounts.paging import paginate
from accounts.private_files import private_file
from jobs.models import Job

from .bank_details import bank_details_of
from .payouts import (HandymanPayout, PayoutBatch, default_amounts, handyman_earnings, jobs_waiting_for_customer_payment,
                      amounts_warning, payable_limit, payout_queue)

ADMIN_BASE = 'base_admin.html'
HANDYMAN_LAYOUT = 'dashboard/handyman_base.html'


def _role(*roles):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if getattr(request.user, 'role', None) not in roles:
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapper
    return decorator


class PayoutForm(forms.Form):
    labour_amount = forms.DecimalField(label='Labour (MUR)', min_value=0, decimal_places=2, max_digits=10)
    materials_amount = forms.DecimalField(label='Materials (MUR)', min_value=0, decimal_places=2, max_digits=10, initial=0)
    date_paid = forms.DateField(label='Date paid', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    method = forms.ChoiceField(label='Payment method', choices=HandymanPayout.METHOD_CHOICES)
    reference = forms.CharField(label='Reference number (optional)', required=False, max_length=60)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs['class'] = 'in'


# ================================================================== administrator
@_role('admin')
def payout_list(request):
    queue = payout_queue()
    ready = [row for row in queue if not row['problem']]
    blocked = [row for row in queue if row['problem']]
    handymen = sorted({row['job'].handyman for row in ready}, key=lambda h: str(h))
    payouts = HandymanPayout.objects.select_related('job', 'handyman', 'invoice')
    status = request.GET.get('status')
    if status in (HandymanPayout.PAID, HandymanPayout.CONFIRMED):
        payouts = payouts.filter(status=status)
    pager = paginate(request, payouts, noun='payout', anchor='payouts')   # 5 per page, keeps ?status=
    # the two job lists have their own page numbers, so changing one keeps the others where they are
    ready_pager = paginate(request, ready, noun='job', param='ready_page', anchor='ready')
    waiting_pager = paginate(request, list(jobs_waiting_for_customer_payment()), noun='job',
                             param='waiting_page', anchor='waiting')
    blocked_pager = paginate(request, blocked, noun='job', param='blocked_page', anchor='blocked')
    batches = PayoutBatch.objects.select_related('handyman')[:10]
    return render(request, 'payments/admin_payouts.html', {
        'ready': ready_pager.rows, 'waiting': waiting_pager.rows, 'payouts': pager.rows, 'status': status,
        'pager': pager, 'ready_pager': ready_pager, 'waiting_pager': waiting_pager,
        'blocked': blocked_pager.rows, 'blocked_pager': blocked_pager, 'handymen': handymen, 'batches': batches,
        'today': timezone.localdate(),
    })


@_role('admin')
def payout_record(request, job_id):
    job = get_object_or_404(Job.objects.select_related('handyman', 'customer'), pk=job_id)
    invoice, problem = HandymanPayout.blocker(job)
    if problem:
        messages.error(request, problem)
        return redirect('payments:payout_list')
    labour, materials = default_amounts(job)
    form = PayoutForm(request.POST or None, initial={
        'labour_amount': labour, 'materials_amount': materials, 'date_paid': timezone.localdate()})
    if request.method == 'POST' and form.is_valid():
        try:
            payout = HandymanPayout.record(request.user, job, **form.cleaned_data)
        except ValidationError as error:
            form.add_error(None, ' '.join(error.messages))
        else:
            messages.success(request, f'Payout {payout.number} recorded.')
            return redirect('payments:payout_detail', pk=payout.pk)
    bank = bank_details_of(job.handyman)
    warning = amounts_warning(job)
    hint = (f"Customer paid MUR {invoice.total_amount} (invoice {invoice.number}). The handyman can get at most "
            f"MUR {payable_limit(job, invoice)}: the labour without the platform fee plus the materials, less any "
            f"dispute refund or held amount. Suggested: labour {'MUR ' + str(labour) if labour is not None else 'not known, enter it'}, "
            f"materials MUR {materials} from approved receipts. "
            + ((warning + " ") if warning else "")
            + (f"Send it to {bank.bank_name}, {bank.account_holder}, account {bank.account_number}." if bank
               else "Bank details: not provided by the handyman yet."))
    return render(request, 'payments/form_page.html', {
        'form': form, 'title': 'Record handyman payout', 'subtitle': f'{job.reference} · {job.service_name} · {job.handyman}',
        'base_template': ADMIN_BASE, 'nav_page': 'payouts', 'button': 'Record payout', 'back_url': 'payments:payout_list', 'extra': hint,
    })


# ================================================================== administrator and handyman
@_role('admin', 'handyman')
def payout_detail(request, pk):
    payout = get_object_or_404(HandymanPayout.objects.select_related('job', 'handyman', 'invoice', 'recorded_by'), pk=pk)
    is_admin = request.user.role == 'admin'
    if not is_admin and payout.handyman_id != request.user.pk:
        raise Http404                                           # not yours
    return render(request, 'payments/payout_detail.html', {
        'payout': payout, 'is_admin': is_admin, 'role': request.user.role,
        'base_template': ADMIN_BASE if is_admin else HANDYMAN_LAYOUT,
        'notes': payout.cross_check if is_admin else [],
        'bank': bank_details_of(payout.handyman),
    })


@login_required
def payout_proof(request, pk):
    """The proof the handyman added to a payout. Only that handyman and administrators may open it."""
    payout = get_object_or_404(HandymanPayout, pk=pk)
    if getattr(request.user, 'role', None) != 'admin' and payout.handyman_id != request.user.pk:
        raise Http404
    return private_file(payout.proof_image)


# ================================================================== handyman
@_role('handyman')
def my_earnings(request):
    payouts = (
        HandymanPayout.objects
        .filter(handyman=request.user)
        .select_related('job')
        .order_by('-date_paid', '-pk')
    )

    queue = [row for row in payout_queue() if row['job'].handyman_id == request.user.pk]

    waiting = (
        jobs_waiting_for_customer_payment()
        .filter(handyman=request.user)
        .select_related('customer')
        .order_by('-pk')
    )

    pending_jobs = [
        {'job': row['job'], 'customer_paid': True, 'problem': row['problem'], 'held': row['held'],
         'limit': row['limit'], 'payout_date': row['payout_date'], 'materials': row['materials']}
        for row in queue
    ] + [
        {'job': job, 'customer_paid': False}
        for job in waiting
    ]

    payout_pagination = handyman_paginate(
        request,
        payouts,
        parameter='payout_page',
        anchor='my-payouts',
    )

    pending_pagination = handyman_paginate(
        request,
        pending_jobs,
        parameter='pending_page',
        anchor='pending-payouts',
    )

    return render(request, 'payments/handyman_earnings.html', {
        'role': 'handyman',
        'earnings': handyman_earnings(request.user),
        'payouts': payout_pagination['page'].object_list,
        'pending_jobs': pending_pagination['page'].object_list,
        'payout_pagination': payout_pagination,
        'pending_pagination': pending_pagination,
        'batches': PayoutBatch.objects.filter(handyman=request.user)[:5],
        'bank': bank_details_of(request.user),
    })


@_role('handyman')
@require_POST
def payout_confirm(request, pk):
    payout = get_object_or_404(HandymanPayout, pk=pk, handyman=request.user)
    try:
        payout.confirm(request.user, request.FILES.get('proof_image'))
        messages.success(request, 'Thank you. You confirmed that you received this payout.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect('payments:payout_detail', pk=pk)
