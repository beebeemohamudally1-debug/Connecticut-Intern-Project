"""Administrator view of the Help Centre list: status counts, search and filters (spec 6.7)."""
from datetime import date

from django.db.models import Q

from .models import Ticket

PAGE_SIZE = 5           # spec 6.7: 5 to 10 tickets per page (5 like the other admin lists)
OPENED_BY = [('', 'Anyone'), ('customer', 'Customers'), ('handyman', 'Handymen')]
# Spec 6.7: Open, Answered, Resolved or Denied, Closed. 'Waiting for admin' (the user replied) is kept as its own
# status. Resolved and Denied are closed tickets the administrator gave an outcome; Closed has none.
STATUS_TABS = [
    ('open', 'Open'),
    ('waiting_admin', 'Waiting for admin'),
    ('answered', 'Answered'),
    ('resolved', 'Resolved'),
    ('denied', 'Denied'),
    ('closed', 'Closed'),
]
STATUS_FILTERS = [('', 'All statuses')] + STATUS_TABS


def _date(value):
    try:
        return date.fromisoformat((value or '').strip())
    except ValueError:
        return None


def status_key(status, outcome):
    if status == Ticket.CLOSED:
        return outcome if outcome in (Ticket.RESOLVED, Ticket.DENIED) else 'closed'
    return status


def status_q(key):
    if key == 'closed':
        return Q(status=Ticket.CLOSED) & ~Q(outcome__in=[Ticket.RESOLVED, Ticket.DENIED])
    if key in (Ticket.RESOLVED, Ticket.DENIED):
        return Q(status=Ticket.CLOSED, outcome=key)
    return Q(status=key)


def status_counts(qs):
    counts = {key: 0 for key, _ in STATUS_TABS}
    for status, outcome in qs.order_by().values_list('status', 'outcome'):
        key = status_key(status, outcome)
        counts[key] = counts.get(key, 0) + 1
    return counts


def apply_filters(qs, params):
    """Return (queryset, cleaned values) for the admin filters in the query string."""
    status = params.get('status', '')
    if status not in dict(STATUS_TABS):
        status = ''
    who = params.get('who', '')
    if who not in ('customer', 'handyman'):
        who = ''
    q = (params.get('q') or '').strip()[:100]
    start, end = _date(params.get('from')), _date(params.get('to'))

    if status:
        qs = qs.filter(status_q(status))
    if who:
        qs = qs.filter(opened_by__role=who)
    for word in q.split()[:4]:
        cond = (Q(reference__icontains=word) | Q(subject__icontains=word)
                | Q(opened_by__username__icontains=word) | Q(opened_by__first_name__icontains=word)
                | Q(opened_by__last_name__icontains=word))
        if word.isdigit():
            cond |= Q(reference__iexact=f'HLP-{word}')
        qs = qs.filter(cond)
    if start:
        qs = qs.filter(created_at__date__gte=start)
    if end:
        qs = qs.filter(created_at__date__lte=end)
    return qs, {'status': status, 'who': who, 'q': q,
                'from': start.isoformat() if start else '', 'to': end.isoformat() if end else ''}
