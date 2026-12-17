"""Finance & Accounting reports for the administrator: Payments received, Payouts and Subscriptions.

One page per report, with a date range, totals and a CSV download (add ?export=csv). They only read existing
records, so nothing here changes money or documents.
"""
import csv
from datetime import date
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import render

from accounts.paging import paginate
from .models import Invoice, InvoicePayment, Refund
from .payouts import HandymanPayout

REPORTS = [('received', 'Payments received'), ('payouts', 'Payouts'), ('subscriptions', 'Subscriptions')]


def _dates(request):
    """(start, end, error). A bad or reversed range gives an error and no filtering."""
    values, errors = [], []
    for name, label in (('start', 'start date'), ('end', 'end date')):
        raw = request.GET.get(name, '').strip()
        if not raw:
            values.append(None)
            continue
        try:
            values.append(date.fromisoformat(raw))
        except ValueError:
            values.append(None)
            errors.append(f'Enter a valid {label}.')
    start, end = values
    if start and end and start > end:
        errors.append('The start date cannot be after the end date.')
    return start, end, errors


def _within(queryset, field, start, end):
    if start:
        queryset = queryset.filter(**{f'{field}__gte': start})
    if end:
        queryset = queryset.filter(**{f'{field}__lte': end})
    return queryset


def _total(queryset, field='amount'):
    return queryset.aggregate(total=Sum(field))['total'] or Decimal('0.00')


def _who(invoice):
    if invoice.request_id:
        return str(invoice.request.customer)
    if invoice.subscription_id:
        return str(invoice.subscription.handyman)
    return ''


def _received(start, end):
    payments = (InvoicePayment.objects.filter(status=InvoicePayment.CLEARED)
                .select_related('invoice', 'invoice__request__customer', 'invoice__subscription__handyman', 'recorded_by')
                .order_by('-date_received', '-pk'))
    payments = _within(payments, 'date_received', start, end)
    refunds = _within(Refund.objects.filter(status=Refund.COMPLETED, kind=Refund.REFUND), 'completed_at__date', start, end)
    head = ['Date', 'Invoice', 'Type', 'From', 'Reference', 'Amount (MUR)', 'Confirmed by']
    rows = [[p.date_received.strftime('%d/%m/%Y'), p.invoice.number, p.invoice.get_invoice_type_display(), _who(p.invoice),
             p.reference or '-', p.amount, p.recorded_by or '-'] for p in payments]
    received, refunded = _total(payments), _total(refunds)
    totals = [('Received', received), ('Refunded', refunded), ('Net', received - refunded)]
    return head, rows, totals


def _payouts(start, end):
    payouts = (HandymanPayout.objects.select_related('handyman', 'job', 'batch').order_by('-date_paid', '-pk'))
    payouts = _within(payouts, 'date_paid', start, end)
    head = ['Date paid', 'Payout', 'Statement', 'Handyman', 'Job', 'Labour (MUR)', 'Materials (MUR)', 'Total (MUR)', 'Status']
    rows = [[p.date_paid.strftime('%d/%m/%Y'), p.number, p.batch.number if p.batch_id else '-', p.handyman,
             p.job.reference, p.labour_amount, p.materials_amount, p.amount, p.get_status_display()] for p in payouts]
    totals = [('Labour', _total(payouts, 'labour_amount')), ('Materials', _total(payouts, 'materials_amount')),
              ('Paid out', _total(payouts))]
    return head, rows, totals


def _subscriptions(start, end):
    payments = (InvoicePayment.objects.filter(status=InvoicePayment.CLEARED, invoice__invoice_type=Invoice.SUBSCRIPTION)
                .select_related('invoice', 'invoice__subscription__handyman').order_by('-date_received', '-pk'))
    payments = _within(payments, 'date_received', start, end)
    head = ['Date', 'Invoice', 'Handyman', 'Plan', 'Covers', 'Reference', 'Amount (MUR)']
    rows = []
    for p in payments:
        inv = p.invoice
        covers = (f"{inv.period_start:%d/%m/%Y} to {inv.period_end:%d/%m/%Y}" if inv.period_start and inv.period_end else '-')
        rows.append([p.date_received.strftime('%d/%m/%Y'), inv.number, _who(inv),
                     inv.get_subscription_plan_display() or '-', covers, p.reference or '-', p.amount])
    open_invoices = _within(Invoice.objects.filter(invoice_type=Invoice.SUBSCRIPTION, status=Invoice.ISSUED),
                            'issued_at__date', start, end)
    totals = [('Paid', _total(payments)), ('Payments', Decimal(len(rows))),
              ('Invoiced, not paid yet', _total(open_invoices, 'total_amount'))]
    return head, rows, totals


BUILDERS = {'received': _received, 'payouts': _payouts, 'subscriptions': _subscriptions}


@login_required
def finance_report(request, kind='received'):
    if getattr(request.user, 'role', None) != 'admin':
        raise PermissionDenied
    kind = kind if kind in BUILDERS else 'received'
    start, end, errors = _dates(request)
    if errors:
        start = end = None                          # show everything rather than a half-filtered list
    head, rows, totals = BUILDERS[kind](start, end)
    title = dict(REPORTS)[kind]

    if request.GET.get('export') == 'csv' and not errors:
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{kind}-report.csv"'
        writer = csv.writer(response)
        writer.writerow(head)
        for row in rows:
            writer.writerow([_csv_safe(cell) for cell in row])
        return response

    pager = paginate(request, rows, noun='row', anchor='report')
    return render(request, 'payments/finance_report.html', {
        'kind': kind, 'title': title, 'reports': REPORTS, 'head': head, 'pager': pager, 'rows': pager.rows,
        'count': len(rows), 'totals': totals, 'errors': errors,
        'start': request.GET.get('start', ''), 'end': request.GET.get('end', ''),
    })


def _csv_safe(value):
    """A cell that starts with = + - @ could run as a formula in Excel, so it is written as text."""
    text = '' if value is None else str(value)
    risky = text[:1] in ('=', '+', '@') or (len(text) > 1 and text[:1] == '-' and not _is_number(text))
    return "'" + text if risky else text


def _is_number(text):
    try:
        Decimal(text)
        return True
    except Exception:
        return False
