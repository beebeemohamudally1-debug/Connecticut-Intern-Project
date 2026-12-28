"""Finance reports (admin): Payments Received, Payouts and Subscriptions.

They sit as tabs on the Reports page next to the Job Summary and work the same way: filters at the top,
totals in cards, a table of 5 rows per page on screen, and Preview / Print with every row.
Money is in MUR. Only checked money counts: a payment counts once an administrator confirmed it.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Count, Prefetch, Q, Sum
from django.shortcuts import render
from django.utils import timezone

from accounts.paging import paginate
from dashboard.permissions import role_required
from payments.models import Invoice, InvoicePayment, Refund
from payments.payouts import HandymanPayout
from payments.plans import plan_choices, plans_by_code
from payments.subscriptions import (ACTIVE, AWAITING, CANCELLED, CANCELLING, GRACE, LAPSED, NEW, STATE_LABELS,
                                    HandymanSubscription)

User = get_user_model()
ZERO = Decimal('0.00')
EXPIRING_DAYS = 7          # "expiring soon" = the last paid day is within this many days


# ------------------------------------------------------------------ shared
def read_dates(request):
    """The From / To dates of the filter form, checked the same way as the Job Summary."""
    start_text, end_text = request.GET.get('start_date', ''), request.GET.get('end_date', '')
    errors, start, end = [], None, None
    if start_text:
        try:
            start = date.fromisoformat(start_text)
        except ValueError:
            errors.append('Invalid start date.')
    if end_text:
        try:
            end = date.fromisoformat(end_text)
        except ValueError:
            errors.append('Invalid end date.')
    if start and end and start > end:
        errors.append('Start date cannot be later than end date.')
    return start_text, end_text, start, end, errors


def in_dates(rows, field, start, end):
    if start:
        rows = rows.filter(**{f'{field}__gte': start})
    if end:
        rows = rows.filter(**{f'{field}__lte': end})
    return rows


def pick(request, name, choices, errors, message):
    """A select filter: '' (all) or one of the choices. Anything else is an error."""
    value = request.GET.get(name, '')
    if value and value not in dict(choices):
        errors.append(message)
    return value


def page_rows(request, rows, noun, order):
    """One page on screen; Preview and Print still show every row (the others are marked off_page)."""
    pager = paginate(request, rows, noun=noun, order=order)
    on_page = {id(row) for row in pager.rows}
    for row in rows:
        row.off_page = id(row) not in on_page
    return pager


def date_range_label(start_text, end_text):
    if not (start_text or end_text):
        return 'All dates'
    return f"{start_text or 'All dates'} to {end_text or 'today'}"


def name_of(user):
    return (user.get_full_name() or user.username) if user else '-'


def render_report(request, template, title, tab, start_text, end_text, errors, **context):
    return render(request, template, {
        'report_title': title, 'tab': tab, 'start_date': start_text, 'end_date': end_text,
        'date_label': date_range_label(start_text, end_text), 'errors': errors, 'filters_valid': not errors,
        **context,
    })


# ------------------------------------------------------------------ Payments Received
def payer_of(invoice):
    if invoice.subscription_id:
        return invoice.subscription.handyman
    return invoice.request.customer if invoice.request_id else None


@role_required('admin')
def payments_received_report(request):
    start_text, end_text, start, end, errors = read_dates(request)
    kind = pick(request, 'type', Invoice.TYPE_CHOICES, errors, 'Invalid payment type selected.')

    # Money moved to the invoice of a new handyman's price is not a new transfer (payments/new_price.py)
    payments = InvoicePayment.objects.filter(credit_from__isnull=True).select_related(
        'invoice__request__customer', 'invoice__subscription__handyman')
    refunds = Refund.objects.filter(kind=Refund.REFUND, status=Refund.COMPLETED)
    if kind:
        payments = payments.filter(invoice__invoice_type=kind)
        refunds = refunds.filter(invoice__invoice_type=kind)
    if errors:
        payments, refunds = payments.none(), refunds.none()
    payments = in_dates(payments, 'date_received', start, end)
    refunds = in_dates(refunds, 'completed_at__date', start, end)

    confirmed = payments.filter(status=InvoicePayment.CLEARED)
    waiting = payments.filter(status=InvoicePayment.PENDING).aggregate(n=Count('id'), total=Sum('amount'))
    received = confirmed.aggregate(total=Sum('amount'))['total'] or ZERO
    refunded = refunds.aggregate(total=Sum('amount'))['total'] or ZERO

    rows = list(confirmed.order_by('-date_received', '-pk'))
    for payment in rows:
        payment.payer = name_of(payer_of(payment.invoice))
    pager = page_rows(request, rows, ('payment', 'payments'), 'Latest first')

    type_choices = Invoice.TYPE_CHOICES
    return render_report(
        request, 'reports/payments_received.html', 'Payments Received Report', 'payments',
        start_text, end_text, errors,
        rows=rows, pager=pager, type_choices=type_choices, selected_type=kind,
        selected_type_label=dict(type_choices).get(kind, 'All types'),
        received=received, payment_count=len(rows), refunded=refunded, net=received - refunded,
        waiting_count=waiting['n'], waiting_total=waiting['total'] or ZERO,
    )


# ------------------------------------------------------------------ Payouts
@role_required('admin')
def payouts_report(request):
    start_text, end_text, start, end, errors = read_dates(request)
    status = pick(request, 'status', HandymanPayout.STATUS_CHOICES, errors, 'Invalid payout status selected.')
    handymen = list(User.objects.filter(payouts__isnull=False).distinct().order_by('first_name', 'last_name', 'username'))
    handyman = request.GET.get('handyman', '')
    if handyman and handyman not in {str(h.pk) for h in handymen}:
        errors.append('Invalid handyman selected.')

    payouts = HandymanPayout.objects.select_related('handyman', 'job__service_request')
    if status:
        payouts = payouts.filter(status=status)
    if handyman and not errors:
        payouts = payouts.filter(handyman_id=handyman)
    if errors:
        payouts = payouts.none()
    payouts = in_dates(payouts, 'date_paid', start, end)

    totals = payouts.aggregate(total=Sum('amount'), labour=Sum('labour_amount'), materials=Sum('materials_amount'),
                               waiting=Count('id', filter=Q(status=HandymanPayout.PAID)))
    rows = list(payouts.order_by('-date_paid', '-pk'))
    pager = page_rows(request, rows, ('payout', 'payouts'), 'Latest first')

    chosen = next((h for h in handymen if str(h.pk) == handyman), None)
    return render_report(
        request, 'reports/payouts.html', 'Payouts Report', 'payouts', start_text, end_text, errors,
        rows=rows, pager=pager, status_choices=HandymanPayout.STATUS_CHOICES, selected_status=status,
        selected_status_label=dict(HandymanPayout.STATUS_CHOICES).get(status, 'All statuses'),
        handymen=[{'pk': str(h.pk), 'name': name_of(h)} for h in handymen], selected_handyman=handyman,
        selected_handyman_label=name_of(chosen) if chosen else 'All handymen',
        paid_out=totals['total'] or ZERO, labour=totals['labour'] or ZERO, materials=totals['materials'] or ZERO,
        payout_count=len(rows), waiting_count=totals['waiting'],
    )


# ------------------------------------------------------------------ Subscriptions
EXPIRING = 'expiring'
SUBSCRIPTION_STATUS_CHOICES = [
    (ACTIVE, STATE_LABELS[ACTIVE]),
    (EXPIRING, f'Expiring within {EXPIRING_DAYS} days'),
    (CANCELLING, STATE_LABELS[CANCELLING]),
    (GRACE, STATE_LABELS[GRACE]),
    (AWAITING, STATE_LABELS[AWAITING]),
    (LAPSED, STATE_LABELS[LAPSED]),
    (CANCELLED, STATE_LABELS[CANCELLED]),
    (NEW, STATE_LABELS[NEW]),
]


@role_required('admin')
def subscriptions_report(request):
    """One row per handyman subscription with its status today. Every card follows the status and plan
    filters, like the table; the dates only filter the money received."""
    start_text, end_text, start, end, errors = read_dates(request)
    status = pick(request, 'status', SUBSCRIPTION_STATUS_CHOICES, errors, 'Invalid subscription status selected.')
    plans = plan_choices()
    plan = pick(request, 'plan', plans, errors, 'Invalid plan selected.')
    today = timezone.localdate()
    soon = today + timedelta(days=EXPIRING_DAYS)

    confirmed = InvoicePayment.objects.filter(status=InvoicePayment.CLEARED).order_by('-date_received', '-pk')
    subscriptions = HandymanSubscription.objects.select_related('handyman').prefetch_related(
        Prefetch('invoices', queryset=Invoice.objects.filter(status=Invoice.ISSUED), to_attr='open_invoices'),
        Prefetch('invoices__payments', queryset=confirmed, to_attr='confirmed_payments'),
    ).order_by('handyman__first_name', 'handyman__last_name', 'handyman__username')
    if plan:
        subscriptions = subscriptions.filter(plan=plan)
    if errors:
        subscriptions = subscriptions.none()

    rows, counts = [], {'active': 0, 'expiring': 0, 'grace': 0, 'awaiting': 0, 'ended': 0}
    all_plans = plans_by_code()
    for sub in subscriptions:
        sub.plan_now = all_plans[sub.plan]
        sub.status = sub.state_with(bool(sub.open_invoices), today)
        sub.status_label = STATE_LABELS[sub.status]
        active = sub.status in (ACTIVE, CANCELLING)
        sub.expiring = active and sub.expires_on <= soon
        sub.days_to_go = (sub.expires_on - today).days if active else None
        paid = [p for invoice in sub.invoices.all() for p in invoice.confirmed_payments]
        sub.last_payment = max(paid, key=lambda p: (p.date_received, p.pk)) if paid else None
        if not status or sub.status == status or (status == EXPIRING and sub.expiring):
            rows.append(sub)
            counts['active'] += active
            counts['expiring'] += sub.expiring
            counts['grace'] += sub.status == GRACE
            counts['awaiting'] += sub.status == AWAITING
            counts['ended'] += sub.status in (LAPSED, CANCELLED)

    money = confirmed.filter(invoice__invoice_type=Invoice.SUBSCRIPTION)
    if plan:
        money = money.filter(invoice__subscription_plan=plan)
    if status:                                   # only the money paid by the handymen in the list
        money = money.filter(invoice__subscription__in=[sub.pk for sub in rows])
    if errors:
        money = money.none()
    money = in_dates(money, 'date_received', start, end)
    pager = page_rows(request, rows, ('subscription', 'subscriptions'), 'By handyman name')

    return render_report(
        request, 'reports/subscriptions.html', 'Subscriptions Report', 'subscriptions', start_text, end_text, errors,
        rows=rows, pager=pager, status_choices=SUBSCRIPTION_STATUS_CHOICES, selected_status=status,
        selected_status_label=dict(SUBSCRIPTION_STATUS_CHOICES).get(status, 'All statuses'),
        plan_choices=plans, selected_plan=plan, selected_plan_label=dict(plans).get(plan, 'All plans'),
        expiring_days=EXPIRING_DAYS, received=money.aggregate(total=Sum('amount'))['total'] or ZERO,
        **{f'{key}_count': value for key, value in counts.items()},
    )
