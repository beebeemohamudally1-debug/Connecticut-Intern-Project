"""What the handyman's Billing page shows. The rules themselves are in subscriptions.py and plans.py."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .models import Invoice, InvoicePayment
from .subscriptions import (AWAITING, CANCELLED, CANCELLING, GRACE, LAPSED, NEW, STATE_LABELS, STATE_TONES,
                            grace_days, invoice_days_before)


def billing_summary(sub):
    """Everything in the top part of the page. sub is None for a handyman who has never subscribed."""
    today = timezone.localdate()
    invoice = sub.open_invoice if sub else None
    state = sub.state_with(invoice is not None, today) if sub else NEW
    return {
        'state': state, 'label': STATE_LABELS[state], 'tone': STATE_TONES[state],
        'invoice': invoice, 'amount_due': invoice.total_amount if invoice else Decimal('0'),
        # a transfer the administrator has seen but not confirmed yet
        'checking': bool(invoice and invoice.payments.filter(status=InvoicePayment.PENDING).exists()),
        'next_payment': _next_payment(sub, state, invoice), 'period': _period(sub, today),
        'notice': _notice(sub, state, today), 'plan_effect': _plan_effect(sub, state, invoice, today),
        'has_plan': sub is not None and (sub.expires_on is not None or invoice is not None),
        # the plan paid for now, and the one the next invoice is for when the handyman switched
        'current': _current(sub, invoice), 'next': _next_plan(sub, invoice),
        'can_cancel': bool(sub and sub.auto_renew and (sub.expires_on or invoice)),
        'grace_days': grace_days(),
    }


def _current(sub, invoice):
    """{name, price, length}: the plan the page calls "Your plan". The paid one while a period runs, else the plan of
    the open invoice, else the chosen plan."""
    if sub is None:
        return None
    if sub.paid_plan and sub.has_access_on(timezone.localdate()):
        return sub.paid_plan
    if invoice is not None:
        return {'code': invoice.subscription_plan, 'name': invoice.plan_label, 'price': invoice.total_amount,
                'length': type(sub.plan_now)(months=invoice.plan_months or sub.plan_now.months).length, 'until': None}
    return {'code': sub.plan, 'name': sub.plan_name, 'price': sub.price, 'length': sub.plan_now.length, 'until': None}


def _next_plan(sub, invoice):
    """{name, price, length, starts}: the plan chosen for the next renewal, when it differs from the paid one."""
    if sub is None or not sub.changes_at_renewal or not sub.has_access_on(timezone.localdate()):
        return None
    if invoice is not None and invoice.subscription_plan == sub.paid_plan['code']:
        return None
    return {'code': sub.plan, 'name': sub.plan_name, 'price': invoice.total_amount if invoice else sub.price,
            'length': sub.plan_now.length, 'starts': sub.paid_plan['until'] + timedelta(days=1),
            'paid': sub.expires_on > sub.paid_plan['until']}             # the next period is already paid for


def _next_payment(sub, state, invoice):
    """{'date', 'text'}: when the handyman has to pay next."""
    if invoice is not None:
        return {'date': invoice.due_date, 'text': 'overdue' if invoice.is_overdue else f'invoice {invoice.number}'}
    if sub is None or state in (NEW, LAPSED, CANCELLED):
        return {'date': None, 'text': 'choose a plan to start'}
    if state == CANCELLING:
        return {'date': None, 'text': 'it will not renew'}
    if state == GRACE:
        return {'date': sub.access_ends_on, 'text': 'renew your plan below'}
    ready = sub.expires_on - timedelta(days=invoice_days_before())
    return {'date': sub.expires_on, 'text': f'invoice ready from {ready.day} {ready:%b}' if ready > timezone.localdate()
            else 'renew your plan below'}


def plan_cards(sub, invoice, options):
    """Add `mine` to each plan card: 'invoice' = its invoice waits for payment, 'current' = paid for now and nothing to
    do yet, 'renew' = their plan, and it is time for the next invoice, 'next' = chosen for the next renewal (another
    plan is paid for now), 'ending' = paid for now, but the next renewal is another plan (the button keeps it).
    '' = another plan. `starts`: when a 'next' plan starts."""
    switched = bool(sub and sub.changes_at_renewal and sub.is_active)
    for card in options:
        card['mine'], card['starts'] = '', None
        card['until'] = sub.paid_plan['until'] if switched else None
        if invoice is not None and invoice.subscription_plan == card['code']:
            card['mine'] = 'invoice'
        elif switched and card['code'] == sub.plan:
            card['mine'], card['starts'] = 'next', sub.paid_plan['until'] + timedelta(days=1)
        elif switched and card['code'] == sub.paid_plan['code']:
            card['mine'] = 'ending'
        elif sub and sub.plan == card['code'] and sub.auto_renew and sub.is_active:
            card['mine'] = 'current' if sub.is_paid and sub.days_left > invoice_days_before() else 'renew'
            if invoice is not None:
                card['mine'] = 'current'
    return options


def _period(sub, today):
    """The paid period that runs now, for the progress bar. None when today is not paid for or the start is unknown."""
    if sub is None or not sub.is_paid_on(today):
        return None
    invoice = sub.invoices.filter(status=Invoice.PAID, period_end=sub.expires_on).order_by('-pk').first()
    if invoice is None or invoice.period_start is None:
        return None                                         # for example after a free extension
    start, end = invoice.period_start, invoice.period_end
    days = (end - start).days + 1
    used = min(max((today - start).days, 0), days)
    return {'start': start, 'end': end, 'percent': round(used * 100 / days), 'days_left': sub.days_left}


def _notice(sub, state, today):
    """The message above everything else, when the handyman has to do something."""
    if state == GRACE:
        left = sub.grace_days_left
        days = 'Today is the last day' if left == 0 else f"{left} day{'s' if left != 1 else ''} left"
        starts = _day(sub.expires_on + timedelta(days=1))
        if sub.open_invoice is None:                         # no invoice yet: nothing can be late
            when = 'Today is the last day to renew' if left == 0 else f'{days} to renew'
            return {'tone': 'warn', 'title': f'Your paid period ended on {_day(sub.expires_on)}. {when}.',
                    'text': f'Renew below to get your invoice. You can take new jobs until {_day(sub.access_ends_on)}. '
                            f'The new period starts on {starts}, right after the old one.'}
        when = days if left == 0 else f'{days} to pay'
        return {'tone': 'warn', 'title': f'Your payment is late. {when}.',
                'text': f'You can take new jobs until {_day(sub.access_ends_on)}. When you pay, the new period starts on '
                        f'{starts}, right after the old one.'}
    if state == LAPSED or (state == AWAITING and sub.expires_on):
        return {'tone': 'bad', 'title': 'You are hidden from search and cannot take new jobs.',
                'text': f'Your subscription ended on {_day(sub.expires_on)}. Pay to be listed again. You can still finish '
                        'the jobs you already have and see your earnings.'}
    if state == CANCELLING:
        return {'tone': 'info', 'title': f'Your subscription ends on {_day(sub.expires_on)}.',
                'text': 'You cancelled it, so it will not renew and no refund is given. Choose a plan below to keep it.'}
    return None


def _plan_effect(sub, state, invoice, today):
    """When a plan chosen now starts. Shown above the plans and in the pop-up that asks first."""
    if invoice is not None:
        return f'A new invoice replaces {invoice.number}. Nothing is charged for the old one.'
    if sub is None or not sub.has_access_on(today):
        return 'You get an invoice now. The plan starts as soon as your payment is confirmed.'
    start = _day(sub.expires_on + timedelta(days=1))
    if sub.is_paid_on(today) and sub.days_left > invoice_days_before():
        return f'Nothing to pay now. The plan starts on {start}, when your current period ends.'
    return f'You get an invoice now. The new period starts on {start}, right after the current one.'


def _day(day):
    return f'{day.day} {day:%b %Y}'
