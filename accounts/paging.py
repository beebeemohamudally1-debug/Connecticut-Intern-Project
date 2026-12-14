"""Server-side pages for the admin lists (spec: 5 to 10 items per page).

A list view sorts and filters its rows, then calls paginate():

    pager = paginate(request, rows, noun='quotation', order='Latest update first')
    return render(request, '...', {'rows': pager.rows, 'pager': pager, ...})

and the template shows the page with {% include "accounts/_pager.html" %}.
The page links keep the search and filters that are in the address (q, status, customer, date...).

find: a link like "?find=est-12" (an id in the list's own keys, see key_of) opens the page that holds
that row, with no filters, so a link to one row's pop-up still works when the row is not on page 1.
"""
from django.core.paginator import Paginator
from django.utils import timezone

PAGE_SIZE = 5          # the same number on every admin list (spec: 5 to 10)


class Pager:
    def __init__(self, page, query, noun, order, param='page', anchor=''):
        self.page = page
        self.param = param
        self.anchor = anchor
        self.rows = list(page.object_list)
        self.total = page.paginator.count
        self.noun = noun
        self.order = order
        self._query = query

    def url(self, number):
        query = self._query.copy()
        if number > 1:
            query[self.param] = number
        text = query.urlencode()
        return ('?' + text if text else '?') + ('#' + self.anchor if self.anchor else '')

    @property
    def start(self):
        return self.page.start_index()

    @property
    def end(self):
        return self.page.end_index()

    @property
    def summary(self):
        if not self.total:
            return ''
        singular, plural = self.noun if isinstance(self.noun, tuple) else (self.noun, _plural(self.noun))
        noun = singular if self.total == 1 else plural
        text = f'Showing {self.start}–{self.end} of {self.total} {noun}'
        return f'{text} · {self.order}' if self.order else text

    @property
    def links(self):
        """Page numbers to show: [{'number', 'url', 'current'}], with None for a gap (...)."""
        last, now = self.page.paginator.num_pages, self.page.number
        shown = sorted({1, last, now - 1, now, now + 1} & set(range(1, last + 1)))
        out, previous = [], 0
        for number in shown:
            if number - previous > 1:
                out.append(None)
            out.append({'number': number, 'url': self.url(number), 'current': number == now})
            previous = number
        return out

    @property
    def has_pages(self):
        return self.page.paginator.num_pages > 1

    @property
    def previous_url(self):
        return self.url(self.page.previous_page_number()) if self.page.has_previous() else ''

    @property
    def next_url(self):
        return self.url(self.page.next_page_number()) if self.page.has_next() else ''


def _plural(noun):
    """quotation -> quotations, activity -> activities (a noun can also be given as (singular, plural))."""
    return noun[:-1] + 'ies' if noun.endswith('y') and noun[-2:-1] not in 'aeiou' else noun + 's'


def paginate(request, rows, *, noun='item', order='', per_page=PAGE_SIZE, find=None, key_of=None, param='page',
             anchor=''):
    """One page of rows (a list or a queryset). find + key_of(row): the page that holds that row.
    param: the name of the page number in the address; a page with two lists gives each its own
    (e.g. 'jobs_page'), and each list's links keep the other list's page.
    anchor: the id of the list's section, so a page link of a list lower on the page lands on that list."""
    paginator = Paginator(rows, per_page)
    query = request.GET.copy()
    query.pop(param, None)
    query.pop('find', None)
    number = request.GET.get(param)
    if find and key_of:
        for index, row in enumerate(rows):
            if key_of(row) == find:
                number = index // per_page + 1
                break
    return Pager(paginator.get_page(number), query, noun, order, param, anchor)


def _value(row, key):
    return row.get(key) if isinstance(row, dict) else getattr(row, key, None)


def filter_rows(request, rows, *, search=(), exact=None):
    """The rows that match the search and filters in the address.
    search: the row keys the search box (?q=) looks in; every word must be found ("alex smith").
    exact: {address name: row key}; e.g. {'role': 'role_key'} keeps the rows whose role_key is ?role=.
    Rows can be dicts or objects. An empty value in the address means "all"."""
    words = request.GET.get('q', '').lower().split()
    wanted = {key: request.GET.get(name, '') for name, key in (exact or {}).items()}
    wanted = {key: value for key, value in wanted.items() if value}
    out = []
    for row in rows:
        if words:
            text = ' '.join(str(_value(row, key) or '') for key in search).lower()
            if not all(word in text for word in words):
                continue
        if any(str(_value(row, key) or '') != value for key, value in wanted.items()):
            continue
        out.append(row)
    return out


def has_filters(request, names=('q',)):
    """Is any of these filters set in the address? (for the "Nothing matches" message)"""
    return any(request.GET.get(name) for name in names)


def filter_by_age(request, rows, date_of, param='date'):
    """The date filter: ?date=7 (last 7 days), 30, 90... or ?date=old (older than 30 days).
    date_of(row) gives the row's date (a date, or a YYYY-MM-DD text)."""
    value = request.GET.get(param, '')
    if not value:
        return rows
    today = timezone.localdate()

    def age(row):
        when = date_of(row)
        if isinstance(when, str):
            when = timezone.datetime.strptime(when, '%Y-%m-%d').date()
        return (today - when).days

    if value == 'old':
        return [row for row in rows if age(row) > 30]
    try:
        days = int(value)
    except ValueError:
        return rows
    return [row for row in rows if age(row) <= days]
