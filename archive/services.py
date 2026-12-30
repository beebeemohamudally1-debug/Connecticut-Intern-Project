"""The archive (spec 6.9): finished records leave the normal lists and move to the Archive page.

Nothing is deleted or changed, and Reports still count everything. Each portal has its own archive (ArchiveEntry), so
archiving or unarchiving in one portal never changes the other two. The administrators share one.

What can be archived:
    request         completed or cancelled. Its jobs, appointments, quotations and paid invoices go with it
    appointment     completed or cancelled
    quotation       declined, expired or cancelled, or its request is finished. Replaced versions are never in the lists
    invoice         paid
    complaint       resolved
    ticket          closed
    job             completed or cancelled. Normally it goes with its request; this is for a job without a request, or
                    one that is finished while its request is still open

Two ways:
    automatic   the website does it every ARCHIVE_EVERY_DAYS (30) for records finished more than ARCHIVE_AFTER_DAYS
                (30) ago: archive/middleware.py, or python manage.py archive_records
    by hand     the Archive and Unarchive buttons (archive/views.py)

Both refuse a record that still needs something from that person (see blocker).
"""
import logging
from datetime import datetime, timedelta, timezone as tz

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Exists, F, Max, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment
from complaints.models import Complaint
from helpdesk.models import Ticket
from jobs.models import Job
from jobs.permissions import get_role
from payments.completion import JobCompletion
from payments.kept import KeptAmount
from payments.models import Invoice, InvoicePayment, MaterialReceipt, Quotation, Refund
from payments.payouts import HandymanPayout

from .models import ArchiveEntry, ArchiveSchedule

logger = logging.getLogger(__name__)

REQUESTS, APPOINTMENTS, JOBS, QUOTATIONS, COMPLAINTS, TICKETS, INVOICES = (
    ArchiveEntry.REQUESTS, ArchiveEntry.APPOINTMENTS, ArchiveEntry.JOBS, ArchiveEntry.QUOTATIONS, ArchiveEntry.COMPLAINTS,
    ArchiveEntry.TICKETS, ArchiveEntry.INVOICES)
KINDS = (REQUESTS, APPOINTMENTS, QUOTATIONS, INVOICES, COMPLAINTS, TICKETS, JOBS)      # the requests first: the others may go with them
# The records that also leave the lists when their request is archived
REQUEST_FIELD = {APPOINTMENTS: 'service_request_id', INVOICES: 'request_id', JOBS: 'service_request_id',
                 QUOTATIONS: 'request_id'}
FINISHED = (ServiceRequest.STATUS_COMPLETED, ServiceRequest.STATUS_CANCELLED)
# Whose record it is, for each portal. A handyman's requests are in _handyman_requests().
OWNERS = {
    'customer': {REQUESTS: ['customer'], APPOINTMENTS: ['service_request__customer'], JOBS: ['customer'],
                 QUOTATIONS: ['request__customer'], INVOICES: ['request__customer'],
                 COMPLAINTS: ['submitted_by', 'against'], TICKETS: ['opened_by']},
    'handyman': {APPOINTMENTS: ['handyman'], JOBS: ['handyman'], QUOTATIONS: ['labour_estimate__handyman'],
                 INVOICES: ['subscription__handyman'],      # only his own subscription invoices, never the customer's
                 COMPLAINTS: ['submitted_by', 'against'], TICKETS: ['opened_by']},
}


def archive_after_days():
    return getattr(settings, 'ARCHIVE_AFTER_DAYS', 30)


def archive_every_days():
    return getattr(settings, 'ARCHIVE_EVERY_DAYS', 30)


def entries(user, role, kind=None):
    """This person's own archive. All the administrators share one."""
    rows = ArchiveEntry.objects.filter(user=None if role == 'admin' else user)
    return rows.filter(kind=kind) if kind else rows


# ------------------------------------------------------------------ whose records
def _all(kind, role):
    """Every record of one kind that this portal can show, for all its users."""
    if kind == REQUESTS:
        return ServiceRequest.objects.select_related('customer')
    if kind == APPOINTMENTS:
        return Appointment.objects.select_related('service_request', 'service_request__customer', 'handyman')
    if kind == JOBS:
        return Job.objects.select_related('service_request', 'customer', 'handyman')
    if kind == QUOTATIONS:          # the same ones as in the quotation lists of the portal
        rows = (Quotation.objects.exclude(status=Quotation.REPLACED)
                .select_related('request', 'request__customer', 'labour_estimate__handyman'))
        if role == 'admin':
            return rows.filter(quotation_type__in=[Quotation.SERVICE, Quotation.LABOUR, Quotation.MATERIAL])
        if role == 'customer':      # not the ones that were never sent to him
            return rows.exclude(status__in=[Quotation.DRAFT, Quotation.HELD, Quotation.RETURNED])
        return rows.filter(quotation_type=Quotation.SERVICE)
    if kind == COMPLAINTS:
        return Complaint.objects.select_related('submitted_by', 'against', 'job')
    if kind == TICKETS:
        return Ticket.objects.select_related('opened_by', 'job')
    return Invoice.objects.select_related('request', 'request__customer', 'subscription', 'subscription__handyman')


def _handyman_requests(user):
    """The requests he accepted or worked on, not the ones he declined."""
    return (Q(pk__in=ServiceRequestAssignment.objects.filter(
                handyman=user, status=ServiceRequestAssignment.STATUS_ACCEPTED).values('service_request'))
            | Q(pk__in=Job.objects.filter(handyman=user, service_request__isnull=False).values('service_request')))


def own(kind, user, role):
    """Every record of one kind that belongs to this person, archived or not."""
    rows = _all(kind, role)
    if role == 'admin':
        return rows
    if role == 'handyman' and kind == REQUESTS:
        return rows.filter(_handyman_requests(user))
    if role not in OWNERS:          # no portal, for example the role admin without staff access: no archive
        return rows.none()
    mine = Q()
    for field in OWNERS[role][kind]:
        mine |= Q(**{field: user})
    return rows.filter(mine)


# ------------------------------------------------------------------ in the lists, or on the Archive page
def with_filed_at(rows, kind, user, role):
    """Add `filed_at`: when this person's archive got the record, or empty when it is in the normal lists."""
    def moment(entry_kind, field):
        return Subquery(entries(user, role, entry_kind).filter(object_id=OuterRef(field)).values('archived_at')[:1])

    if kind in REQUEST_FIELD:       # archived with its request, or on its own
        filed_at = Coalesce(moment(REQUESTS, REQUEST_FIELD[kind]), moment(kind, 'pk'))
        if kind == INVOICES:        # an invoice still waiting for money never leaves the lists (paid or refund-closed may)
            filed_at = Case(When(_finished(INVOICES), then=filed_at))
        return rows.annotate(filed_at=filed_at)
    if kind == TICKETS:             # the Help Centre's own command (archive_tickets) archives for everybody
        has_entry = Exists(entries(user, role, TICKETS).filter(object_id=OuterRef('pk')))
        return rows.annotate(filed_at=Case(When(has_entry, then=moment(TICKETS, 'pk')), default=F('archived_at')))
    return rows.annotate(filed_at=moment(kind, 'pk'))


def in_lists(rows, kind, user):
    """The rows without the ones this person archived: for the normal lists."""
    return with_filed_at(rows, kind, user, get_role(user)).filter(filed_at__isnull=True)


def in_archive(kind, user, role):
    """The archived records of one kind that this person may open."""
    return with_filed_at(own(kind, user, role), kind, user, role).filter(filed_at__isnull=False)


def materials_in_lists(purchases, user, keep=None):
    """Material requests have no archive of their own: they follow their quotation or request. One with a receipt that
    waits for a check or a replacement stays, because somebody still has to act. `keep` is one opened from a link."""
    role = get_role(user)
    gone = purchases.filter(Q(quotation__in=in_archive(QUOTATIONS, user, role).values('pk'))
                            | Q(request__in=in_archive(REQUESTS, user, role).values('pk'))).prefetch_related('receipts')
    hidden = [p.pk for p in gone if p.pk != keep and not p.replacements_needed
              and not any(r.status == MaterialReceipt.SUBMITTED for r in p.receipts.all())]
    return purchases.exclude(pk__in=hidden)


def is_archived(kind, record, user):
    return in_archive(kind, user, get_role(user)).filter(pk=record.pk).exists()


# ------------------------------------------------------------------ what cannot be archived yet
def _not_confirmed(role, **job):
    """The customer still has to confirm that the job is complete, or reported a problem that is not settled. A job
    without a completion record is older than this step and counts as confirmed (payments/completion.py)."""
    who = 'you have' if role == 'customer' else 'the customer has'
    return [
        (f'{who} not confirmed that the job is complete', Exists(JobCompletion.objects.filter(
            status=JobCompletion.WAITING, **job))),
        ('a problem reported on the job is not settled', Exists(JobCompletion.objects.filter(
            status=JobCompletion.PROBLEM, **job))),
    ]


def _open_work(user, role):
    """[(why, condition on ServiceRequest)]: each one means something is still open for this person. `user` can also
    be an OuterRef, so that one query checks the requests of all the customers.
    A customer is never told about the payout, and a handyman never about the customer's payments."""
    this = OuterRef('pk')
    mine = {'handyman': user} if role == 'handyman' else {}
    involved = Q() if role == 'admin' else Q(submitted_by=user) | Q(against=user)
    opened = {} if role == 'admin' else {'opened_by': user}
    rows = [
        *_not_confirmed(role, job__service_request=this, **{f'job__{k}': v for k, v in mine.items()}),
        ('a job is still open', Exists(Job.objects.filter(service_request=this, status__in=Job.OPEN_STATUSES, **mine))),
        ('an appointment is still open', Exists(Appointment.objects.filter(
            service_request=this, status__in=[Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED], **mine))),
        ('a complaint is still open', Exists(Complaint.objects.filter(involved, job__service_request=this)
                                             .exclude(status=Complaint.RESOLVED))),
        ('a Help Centre ticket is still open', Exists(Ticket.objects.filter(job__service_request=this, **opened)
                                                      .exclude(status=Ticket.CLOSED))),
    ]
    if role != 'handyman':
        undecided = Invoice.objects.filter(
            request=this, request__status=ServiceRequest.STATUS_CANCELLED, status=Invoice.PAID,
            invoice_type__in=[Invoice.JOB, Invoice.ADDITIONAL],
        ).exclude(pk__in=Refund.objects.exclude(status=Refund.CANCELLED).values('invoice')
                  ).exclude(pk__in=KeptAmount.objects.filter(amount__isnull=False).values('invoice'))
        rows += [
            ('an invoice is not paid', Exists(Invoice.objects.filter(request=this, status=Invoice.ISSUED)
                                              .exclude(pk__in=Refund.objects.exclude(status=Refund.CANCELLED).values('invoice')))),
            ('a payment is waiting to be checked', Exists(InvoicePayment.objects.filter(
                invoice__request=this, status=InvoicePayment.PENDING))),
            ('a refund or credit is being processed', Exists(Refund.objects.filter(
                invoice__request=this, status=Refund.PENDING))),
            ('it was paid and then cancelled, and no refund or credit has been decided', Exists(undecided)),
        ]
    if role != 'customer':
        rows.append(('you have not confirmed the payout' if role == 'handyman' else 'the handyman has not confirmed the payout',
                     Exists(Job.objects.filter(service_request=this, status=Job.COMPLETED, **mine)
                            .exclude(pk__in=HandymanPayout.objects.filter(status=HandymanPayout.CONFIRMED).values('job')))))
    return rows


def _open_job(user, role):
    """The same for a job on its own."""
    involved = Q() if role == 'admin' else Q(submitted_by=user) | Q(against=user)
    opened = {} if role == 'admin' else {'opened_by': user}
    rows = [
        *_not_confirmed(role, job=OuterRef('pk')),
        ('a complaint is still open', Exists(Complaint.objects.filter(involved, job=OuterRef('pk')).exclude(status=Complaint.RESOLVED))),
        ('a Help Centre ticket is still open', Exists(Ticket.objects.filter(job=OuterRef('pk'), **opened)
                                                      .exclude(status=Ticket.CLOSED))),
    ]
    if role != 'customer':
        rows.append(('you have not confirmed the payout' if role == 'handyman' else 'the handyman has not confirmed the payout',
                     Q(service_request__isnull=False, status=Job.COMPLETED)
                     & ~Exists(HandymanPayout.objects.filter(job=OuterRef('pk'), status=HandymanPayout.CONFIRMED))
                     | Exists(HandymanPayout.objects.filter(job=OuterRef('pk')).exclude(status=HandymanPayout.CONFIRMED))))
    if role != 'handyman':
        rows.append(('an invoice is not paid', Exists(Invoice.objects.filter(
            request=OuterRef('service_request'), status=Invoice.ISSUED)
            .exclude(pk__in=Refund.objects.exclude(status=Refund.CANCELLED).values('invoice')))))
    return rows


_OPEN_INVOICE = [
    ('a payment is waiting to be checked', Exists(InvoicePayment.objects.filter(
        invoice=OuterRef('pk'), status=InvoicePayment.PENDING))),
    ('a refund or credit is being processed', Exists(Refund.objects.filter(invoice=OuterRef('pk'), status=Refund.PENDING))),
    ('it was paid and then cancelled, and no refund or credit has been decided',
     Q(request__status=ServiceRequest.STATUS_CANCELLED, invoice_type__in=[Invoice.JOB, Invoice.ADDITIONAL])
     & ~Exists(Refund.objects.filter(invoice=OuterRef('pk')).exclude(status=Refund.CANCELLED))
     & ~Exists(KeptAmount.objects.filter(invoice=OuterRef('pk'), amount__isnull=False))),
]


def _finished(kind):
    """The records of one kind that are finished, as a condition."""
    if kind == REQUESTS:
        return Q(status__in=FINISHED)
    if kind == COMPLAINTS:
        return Q(status=Complaint.RESOLVED)
    if kind == TICKETS:
        return Q(status=Ticket.CLOSED)
    if kind == APPOINTMENTS:
        return Q(status__in=[Appointment.STATUS_COMPLETED, Appointment.STATUS_CANCELLED])
    if kind == QUOTATIONS:          # an accepted one is needed until the work is over
        return (Q(status__in=[Quotation.DECLINED, Quotation.CANCELLED, Quotation.EXPIRED])
                | Q(request__status__in=FINISHED))
    if kind == JOBS:
        return Q(status__in=[Job.COMPLETED, Job.CANCELLED])
    # paid, or closed by a refund (Invoice.closed_by_refund): no more money is coming in. _OPEN_INVOICE still holds
    # one back while a refund or a reported payment is being processed
    return Q(status=Invoice.PAID) | Q(status=Invoice.ISSUED) & Exists(
        Refund.objects.filter(invoice=OuterRef('pk')).exclude(status=Refund.CANCELLED))


def finished(kind, user, role):
    """The person's records of one kind that are finished: the ones with an Archive button."""
    return own(kind, user, role).filter(_finished(kind))


def is_finished(kind, record):
    """The same rule as finished(), for one record that the page has already loaded: it needs no query."""
    if kind == REQUESTS:
        return record.status in FINISHED
    if kind == QUOTATIONS:
        return record.status != Quotation.REPLACED and (
            record.status in (Quotation.DECLINED, Quotation.CANCELLED, Quotation.EXPIRED)
            or record.request.status in FINISHED)
    if kind == INVOICES:
        return record.status == Invoice.PAID or record.closed_by_refund
    return record.status in {
        APPOINTMENTS: (Appointment.STATUS_COMPLETED, Appointment.STATUS_CANCELLED), JOBS: (Job.COMPLETED, Job.CANCELLED),
        COMPLAINTS: (Complaint.RESOLVED,), TICKETS: (Ticket.CLOSED,)}[kind]


def _conditions(kind, user, role):
    return {REQUESTS: lambda: _open_work(user, role), JOBS: lambda: _open_job(user, role),
            INVOICES: lambda: _OPEN_INVOICE}.get(kind, list)()


def blocker(kind, record, user, role):
    """Why this person cannot archive the record yet, or ''."""
    this = finished(kind, user, role).filter(pk=record.pk)
    if not this.exists():
        return 'it is not finished'
    return next((why for why, condition in _conditions(kind, user, role) if this.filter(condition).exists()), '')


# ------------------------------------------------------------------ by hand
def archive(kind, record, user):
    """The Archive button: only for this person's own portal. A record with something open is refused."""
    role = get_role(user)
    with transaction.atomic():
        # Writing first makes a complaint or refund recorded at the same moment wait for this check
        mine = entries(user, role, kind).filter(object_id=record.pk)
        values = {'archived_at': timezone.now(), 'automatic': False}
        if not mine.filter(archived_at__isnull=True).update(**values) and not mine.exists():
            ArchiveEntry.objects.create(user=None if role == 'admin' else user, kind=kind, object_id=record.pk, **values)
        why = blocker(kind, record, user, role)
        if why:
            raise ValidationError(f'{reference(record)} cannot be archived yet: {why}.')


def holder(kind, record, user, role):
    """What has to be unarchived to get the record back: (kind, pk) of the record, or of its request when the
    record went to the archive with it."""
    request_id = getattr(record, REQUEST_FIELD[kind]) if kind in REQUEST_FIELD else None
    if request_id and entries(user, role, REQUESTS).filter(object_id=request_id, archived_at__isnull=False).exists():
        return REQUESTS, request_id
    return kind, record.pk


def unarchive(kind, record, user):
    """The Unarchive button: back in this person's own lists. The automatic archive then leaves it alone.
    Returns the (kind, pk) that came back: a record that was archived with its request brings the whole request back.

    With a request come the records that went with it, the ones the automatic archive took earlier, and the one that
    was clicked. A record that the person archived alone, with the button, stays archived: that was a separate choice."""
    role = get_role(user)
    target, pk = holder(kind, record, user, role)
    with transaction.atomic():
        if not entries(user, role, target).filter(object_id=pk).update(archived_at=None, automatic=False):
            ArchiveEntry.objects.create(user=None if role == 'admin' else user, kind=target, object_id=pk)
        if target == REQUESTS:
            for related, field in REQUEST_FIELD.items():
                entries(user, role, related).filter(
                    automatic=True, object_id__in=own(related, user, role).filter(**{field: pk}).values('pk')).delete()
            if target != kind:
                entries(user, role, kind).filter(object_id=record.pk).delete()
    return target, pk


def reference(record):
    if isinstance(record, Appointment):
        return f'The appointment of {record.service_request.reference}'
    return getattr(record, 'reference', None) or record.number


# ------------------------------------------------------------------ something new happened: back to the lists
def recheck(kind, object_id):
    """Take the record out of every archive where something is open for that person again. The others keep it."""
    back = 0
    for entry in ArchiveEntry.objects.filter(kind=kind, object_id=object_id, archived_at__isnull=False).select_related('user'):
        role = get_role(entry.user) if entry.user else 'admin'
        record = own(kind, entry.user, role).filter(pk=object_id).first()
        if record is None or blocker(kind, record, entry.user, role):
            entry.delete()
            back += 1
    return back


def restore_reopened():
    """The same check for the whole archive at once. archive/signals.py does it at the moment of a change; this finds
    the changes that send no signal (a queryset update, the database itself). The website runs it every hour."""
    back = 0
    for role, kind, user, owner in _groups():
        reopened = ~_finished(kind)
        for _, condition in _conditions(kind, _owner(user, owner), role):
            reopened |= Q(condition)
        mine = ArchiveEntry.objects.filter(kind=kind, object_id=OuterRef('pk'), archived_at__isnull=False)
        mine = mine.filter(user=_owner(user, owner)) if user or owner else mine.filter(user__isnull=True)
        found = _owned(kind, role, user, owner).filter(Exists(mine)).filter(reopened)
        if owner:
            found = found.values_list('pk', owner)
        else:
            found = [(pk, user.pk if user else None) for pk in found.values_list('pk', flat=True)]
        for pk, person in found:
            back += ArchiveEntry.objects.filter(kind=kind, object_id=pk, user=person, archived_at__isnull=False).delete()[0]
    return back


# ------------------------------------------------------------------ all the people of a portal at once
def _groups(finished_only=False):
    """(role, kind, user, owner) for every query of a run. The administrators and the customers need one query for each
    kind, however many customers there are. Only the requests of the handymen are checked one handyman at a time."""
    for role in ('admin', 'customer', 'handyman'):
        for kind in KINDS:
            if role == 'admin':
                yield role, kind, None, None
            elif role == 'handyman' and kind == REQUESTS:
                for handyman in _handymen(finished_only):
                    yield role, kind, handyman, None
            else:
                for owner in OWNERS[role][kind]:
                    yield role, kind, None, owner


def _handymen(finished_only):
    """The handymen with a finished request that is not in their archive, or with any request in it."""
    from django.contrib.auth import get_user_model
    people = get_user_model().objects.filter(role='handyman', is_staff=False)
    if not finished_only:
        return people.filter(Exists(ArchiveEntry.objects.filter(user=OuterRef('pk'), kind=REQUESTS, archived_at__isnull=False)))
    entry = ArchiveEntry.objects.filter(user=OuterRef('handyman'), kind=REQUESTS, object_id=OuterRef('service_request'))
    accepted = ServiceRequestAssignment.objects.filter(
        status=ServiceRequestAssignment.STATUS_ACCEPTED, service_request__status__in=FINISHED).filter(~Exists(entry))
    worked = Job.objects.filter(service_request__status__in=FINISHED).filter(~Exists(entry))
    return people.filter(Q(pk__in=accepted.values('handyman')) | Q(pk__in=worked.values('handyman'))).order_by('pk')


def _owned(kind, role, user, owner):
    """The records of one group of _groups()."""
    if user:
        return own(kind, user, role)
    rows = _all(kind, role)
    return rows.filter(**{f'{owner}__role': role, f'{owner}__is_staff': False}) if owner else rows


def _owner(user, owner):
    return user or (OuterRef(owner) if owner else None)


# ------------------------------------------------------------------ automatic, every 30 days
OLD = datetime(1970, 1, 1, tzinfo=tz.utc)


def _last(model, field, **link):
    """The latest `field` of the records linked to the row, or a very old date."""
    group = next(iter(link))
    rows = model.objects.filter(**link).order_by().values(group).annotate(last=Max(field)).values('last')[:1]
    return Coalesce(Subquery(rows), Value(OLD))


def _with_finished_on(kind, rows, role):
    """Add `finished_on`: when the last thing happened on each record."""
    if kind == COMPLAINTS:
        return rows.annotate(finished_on=Coalesce('resolved_at', 'updated_at'))
    if kind == TICKETS:
        return rows.annotate(finished_on=Coalesce('closed_at', 'updated_at'))
    if kind == INVOICES:
        paid = _last(InvoicePayment, 'cleared_at', invoice=OuterRef('pk'))
        refunded = _last(Refund, 'completed_at', invoice=OuterRef('pk'))      # a refund-closed one ends with its refund
        return rows.annotate(last_paid=Greatest(paid, refunded)).annotate(
            finished_on=Case(When(last_paid=OLD, then=F('issued_at')), default=F('last_paid')))
    if kind == JOBS:        # a cancelled job has no date of its own: updated_at is set when it is cancelled
        return rows.annotate(finished_on=Case(
            When(status=Job.COMPLETED, completed_at__isnull=False, then=F('completed_at')), default=F('updated_at')))
    if kind == QUOTATIONS:          # only an answer has a date of its own, so the others also wait for the request
        return rows.annotate(finished_on=Case(
            When(status=Quotation.DECLINED, responded_at__isnull=False, then=F('responded_at')),
            default=Greatest('created_at', 'request__updated_at')))
    if kind == APPOINTMENTS:
        return rows.annotate(finished_on=F('updated_at'))
    this = OuterRef('pk')           # a request has no finish date of its own
    dates = [_last(Job, 'completed_at', service_request=this), _last(Complaint, 'resolved_at', job__service_request=this),
             _last(JobCompletion, 'responded_at', job__service_request=this)]
    if role != 'customer':
        dates.append(_last(HandymanPayout, 'confirmed_at', job__service_request=this))
    if role != 'handyman':
        dates += [_last(InvoicePayment, 'cleared_at', invoice__request=this), _last(Refund, 'completed_at', invoice__request=this)]
    return rows.annotate(last=Greatest(*dates)).annotate(finished_on=Case(
        When(Q(status=ServiceRequest.STATUS_CANCELLED) | Q(last=OLD), then=Greatest('last', 'updated_at')), default=F('last')))


def _archive_group(role, kind, user, owner, now, cutoff, limit=None, explain=False):
    """Archive everything old and finished of one group. Returns (how many, [(reference, why it stays)])."""
    def entry(entry_kind, field):
        rows = ArchiveEntry.objects.filter(kind=entry_kind, object_id=OuterRef(field))
        return Exists(rows.filter(user=_owner(user, owner)) if user or owner else rows.filter(user__isnull=True))

    waiting = _owned(kind, role, user, owner).filter(_finished(kind)).exclude(entry(kind, 'pk'))
    if kind == TICKETS:
        waiting = waiting.filter(archived_at__isnull=True)
    if kind in REQUEST_FIELD:       # gone with the request, or unarchived with it
        waiting = waiting.exclude(entry(REQUESTS, REQUEST_FIELD[kind]))
    if kind == JOBS:                # like its button: once the request is finished too, they go together
        waiting = waiting.exclude(service_request__isnull=False, service_request__status__in=FINISHED)
    conditions = _conditions(kind, _owner(user, owner), role)
    kept = {}
    if explain:
        for why, condition in conditions:
            for record in waiting.filter(condition):
                kept.setdefault(reference(record), why)
    for _, condition in conditions:
        waiting = waiting.exclude(condition)
    ready = _with_finished_on(kind, waiting, role).filter(finished_on__lt=cutoff).order_by('pk')
    if owner:
        ready = list(ready.values_list('pk', owner)[:limit])
    else:
        ready = [(pk, user.pk if user else None) for pk in ready.values_list('pk', flat=True)[:limit]]
    ArchiveEntry.objects.bulk_create([
        ArchiveEntry(user_id=person, kind=kind, object_id=pk, archived_at=now, automatic=True) for pk, person in ready], batch_size=500)
    return len(ready), list(kept.items())


def run_archive(*, days=None, dry_run=False, limit=None):
    """Archive every finished record older than `days`, in the three portals. Safe to run again: it changes nothing.

    Returns {'admin', 'customer', 'handyman': {kind: count}, 'kept': [(reference, why)], 'back': n, 'failed': n, 'more': bool}.
    `limit` is the most records to archive in this run; 'more' then says that there may be others.
    A dry run does the same work and then undoes it, so its numbers are exact."""
    days = archive_after_days() if days is None else days
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        raise ValidationError('The archive age must be a whole number of days, 1 or more.')
    result = {role: dict.fromkeys(KINDS, 0) for role in ('admin', 'customer', 'handyman')}
    result.update(kept=[], back=0, failed=0, more=False)
    with transaction.atomic():
        now = timezone.now()
        ArchiveSchedule.load()
        ArchiveSchedule.objects.filter(pk=1).update(last_run_at=now, next_run_at=now + timedelta(days=archive_every_days()))
        result['back'] = restore_reopened()
        left = limit
        for role, kind, user, owner in _groups(finished_only=True):
            if left is not None and left <= 0:
                result['more'] = True
                break
            try:
                with transaction.atomic():
                    count, kept = _archive_group(role, kind, user, owner, now, now - timedelta(days=days), left,
                                                 explain=limit is None and role == 'admin' and kind == REQUESTS)
            except Exception:
                logger.exception('The archive failed for the %s of the %s portal', kind, role)
                result['failed'] += 1
                continue
            result[role][kind] += count
            result['kept'] += kept
            left = None if left is None else left - count
        result['more'] = result['more'] or left is not None and left <= 0
        if dry_run:
            transaction.set_rollback(True)
    return result


def run_if_due():
    """Run the archive when 30 days have passed. Called by the website itself (archive/middleware.py).
    Returns when it is due next. Only one visitor starts it, and a failed run is tried again the next day.
    A visit archives at most ARCHIVE_BATCH records, so the page never waits long; the next visits do the rest."""
    schedule = ArchiveSchedule.load()
    now = timezone.now()
    if schedule.next_run_at > now:
        restore_reopened()
        return schedule.next_run_at
    tomorrow = now + timedelta(days=1)
    if not ArchiveSchedule.objects.filter(pk=1, next_run_at__lte=now).update(next_run_at=tomorrow):
        return tomorrow                 # somebody else's visit has just started it
    result = run_archive(limit=getattr(settings, 'ARCHIVE_BATCH', 500))
    if result['failed']:
        ArchiveSchedule.objects.filter(pk=1).update(next_run_at=tomorrow)
    elif result['more']:
        ArchiveSchedule.objects.filter(pk=1).update(next_run_at=now)
    return ArchiveSchedule.objects.get(pk=1).next_run_at
