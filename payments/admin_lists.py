"""Admin list pages of the quotation sections: each row's status, the number cards, the search and filters.

The status of each row used to be worked out in the templates and filtered in the browser. It is worked
out here instead, so the server can filter, count and page the rows (accounts/paging.py). The status
names are the same as before (they are the values of the Status filter).
"""
from datetime import timedelta

from django.utils import timezone

from .models import Quotation


def _name(user):
    return (user.get_full_name() or user.username) if user else ''


def quotation_status(q, *, checks=True):
    """Service Quotations / Material Quotations tabs. checks=False: the Material Quotations tab, which has no
    held or returned filter (as before)."""
    if checks and q.status == Quotation.HELD:
        return 'held'
    if checks and q.status == Quotation.RETURNED:
        return 'returned'
    if q.status == Quotation.DRAFT:
        return 'draft'
    if q.status == Quotation.SENT:
        return 'pending'
    if q.status in (Quotation.REVISION_REQUESTED, Quotation.REVISED):
        return 'revision'
    if q.status == Quotation.ACCEPTED:
        return 'paid' if q.is_paid else 'unpaid'
    if q.status == Quotation.DECLINED:
        return 'rejected'
    if q.status == Quotation.EXPIRED:
        return 'expired'
    return 'cancelled'


def estimate_status(e):
    """Earlier estimates tab. Sets e.quote (its quotation, if one was made)."""
    e.quote = e.quotations.first()
    if e.status == 'submitted':
        return 'review'
    if e.status == 'revision_requested':
        return 'handyman'
    if e.status == 'rejected':
        return 'rejected'
    return 'quoted' if e.quote else 'ready'


def purchase_stage(p):
    """Material Quotations - Purchase requests tab (needs p.receipts_waiting from the view)."""
    q = p.quotation
    if p.estimated_cost == 0 and p.status != 'forwarded':
        return 'none'
    if p.status == 'submitted':
        return 'revision' if q else 'admin'
    if p.status == 'revision_requested':
        return 'handyman'
    if p.status == 'rejected':
        return 'rejected'
    if not q or q.status in (Quotation.DECLINED, Quotation.CANCELLED, Quotation.EXPIRED):
        return 'declined'
    if q.status != Quotation.ACCEPTED:
        return 'customer'
    return 'receipts' if p.receipts_waiting else 'accepted'


def quotation_text(q, handyman):
    return ' '.join([q.number, q.request.reference, _name(q.request.customer), _name(handyman),
                     q.request.service_category or '']).lower()


def estimate_text(e):
    return ' '.join([e.request.reference, _name(e.request.customer), _name(e.handyman),
                     e.request.service_category or '']).lower()


def purchase_text(p):
    words = [p.request.reference, f'mr-{p.pk}', _name(p.request.customer), _name(p.handyman),
             p.request.service_category or '']
    if p.quotation:
        words.append(p.quotation.number)
    return ' '.join(words).lower()


def purchase_updated(p):
    q = p.quotation
    when = (q.responded_at if q else None) or p.reviewed_at or p.created_at
    return timezone.localtime(when).date()


class Filters:
    """The search and filters from the address: q (search), status, customer, date (days)."""
    def __init__(self, request):
        get = request.GET
        self.find = get.get('find', '')
        self.q = '' if self.find else get.get('q', '').strip()
        self.status = '' if self.find else get.get('status', '')
        self.customer = '' if self.find else get.get('customer', '')
        try:
            self.days = 0 if self.find else int(get.get('date') or 0)
        except ValueError:
            self.days = 0

    @property
    def active(self):
        return bool(self.q or self.status or self.customer or self.days)

    def keep(self, row):
        """row: has .st, .text, .customer_name, and .updated (a date) for the date filter."""
        if self.status and row.st != self.status:
            return False
        if self.customer and row.customer_name != self.customer:
            return False
        if self.q and self.q.lower() not in row.text:
            return False
        if self.days and (timezone.localdate() - row.updated) > timedelta(days=self.days):
            return False
        return True


def build(rows, request, status_of, text_of, stat_names):
    """Give each row .st, .text and .customer_name; count every status for the number cards (all rows, as
    before); return (shown rows, counts, customer names, filters)."""
    filters = Filters(request)
    counts = dict.fromkeys(stat_names, 0)
    names = set()
    for row in rows:
        row.st = status_of(row)
        row.text = text_of(row)
        row.customer_name = _name(row.request.customer)
        names.add(row.customer_name)
        if row.st in counts:
            counts[row.st] += 1
    shown = [row for row in rows if filters.keep(row)]
    return shown, counts, sorted(names, key=str.lower), filters

