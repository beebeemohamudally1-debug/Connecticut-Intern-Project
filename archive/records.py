"""What the Archive pages show: the rows of the list and the facts of one record (which records a person may open is in
services.own). An administrator sees everything. A customer or handyman sees only their own records, and never the
other side's money, messages or internal notes."""
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequestAssignment
from complaints.models import Complaint
from complaints.views import _visible_messages
from helpdesk.models import Ticket
from payments.models import Invoice, InvoicePayment, Quotation

from .services import APPOINTMENTS, COMPLAINTS, INVOICES, JOBS, QUOTATIONS, REQUESTS, TICKETS, holder, in_archive

KINDS = [
    # key, name of one, name in the filter
    (REQUESTS, 'Request', 'Requests'),
    (APPOINTMENTS, 'Appointment', 'Appointments'),
    (JOBS, 'Job', 'Jobs'),
    (QUOTATIONS, 'Quotation', 'Quotations'),
    (COMPLAINTS, 'Complaint', 'Complaints'),
    (TICKETS, 'Ticket', 'Help Centre tickets'),
    (INVOICES, 'Invoice', 'Paid invoices'),
]
KIND_NAMES = {key: one for key, one, _ in KINDS}
# Quotations the customer was never sent
HIDDEN_QUOTATIONS = ['draft', 'held', 'returned']


def name_of(user):
    return (user.get_full_name() or user.get_username()) if user else '-'


def day(moment):
    """A date or a moment as '17 Dec 2026' in local time."""
    if not moment:
        return '-'
    if hasattr(moment, 'hour'):
        moment = timezone.localtime(moment)
    return f'{moment:%d %b %Y}'


def quotation_type(quotation):
    return {Quotation.SERVICE: 'Service quotation', Quotation.FINAL: 'Final materials', Quotation.EXTRA: 'Higher material cost'}.get(
        quotation.quotation_type, f'{quotation.get_quotation_type_display()} quotation')


def appointment_ref(appointment, role):
    """The same number as the appointment pages: APT-1005 for everybody."""
    return appointment.reference

# ------------------------------------------------------------------ search
SEARCH = {
    # kind: (fields everybody can search, the people on the record: searched by name)
    REQUESTS: (['reference', 'service_category', 'jobs__reference'], ['customer', 'jobs__handyman']),
    APPOINTMENTS: (['service_request__reference', 'service_request__service_category'], ['service_request__customer', 'handyman']),
    JOBS: (['reference', 'service_name'], ['customer', 'handyman']),
    QUOTATIONS: (['number', 'request__reference', 'request__service_category'], ['request__customer', 'labour_estimate__handyman']),
    COMPLAINTS: (['reference', 'subject', 'job__reference'], ['submitted_by', 'against']),
    TICKETS: (['reference', 'subject'], ['opened_by']),
    INVOICES: (['number', 'request__reference'], ['request__customer', 'subscription__handyman']),
}


def search(kind, rows, text, role):
    """Every word must be found: in the reference or title, or in the name of a person on the record."""
    fields, people = SEARCH[kind]
    if role != 'admin' and kind == INVOICES:
        people = []
    for word in text.split()[:8]:
        found = Q()
        for field in fields:
            found |= Q(**{f'{field}__icontains': word})
        for person in people:
            for part in ('first_name', 'last_name', 'username'):
                found |= Q(**{f'{person}__{part}__icontains': word})
        if kind == APPOINTMENTS:        # APT-1005: made from the id, not saved
            number = word.upper().removeprefix('APT-')
            if word.upper().startswith('APT-') and number.isascii() and number.isdigit() and len(number) < 12:
                found |= Q(pk=int(number) - 1000)
        rows = rows.filter(found)
    return rows.distinct()


# ------------------------------------------------------------------ the rows of the list
def _handyman_of(service_request):
    job = next(iter(sorted(service_request.jobs.all(), key=lambda j: -j.pk)), None)
    if job:
        return job.handyman
    accepted = [a for a in service_request.handyman_responses.all() if a.status == ServiceRequestAssignment.STATUS_ACCEPTED]
    return accepted[-1].handyman if accepted else None


def invoice_status(invoice, role):
    """(css status, label) for an invoice. The customer sees refunds, as on their invoice list; the admin keeps the
    invoice's own status (a refund is a separate record, listed on the invoice page) and handymen see no invoices."""
    if role != 'customer':
        return invoice.status, invoice.status_label
    from payments.invoice_display import customer_badge
    label = customer_badge(invoice)
    return (invoice.status if label == invoice.status_label else 'closed'), label


def row(kind, record, user, role):
    """One line of the list. The person shown is the customer for the administrator and the handyman,
    and the handyman for the customer."""
    if kind == REQUESTS:
        person = _handyman_of(record) if role == 'customer' else record.customer
        data = (record.reference, record.service_category or 'Service request', person, record.status, record.get_status_display())
    elif kind == APPOINTMENTS:
        person = record.handyman if role == 'customer' else record.service_request.customer
        title = f'{record.get_appointment_type_display()}, {day(record.appointment_date)}'
        data = (appointment_ref(record, role), title, person, record.status, record.get_status_display())
    elif kind == JOBS:
        person = record.handyman if role == 'customer' else record.customer
        data = (record.reference, record.service_name, person, record.status, record.get_status_display())
    elif kind == QUOTATIONS:
        person = record.handyman if role == 'customer' else record.request.customer
        title = f'{quotation_type(record)}, {record.request.reference}'
        data = (record.number, title, person, record.status, record.get_status_display())
    elif kind == COMPLAINTS:
        person = record.submitted_by if role == 'admin' or record.submitted_by_id != user.pk else record.against
        data = (record.reference, record.subject, person, record.status, record.get_status_display())
    elif kind == TICKETS:
        data = (record.reference, record.subject, record.opened_by if role == 'admin' else None, record.status, record.status_label)
    else:
        person = (record.request.customer if record.request_id else record.subscription.handyman) if role == 'admin' else None
        about = record.request.reference if record.request_id else f'{record.get_subscription_plan_display()} plan'
        data = (record.number, f'{record.get_invoice_type_display()}, {about}', person, *invoice_status(record, role))
    reference, title, person, status, status_label = data
    return {'kind': kind, 'kind_label': KIND_NAMES[kind], 'reference': reference, 'title': title,
            'person': name_of(person) if person else '-', 'status': status, 'status_label': status_label,
            'archived': day(record.filed_at), 'url': reverse('archive:detail', args=[kind, record.pk]),
            'record': record}


def rows_for(keys, user, role):
    """The list rows for [(kind, pk)], in the same order."""
    records = {}
    for kind in KIND_NAMES:
        ids = [pk for k, pk in keys if k == kind]
        if ids:
            found = in_archive(kind, user, role)
            if kind == REQUESTS:
                found = found.prefetch_related('jobs__handyman', 'handyman_responses__handyman')
            records.update({(kind, r.pk): r for r in found.filter(pk__in=ids)})
    return [row(*key[:1], records[key], user, role) for key in keys if key in records]


# ------------------------------------------------------------------ one record, read only
def money(amount):
    return f'MUR {amount:,.2f}'



def _related(kind, record, user, role):
    """The address of a related record when it is in this person's archive too, else ''."""
    there = in_archive(kind, user, role).filter(pk=record.pk).exists()
    return reverse('archive:detail', args=[kind, record.pk]) if there else ''


def _materials(purchase, role):
    """The materials and the shop receipts: for the administrator and the handyman who bought them."""
    lines = [{'name': 'Materials', 'info': ', '.join(i.strip() for i in purchase.items.splitlines() if i.strip())}]
    for r in purchase.receipts.order_by('pk'):
        lines.append({'name': 'Shop receipt', 'info': f'{money(r.amount_spent)}, {r.get_status_display().lower()}',
                      'file': reverse('payments:material_receipt_image', args=[r.pk]) if r.image and role == 'admin' else ''})
    return lines


def _tickets(tickets, user, role):
    """The Help Centre tickets about a job: all of them for the administrator, and only their own for the others."""
    if role != 'admin':
        tickets = tickets.filter(opened_by=user)
    return [{'name': f'Ticket {t.reference}', 'info': f'{t.subject}, {t.status_label.lower()}',
             'url': _related(TICKETS, t, user, role)} for t in tickets.select_related('opened_by', 'job').order_by('pk')]


def _request(sr, user, role):
    facts = [('Service', sr.service_category or 'Service request'), ('Status', sr.get_status_display())]
    if role != 'customer':
        facts.append(('Customer', sr.contact_name or name_of(sr.customer)))
    if role != 'handyman':
        facts.append(('Handyman', name_of(_handyman_of(sr))))
    facts += [('Address', sr.service_address or '-'), ('Requested on', day(sr.created_at))]

    jobs = sr.jobs.prefetch_related('time_logs')
    appointments = sr.appointments.select_related('service_request', 'service_request__customer', 'handyman')
    complaints = Complaint.objects.filter(job__service_request=sr).select_related('submitted_by', 'against', 'job')
    if role == 'handyman':
        jobs, appointments = jobs.filter(handyman=user), appointments.filter(handyman=user)
    if role != 'admin':
        complaints = complaints.filter(Q(submitted_by=user) | Q(against=user))
    lines = []
    for job in jobs:
        done = f'completed {day(job.completed_at)}' if job.completed_at else job.get_status_display().lower()
        lines.append({'name': f'Job {job.reference}', 'info': f'{done}, {job.time_taken_label[0].lower()}{job.time_taken_label[1:]}'})
    for a in appointments:
        lines.append({'name': f'{a.get_appointment_type_display()} {appointment_ref(a, role)}',
                      'info': f'{day(a.appointment_date)}, {a.get_time_slot_display().lower()}, {a.get_status_display().lower()}',
                      'url': _related(APPOINTMENTS, a, user, role)})
    quotations = sr.quotations.exclude(status=Quotation.DRAFT).order_by('pk')
    if role == 'customer':
        quotations = quotations.exclude(status__in=HIDDEN_QUOTATIONS).exclude(status='replaced', sent_at__isnull=True)
    elif role == 'handyman':            # only the ones he made
        quotations = quotations.filter(quotation_type=Quotation.SERVICE, labour_estimate__handyman=user)
    for q in quotations:
        lines.append({'name': f'Quotation {q.number}', 'info': f'{money(q.total_amount)}, {q.get_status_display().lower()}',
                      'url': _related(QUOTATIONS, q, user, role), 'pdf': reverse('payments:quotation_pdf', args=[q.pk])})
    if role != 'customer':
        purchases = sr.material_requests.all() if role == 'admin' else sr.material_requests.filter(handyman=user)
        for purchase in purchases:
            lines += _materials(purchase, role)
    if role != 'handyman':              # the invoices are between the customer and HandyConnect
        invoices = sr.invoices.select_related('request', 'request__customer', 'subscription').order_by('pk')
        if role == 'customer':
            invoices = invoices.exclude(status=Invoice.CANCELLED)
        for i in invoices:
            lines.append({'name': f'Invoice {i.number}', 'info': f'{money(i.total_amount)}, {invoice_status(i, role)[1].lower()}',
                          'url': _related(INVOICES, i, user, role), 'pdf': reverse('payments:invoice_pdf', args=[i.pk])})
    if role != 'customer':
        for job in jobs:
            payout = getattr(job, 'payout', None)
            if payout:
                lines.append({'name': f'Payout {payout.number}', 'info': f'{money(payout.amount)}, confirmed {day(payout.confirmed_at)}',
                              'pdf': reverse('payments:payout_pdf', args=[payout.pk])})
    for c in complaints:
        lines.append({'name': f'Complaint {c.reference}', 'info': f'{c.subject}, {c.get_status_display().lower()}',
                      'url': _related(COMPLAINTS, c, user, role)})
    lines += _tickets(Ticket.objects.filter(job__service_request=sr), user, role)
    return {'heading': sr.reference, 'title': sr.service_category or 'Service request', 'facts': facts,
            'text_title': 'What was asked', 'text': sr.problem_description, 'lines_title': 'What happened', 'lines': lines}


def _appointment(a, user, role):
    facts = [('Type', a.get_appointment_type_display()), ('Status', a.get_status_display()),
             ('Date', f'{day(a.appointment_date)}, {a.get_time_slot_display().lower()}'),
             ('Service', a.service_request.service_category or 'Service request')]
    if role != 'customer':
        facts.append(('Customer', name_of(a.service_request.customer)))
    if role != 'handyman':
        facts.append(('Handyman', name_of(a.handyman)))
    if a.cancellation_reason:
        facts.append(('Cancelled because', a.cancellation_reason))
    url = _related(REQUESTS, a.service_request, user, role)
    return {'heading': appointment_ref(a, role), 'title': a.get_appointment_type_display(), 'facts': facts,
            'text_title': 'Notes', 'text': a.notes, 'lines_title': 'Belongs to',
            'lines': [{'name': f'Request {a.service_request.reference}', 'info': a.service_request.get_status_display(), 'url': url}]}


def _job(j, user, role):
    facts = [('Service', j.service_name), ('Status', j.get_status_display())]
    if role != 'customer':
        facts.append(('Customer', name_of(j.customer)))
    if role != 'handyman':
        facts.append(('Handyman', name_of(j.handyman)))
    facts += [('Address', j.address or '-'), ('Completed on', day(j.completed_at)), ('Time taken', j.time_taken_label)]
    complaints = j.complaints.select_related('submitted_by', 'against', 'job')
    if role != 'admin':
        complaints = complaints.filter(Q(submitted_by=user) | Q(against=user))
    lines = [{'name': f'Complaint {c.reference}', 'info': f'{c.subject}, {c.get_status_display().lower()}',
              'url': _related(COMPLAINTS, c, user, role)} for c in complaints]
    lines += _tickets(Ticket.objects.filter(job=j), user, role)
    return {'heading': j.reference, 'title': j.service_name, 'facts': facts, 'text_title': 'The work', 'text': j.description,
            'lines_title': 'What happened', 'lines': lines}


def _quotation(q, user, role):
    facts = [('Type', quotation_type(q)), ('Status', q.get_status_display()), ('Total', money(q.total_amount)),
             ('Created on', day(q.created_at)), ('Answered on', day(q.responded_at)),
             ('Service', q.request.service_category or 'Service request')]
    if role != 'customer':
        facts.append(('Customer', name_of(q.request.customer)))
    if role != 'handyman':
        facts.append(('Handyman', name_of(q.handyman)))
    if q.revision_number > 1:
        facts.append(('Version', q.revision_number))
    lines = [{'name': f'Request {q.request.reference}', 'info': q.request.get_status_display(),
              'url': _related(REQUESTS, q.request, user, role)}]
    if q.status != Quotation.DRAFT:
        lines.insert(0, {'name': 'Quotation', 'info': q.number, 'pdf': reverse('payments:quotation_pdf', args=[q.pk])})
    purchase = getattr(q, 'purchase_request', None)
    if purchase and role != 'customer':
        lines += _materials(purchase, role)
    return {'heading': q.number, 'title': quotation_type(q), 'facts': facts, 'text_title': 'The work',
            'text': q.work_description, 'lines_title': 'Documents', 'lines': lines}


def _complaint(c, user, role):
    facts = [('Status', c.get_status_display()), ('Sent by', name_of(c.submitted_by)), ('About', name_of(c.against)),
             ('Job', c.job.reference), ('Reason', c.get_category_display()), ('Resolved on', day(c.resolved_at))]
    messages = [{'who': name_of(m.author), 'when': m.created_at, 'body': m.body}
                for m in _visible_messages(c, user, role).order_by('created_at', 'pk')]
    return {'heading': c.reference, 'title': c.subject, 'facts': facts, 'text_title': 'What was reported',
            'text': c.description, 'outcome': c.outcome, 'messages': messages}


def _ticket(t, user, role):
    facts = [('Status', t.status_label), ('Category', t.get_category_display()), ('Opened on', day(t.created_at)),
             ('Closed on', day(t.closed_at))]
    if role == 'admin':
        facts.insert(0, ('Opened by', name_of(t.opened_by)))
    if t.job_id:
        facts.append(('Job', t.job.reference))
    messages = [{'who': 'HandyConnect support' if m.from_admin and role != 'admin' else name_of(m.author),
                 'when': m.created_at, 'body': m.body} for m in t.messages.select_related('author')]
    return {'heading': t.reference, 'title': t.subject, 'facts': facts, 'messages': messages}


def _invoice(i, user, role):
    facts = [('Type', i.get_invoice_type_display()), ('Status', invoice_status(i, role)[1]), ('Total', money(i.total_amount)),
             ('Issued on', day(i.issued_at))]
    if i.request_id:
        facts.append(('Request', i.request.reference))
    else:
        facts += [('Plan', i.get_subscription_plan_display() or '-'), ('Period', f'{day(i.period_start)} to {day(i.period_end)}')]
    if role == 'admin':
        facts.append(('Paid by', name_of(i.request.customer if i.request_id else i.subscription.handyman)))
    lines = [{'name': 'Invoice', 'info': i.number, 'pdf': reverse('payments:invoice_pdf', args=[i.pk])}]
    for p in i.payments.filter(status=InvoicePayment.CLEARED).order_by('date_received', 'pk'):
        receipt = getattr(p, 'receipt', None)
        lines.append({'name': f'Payment {receipt.number}' if receipt else 'Payment',
                      'info': f'{money(p.amount)}, received {day(p.date_received)}',
                      'pdf': reverse('payments:receipt_pdf', args=[receipt.pk]) if receipt else ''})
    for r in i.refunds.exclude(status='cancelled').order_by('pk'):
        lines.append({'name': r.get_kind_display(), 'info': f'{money(r.amount)}, {r.customer_status.lower()}',
                      'pdf': reverse('payments:refund_pdf', args=[r.pk])})
    return {'heading': i.number, 'title': i.get_invoice_type_display(), 'facts': facts,
            'text_title': 'Reason', 'text': i.reason, 'lines_title': 'Documents', 'lines': lines}


DETAILS = {REQUESTS: _request, APPOINTMENTS: _appointment, JOBS: _job, QUOTATIONS: _quotation,
           COMPLAINTS: _complaint, TICKETS: _ticket, INVOICES: _invoice}


def detail(kind, record, user, role):
    data = DETAILS[kind](record, user, role)
    target, pk = holder(kind, record, user, role)       # its request, when it was archived with it
    data.update(kind=kind, kind_label=KIND_NAMES[kind], archived=day(record.filed_at), with_request=target != kind,
                unarchive_url=reverse('archive:unarchive', args=[target, pk]))
    return data
