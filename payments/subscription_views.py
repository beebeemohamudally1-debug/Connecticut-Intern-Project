
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.paging import filter_rows, paginate
from archive.services import in_lists
from dashboard.pagination import paginate as handyman_paginate

from .billing import billing_summary, plan_cards
from .models import Invoice, Receipt
from .plans import default_plan, plan_choices, plan_options, plans_by_code
from .subscriptions import (ACTIVE, AWAITING, CANCELLED, CANCELLING, GRACE, LAPSED, NEW, STATE_LABELS,
                            HandymanSubscription, with_paid_invoices)
from .views import role_required

User = get_user_model()


def _do(request, action, success=''):
    """Run a subscription action, turning rule errors into messages. Returns the action's result."""
    try:
        result = action()
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
        return None
    if success:
        messages.success(request, success)
    return result


# ================================================================ administrator
STATUS_FILTERS = [(ACTIVE, 'Active'), (GRACE, 'In grace period'), (AWAITING, 'Awaiting payment'), (LAPSED, 'Lapsed'),
                  (CANCELLED, 'Cancelled'), (NEW, 'Not subscribed')]


@role_required('admin')
def subscription_list(request):
    handymen = User.objects.filter(role='handyman', is_active=True).order_by('first_name', 'last_name', 'username')
    subscriptions = {s.handyman_id: s for s in with_paid_invoices(HandymanSubscription.objects.all())}
    open_invoices = {i.subscription_id: i for i in Invoice.objects.filter(invoice_type=Invoice.SUBSCRIPTION, status=Invoice.ISSUED)}
    plans, first_plan = plans_by_code(), default_plan()
    rows, counts = [], {key: 0 for key, _ in STATUS_FILTERS}
    for handyman in handymen:
        sub = subscriptions.get(handyman.pk)
        if sub:
            sub.plan_now = plans[sub.plan]
        invoice = open_invoices.get(sub.pk) if sub else None
        state = sub.state_with(invoice is not None) if sub else NEW
        key = ACTIVE if state == CANCELLING else state
        counts[key] += 1
        rows.append({'handyman': handyman, 'sub': sub, 'invoice': invoice, 'state': state, 'status': key,
                     'name': handyman.get_full_name() or handyman.username, 'email': handyman.email,
                     'label': STATE_LABELS[state],
                     # the plan of the period that runs now; the plan chosen for the next renewal, when another one
                     'plan': (sub.paid_plan or {'code': sub.plan})['code'] if sub else '',
                     'plan_name': (sub.paid_plan or {'name': sub.plan_name})['name'] if sub else '',
                     'next_plan': sub.plan_name if sub and sub.changes_at_renewal else '',
                     'next_from': sub.paid_plan['until'] + timedelta(days=1) if sub and sub.changes_at_renewal else None,
                     'price': sub.price if sub else first_plan.price})
    shown = filter_rows(request, rows, search=('name', 'email'), exact={'status': 'status', 'plan': 'plan'})
    pager = paginate(request, shown, noun=('handyman', 'handymen'))                    # 5 per page (accounts/paging.py)
    return render(request, 'payments/admin_listing_fees.html', {
        'rows': pager.rows, 'counts': counts, 'pager': pager, 'any_rows': bool(rows), 'plan_choices': plan_choices(),
        'filters': [{'key': key, 'label': label, 'count': counts[key]} for key, label in STATUS_FILTERS]})


@role_required('admin')
@require_POST
def subscription_issue_invoice(request, handyman_id):
    handyman = get_object_or_404(User, pk=handyman_id, role='handyman')

    @transaction.atomic             # a refused invoice leaves no empty subscription behind
    def action():
        return HandymanSubscription.for_handyman(handyman).issue_invoice(by=request.user)
    invoice = _do(request, action)
    if invoice:
        messages.success(request, f'Invoice {invoice.number} issued to {handyman.get_full_name() or handyman.username}.')
    return redirect('payments:subscription_list')


@role_required('admin')
@require_POST
def subscription_extend(request, handyman_id):
    handyman = get_object_or_404(User, pk=handyman_id, role='handyman')
    try:
        days = int(request.POST.get('days', ''))
    except ValueError:
        messages.error(request, 'Enter the number of days.')
        return redirect('payments:subscription_list')

    def action():
        subscription = HandymanSubscription.for_handyman(handyman)
        subscription.admin_extend(request.user, days)
        return subscription
    subscription = _do(request, action)
    if subscription:
        messages.success(request, f'Subscription extended. Valid until {subscription.expires_on:%d/%m/%Y}.')
    return redirect('payments:subscription_list')


# ================================================================ handyman
@role_required('handyman')
def my_subscription(request):
    """The Billing page. Its address and URL name are older: notifications already point to them."""
    sub = HandymanSubscription.objects.filter(handyman=request.user).first()
    shown = (in_lists(Invoice.objects.filter(subscription=sub), 'invoices', request.user)   # the others: the Archive page
             if sub else Invoice.objects.none())
    invoices = shown.prefetch_related('payments__receipt')
    receipts = (Receipt.objects.filter(invoice__subscription=sub, invoice__in=shown.values('pk')).select_related('invoice', 'payment')
                if sub else Receipt.objects.none())
    invoice_pages = handyman_paginate(request, invoices.order_by('-issued_at', '-pk'), parameter='invoices_page',
                                      anchor='invoices')
    receipt_pages = handyman_paginate(request, receipts.order_by('-issued_at', '-pk'), parameter='receipts_page',
                                      anchor='receipts')
    bill = billing_summary(sub)
    keep = sub.plan if sub and sub.expires_on and sub.auto_renew else ''
    return render(request, 'payments/my_subscription.html', {
        'sub': sub, 'bill': bill, 'plans': plan_cards(sub, bill['invoice'], plan_options(keep=keep)),
        'invoices': invoice_pages['page'], 'invoice_pages': invoice_pages,
        'receipts': receipt_pages['page'], 'receipt_pages': receipt_pages,
        'reminders': sub.reminders.all()[:5] if sub else [],
    })


@role_required('handyman')
@require_POST
def subscription_subscribe(request):
    plan = request.POST.get('plan', '')

    def action():
        return HandymanSubscription.for_handyman(request.user).subscribe(plan, by=request.user)
    try:
        invoice = action()
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        if invoice is not None:
            messages.success(request, f'Invoice {invoice.number} is ready. Pay it as shown below and your subscription '
                                      'starts once the administrator clears the payment.')
        else:
            messages.success(request, 'Saved. You are already covered, and this plan applies from your next renewal.')
    return redirect('payments:my_subscription')


@role_required('handyman')
@require_POST
def subscription_cancel(request):
    sub = HandymanSubscription.objects.filter(handyman=request.user).first()
    if sub is None:
        messages.error(request, 'You have no subscription to cancel.')
    else:
        ends = (f' You stay listed until {sub.expires_on:%d/%m/%Y}.' if sub.is_paid else
                ' You are no longer listed, because the paid period had already ended.' if sub.is_active else '')
        _do(request, lambda: sub.cancel(by=request.user), 'Subscription cancelled. It will not renew.' + ends)
    return redirect('payments:my_subscription')


@role_required('handyman')
def subscription_receipt(request, pk):
    receipt = get_object_or_404(
        Receipt.objects.select_related('invoice', 'invoice__subscription', 'payment'),
        pk=pk, invoice__subscription__handyman=request.user)
    return render(request, 'payments/subscription_receipt.html', {'receipt': receipt, 'invoice': receipt.invoice})
