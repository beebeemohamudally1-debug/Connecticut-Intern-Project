"""Payout statements (one per handyman and cycle), paying a whole cycle at once, and the handyman's bank details."""
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.models import User

from .bank_details import HandymanBankDetails, bank_details_of
from .payout_views import ADMIN_BASE, _role
from .payouts import HandymanPayout, PayoutBatch, cycle_date_for, default_amounts, payout_queue


HANDYMAN_LAYOUT = 'dashboard/handyman_base.html'        # the handyman layout with the sidebar, as My earnings uses


class BankDetailsForm(forms.ModelForm):
    class Meta:
        model = HandymanBankDetails
        fields = ['bank_name', 'account_holder', 'account_number']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs['class'] = 'in'


@_role('handyman')
def bank_details(request):
    form = BankDetailsForm(request.POST or None, instance=bank_details_of(request.user))
    if request.method == 'POST' and form.is_valid():
        details = form.save(commit=False)
        details.handyman = request.user
        details.save()
        messages.success(request, 'Your bank details were saved.')
        return redirect('payments:my_earnings')
    return render(request, 'payments/bank_details.html', {'form': form, 'role': 'handyman'})


@_role('admin', 'handyman')
def batch_detail(request, pk):
    batch = get_object_or_404(PayoutBatch.objects.select_related('handyman'), pk=pk)
    is_admin = request.user.role == 'admin'
    if not is_admin and batch.handyman_id != request.user.pk:
        raise Http404
    return render(request, 'payments/batch_detail.html', {
        'batch': batch, 'lines': batch.payouts.select_related('job').order_by('pk'), 'is_admin': is_admin,
        'role': request.user.role, 'base_template': ADMIN_BASE if is_admin else HANDYMAN_LAYOUT,
        'bank': bank_details_of(batch.handyman),
    })


@_role('handyman')
@require_POST
def batch_confirm(request, pk):
    batch = get_object_or_404(PayoutBatch, pk=pk, handyman=request.user)
    try:
        batch.confirm(request.user, request.FILES.get('proof_image'))
        messages.success(request, 'Thank you. You confirmed this payout statement.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect('payments:batch_detail', pk=pk)


@_role('admin')
@require_POST
def cycle_pay(request):
    """Pay every job of one handyman that is ready for the cycle, with one date and one bank reference."""
    handyman = get_object_or_404(User, pk=request.POST.get('handyman'), role='handyman')
    try:
        date_paid = forms.DateField().clean(request.POST.get('date_paid'))
    except ValidationError:
        messages.error(request, 'Enter the date paid.')
        return redirect('payments:payout_list')
    reference = (request.POST.get('reference') or '')[:60]
    cycle = cycle_date_for(date_paid)
    rows = [row for row in payout_queue()
            if row['job'].handyman_id == handyman.pk and not row['problem'] and row['payout_date'] <= cycle]
    paid, skipped = 0, []
    for row in rows:
        labour, materials = default_amounts(row['job'])
        if labour is None or row['warning']:      # never pay less than the job is worth without saying so
            skipped.append(f"{row['job'].reference} ({row['warning'] or 'labour not known'})")
            continue
        try:
            with transaction.atomic():
                HandymanPayout.record(request.user, row['job'], labour_amount=labour, materials_amount=materials,
                                      date_paid=date_paid, method='bank_transfer', reference=reference)
            paid += 1
        except ValidationError as error:
            skipped.append(f"{row['job'].reference} ({' '.join(error.messages)})")
    if paid:
        messages.success(request, f'{paid} job(s) paid to {handyman}.')
    if skipped:
        messages.error(request, 'Not paid, record these one by one: ' + ', '.join(skipped))
    if not rows:
        messages.error(request, f'No job of {handyman} is ready for the payout on {cycle:%d/%m/%Y}.')
    batch = PayoutBatch.objects.filter(handyman=handyman, cycle_date=cycle).first()
    return redirect('payments:batch_detail', pk=batch.pk) if batch and paid else redirect('payments:payout_list')
