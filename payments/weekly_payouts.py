"""Weekly handyman payouts: one bank transfer per handyman for all jobs due up to last Sunday.

A job is due when the customer's job invoice was fully paid on or before the cut-off date.
Each job still gets its own HandymanPayout, so confirmation and history work as before.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.shortcuts import redirect, render
from django.utils import timezone

from .payout_views import _role
from .payouts import HandymanPayout, jobs_ready_for_payout, suggested_amounts


def last_sunday(today=None):
    """The last day of the previous Monday-to-Sunday week."""
    today = today or timezone.localdate()
    return today - timedelta(days=today.weekday() + 1)


def weekly_batches(cutoff):
    """Returns (batches, manual). `manual` holds jobs the administrator must record one by one."""
    batches, manual = {}, []
    for job in jobs_ready_for_payout():
        invoice, problem = HandymanPayout.blocker(job)
        if problem:
            continue
        last = invoice.cleared_payments.exclude(cleared_at=None).order_by('-cleared_at').first()
        if last is None:
            manual.append({'job': job, 'why': 'No payment confirmation date.'})
            continue
        if timezone.localtime(last.cleared_at).date() > cutoff:
            continue                                    # belongs to a later week
        labour, materials = suggested_amounts(job)
        if labour is None:
            manual.append({'job': job, 'why': 'No approved labour estimate.'})
            continue
        total = labour + materials
        if total <= 0 or total > invoice.total_amount:
            manual.append({'job': job, 'why': 'Check the amount against the customer invoice.'})
            continue
        batch = batches.setdefault(job.handyman_id, {
            'handyman': job.handyman, 'items': [], 'total': Decimal('0.00')})
        batch['items'].append({'job': job, 'labour': labour, 'materials': materials, 'total': total})
        batch['total'] += total
    return list(batches.values()), manual


@_role('admin')
def weekly_payouts(request):
    cutoff = last_sunday()
    batches, manual = weekly_batches(cutoff)

    if request.method == 'POST':
        batch = next((b for b in batches
                      if str(b['handyman'].pk) == request.POST.get('handyman_id')), None)
        reference = request.POST.get('reference', '').strip()
        if batch is None:
            messages.error(request, 'Nothing is due for this handyman.')
        elif not reference:
            messages.error(request, 'Enter the bank transfer reference.')
        elif request.POST.get('expected_total') != str(batch['total']):
            messages.error(request, 'The amount changed. Check the new total before recording.')
        else:
            try:
                with transaction.atomic():              # all jobs are recorded, or none
                    for item in batch['items']:
                        HandymanPayout.record(
                            request.user, item['job'],
                            labour_amount=item['labour'], materials_amount=item['materials'],
                            date_paid=timezone.localdate(), method='bank_transfer', reference=reference)
            except ValidationError as error:
                messages.error(request, ' '.join(error.messages))
            except IntegrityError:
                messages.error(request, 'One of these jobs was already paid. Reload and check.')
            else:
                messages.success(request, f"Recorded MUR {batch['total']} for {batch['handyman']}.")
        return redirect('payments:weekly_payouts')

    return render(request, 'payments/admin_weekly_payouts.html', {
        'batches': batches, 'manual': manual, 'cutoff': cutoff, 'nav_page': 'payouts',
    })