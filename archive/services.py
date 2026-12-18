"""The archive (spec 6.9): finished records leave the normal lists and move to the Archive page.

Nothing is deleted or changed, and Reports still count everything. Each portal has its own archive (ArchiveEntry), so
archiving or unarchiving in one portal never changes the other two. The administrators share one.

What can be archived:
    request         completed or cancelled. Its jobs, appointments, quotations and paid invoices go with it
    appointment     completed or cancelled
    quotation       declined or cancelled, or its request is finished. Replaced versions are never in the lists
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
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, Exists, F, Max, OuterRef, Q, Subquery, When
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment
from complaints.models import Complaint
from helpdesk.models import Ticket
from jobs.models import Job
from jobs.permissions import get_role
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


def archive_after_days():
    return getattr(settings, 'ARCHIVE_AFTER_DAYS', 30)


def archive_every_days():
    return getattr(settings, 'ARCHIVE_EVERY_DAYS', 30)


def entries(user, role, kind=None):
    """This person's own archive. All the administrators share one."""
    rows = ArchiveEntry.objects.filter(user=None if role == 'admin' else user)
    return rows.filter(kind=kind) if kind else rows


# ------------------------------------------------------------------ whose records
def own(kind, user, role):
    """Every record of one kind that belongs to this person, archived or not."""
    if kind == REQUESTS:
        rows = ServiceRequest.objects.select_related('customer')
        if role == 'customer':
            rows = rows.filter(customer=user)
        elif role == 'handyman':        # the requests he accepted or worked on, not the ones he declined
            rows = rows.filter(
                Q(pk__in=ServiceRequestAssignment.objects.filter(
                    handyman=user, status=ServiceRequestAssignment.STATUS_ACCEPTED).values('service_request'))
                | Q(pk__in=Job.objects.filter(handyman=user, service_request__isnull=False).values('service_request')))
    elif kind == APPOINTMENTS:
        rows = Appointment.objects.select_related('service_request', 'service_request__customer', 'handyman')
        if role == 'customer':
            rows = rows.filter(service_request__customer=user)
        elif role == 'handyman':
            rows = rows.filter(handyman=user)
    elif kind == JOBS:
        rows = Job.objects.select_related('service_request', 'customer', 'handyman')
        if role != 'admin':
            rows = rows.filter(**{role: user})
    elif kind == QUOTATIONS:        # the same ones as in this person's quotation lists
        rows = (Quotation.objects.exclude(status=Quotation.REPLACED)
                .select_related('request', 'request__customer', 'labour_estimate__handyman'))
        if role == 'admin':
            rows = rows.filter(quotation_type__in=[Quotation.SERVICE, Quotation.LABOUR, Quotation.MATERIAL])
        elif role == 'customer':    # not the ones that were never sent to him
            rows = rows.filter(request__customer=user).exclude(
                status__in=[Quotation.DRAFT, Quotation.HELD, Quotation.RETURNED])
        else:
            rows = rows.filter(quotation_type=Quotation.SERVICE, labour_estimate__handyman=user)
    elif kind == COMPLAINTS:
        rows = Complaint.objects.select_related('submitted_by', 'against', 'job')
        if role != 'admin':
            rows = rows.filter(Q(submitted_by=user) | Q(against=user))
    elif kind == TICKETS:
        rows = Ticket.objects.select_related('opened_by', 'job')
        if role != 'admin':
            rows = rows.filter(opened_by=user)
    else:
        rows = Invoice.objects.select_related('request', 'request__customer', 'subscription', 'subscription__handyman')
        if role == 'customer':
            rows = rows.filter(request__customer=user)
        elif role == 'handyman':        # only his own subscription invoices, never the customer's
            rows = rows.filter(subscription__handyman=user)
    return rows


# ------------------------------------------------------------------ in the lists, or on the Archive page
def with_filed_at(rows, kind, user, role):
    """Add `filed_at`: when this person's archive got the record, or empty when it is in the normal lists."""
    def moment(entry_kind, field):
        return Subquery(entries(user, role, entry_kind).filter(object_id=OuterRef(field)).values('archived_at')[:1])

    if kind in REQUEST_FIELD:       # archived with its request, or on its own
        filed_at = Coalesce(moment(REQUESTS, REQUEST_FIELD[kind]), moment(kind, 'pk'))
        if kind == INVOICES:        # an invoice that is not paid never leaves the lists
            filed_at = Case(When(status=Invoice.PAID, then=filed_at))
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
def _open_work(user, role):
    """[(why, condition on ServiceRequest)]: each one means something is still open for this person.
    A customer is never told about the payout, and a handyman never about the customer's payments."""
    this = OuterRef('pk')
    mine = {'handyman': user} if role == 'handyman' else {}
    involved = Q() if role == 'admin' else Q(submitted_by=user) | Q(against=user)
    opened = {} if role == 'admin' else {'opened_by': user}
    rows = [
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
        ).exclude(pk__in=Refund.objects.exclude(status=Refund.CANCELLED).values('invoice'))
        rows += [
            ('an invoice is not paid', Exists(Invoice.objects.filter(request=this, status=Invoice.ISSUED))),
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
            request=OuterRef('service_request'), status=Invoice.ISSUED))))
    return rows


_OPEN_INVOICE = [
    ('a payment is waiting to be checked', Exists(InvoicePayment.objects.filter(
        invoice=OuterRef('pk'), status=InvoicePayment.PENDING))),
    ('a refund or credit is being processed', Exists(Refund.objects.filter(invoice=OuterRef('pk'), status=Refund.PENDING))),
    ('it was paid and then cancelled, and no refund or credit has been decided',
     Q(request__status=ServiceRequest.STATUS_CANCELLED, invoice_type__in=[Invoice.JOB, Invoice.ADDITIONAL])
     & ~Exists(Refund.objects.filter(invoice=OuterRef('pk')).exclude(status=Refund.CANCELLED))),
]


def finished(kind, user, role):
    """The person's records of one kind that are finished: the ones with an Archive button."""
    rows = own(kind, user, role)
    if kind == REQUESTS:
        return rows.filter(status__in=FINISHED)
    if kind == COMPLAINTS:
        return rows.filter(status=Complaint.RESOLVED)
    if kind == TICKETS:
        return rows.filter(status=Ticket.CLOSED)
    if kind == APPOINTMENTS:
        return rows.filter(status__in=[Appointment.STATUS_COMPLETED, Appointment.STATUS_CANCELLED])
    if kind == QUOTATIONS:          # an accepted one is needed until the work is over
        return rows.filter(Q(status__in=[Quotation.DECLINED, Quotation.CANCELLED]) | Q(request__status__in=FINISHED))
    if kind == JOBS:
        return rows.filter(status__in=[Job.COMPLETED, Job.CANCELLED])
    return rows.filter(status=Invoice.PAID)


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
    """The Unarchive button: back in this person's own lists. The automatic archive then leaves it alone."""
    role = get_role(user)
    with transaction.atomic():
        if not entries(user, role, kind).filter(object_id=record.pk).update(archived_at=None, automatic=False):
            ArchiveEntry.objects.create(user=None if role == 'admin' else user, kind=kind, object_id=record.pk)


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


# ------------------------------------------------------------------ automatic, every 30 days
def _last_change(kind, rows, user, role):
    """The rows with `finished_on`: the last thing that happened on each one. A request has no finish date of its own."""
    if kind == COMPLAINTS:
        return rows.annotate(finished_on=Coalesce('resolved_at', 'updated_at'))
    if kind == TICKETS:
        return rows.annotate(finished_on=Coalesce('closed_at', 'updated_at'))
    if kind == INVOICES:
        return rows.annotate(finished_on=Coalesce(Max('payments__cleared_at'), 'issued_at'))
    if kind == JOBS:
        return rows.annotate(finished_on=Coalesce('completed_at', 'created_at'))
    if kind == QUOTATIONS:          # only an answer has a date of its own, so the others also wait for the request
        return rows.annotate(finished_on=Case(
            When(status=Quotation.DECLINED, responded_at__isnull=False, then=F('responded_at')),
            default=Greatest('created_at', 'request__updated_at')))
    return rows.annotate(finished_on=F('updated_at'))       # appointments


def _request_finished_on(sr, role):
    dates = [sr.jobs.aggregate(d=Max('completed_at'))['d'], sr.jobs.aggregate(d=Max('complaints__resolved_at'))['d']]
    if role != 'customer':
        dates.append(sr.jobs.aggregate(d=Max('payout__confirmed_at'))['d'])
    if role != 'handyman':
        dates += [sr.invoices.aggregate(d=Max('payments__cleared_at'))['d'],
                  sr.invoices.aggregate(d=Max('refunds__completed_at'))['d']]
    if sr.status == ServiceRequest.STATUS_CANCELLED or not any(dates):
        dates.append(sr.updated_at)
    return max(d for d in dates if d)


def _archive_for(user, role, now, cutoff):
    """Archive everything old and finished for one person (or the administrators).
    Returns ({kind: count}, [(reference, why it stays)])."""
    counts, kept = {}, []
    for kind in KINDS:
        waiting = finished(kind, user, role).exclude(pk__in=entries(user, role, kind).values('object_id'))
        if kind == TICKETS:
            waiting = waiting.filter(archived_at__isnull=True)
        if kind in (APPOINTMENTS, QUOTATIONS, INVOICES):        # gone with the request, or unarchived with it
            waiting = waiting.exclude(**{f'{REQUEST_FIELD[kind]}__in': entries(user, role, REQUESTS).values('object_id')})
        if kind == JOBS:                            # the others go with their request
            waiting = waiting.filter(service_request__isnull=True)
        if kind == REQUESTS and role == 'admin':
            for why, condition in _conditions(kind, user, role):
                kept += [(sr.reference, why) for sr in waiting.filter(condition) if sr.reference not in dict(kept)]
        for _, condition in _conditions(kind, user, role):
            waiting = waiting.exclude(condition)
        if kind == REQUESTS:
            ready = [sr.pk for sr in waiting if _request_finished_on(sr, role) < cutoff]
        else:
            ready = list(_last_change(kind, waiting, user, role).filter(finished_on__lt=cutoff).values_list('pk', flat=True))
        ArchiveEntry.objects.bulk_create([
            ArchiveEntry(user=user, kind=kind, object_id=pk, archived_at=now, automatic=True) for pk in ready])
        counts[kind] = len(ready)
    return counts, kept


def _people():
    """The customers and handymen who have something finished."""
    from django.contrib.auth import get_user_model
    done = ServiceRequest.objects.filter(status__in=FINISHED)
    resolved = Complaint.objects.filter(status=Complaint.RESOLVED)
    visits = Appointment.objects.filter(status__in=[Appointment.STATUS_COMPLETED, Appointment.STATUS_CANCELLED])
    jobs = Job.objects.filter(service_request__isnull=True, status__in=[Job.COMPLETED, Job.CANCELLED])
    quotations = Quotation.objects.filter(Q(status__in=[Quotation.DECLINED, Quotation.CANCELLED]) | Q(request__status__in=FINISHED))
    return get_user_model().objects.filter(
        Q(pk__in=done.values('customer'))
        | Q(pk__in=Job.objects.filter(service_request__in=done).values('handyman'))
        | Q(pk__in=ServiceRequestAssignment.objects.filter(
            service_request__in=done, status=ServiceRequestAssignment.STATUS_ACCEPTED).values('handyman'))
        | Q(pk__in=resolved.values('submitted_by')) | Q(pk__in=resolved.values('against'))
        | Q(pk__in=Ticket.objects.filter(status=Ticket.CLOSED).values('opened_by'))
        | Q(pk__in=Invoice.objects.filter(status=Invoice.PAID, subscription__isnull=False).values('subscription__handyman'))
        | Q(pk__in=Invoice.objects.filter(status=Invoice.PAID, request__isnull=False).values('request__customer'))
        | Q(pk__in=visits.values('service_request__customer')) | Q(pk__in=visits.values('handyman'))
        | Q(pk__in=quotations.values('request__customer')) | Q(pk__in=quotations.values('labour_estimate__handyman'))
        | Q(pk__in=jobs.values('customer')) | Q(pk__in=jobs.values('handyman'))
    ).order_by('pk')


def run_archive(*, days=None, dry_run=False):
    """Archive every finished record older than `days`, in the three portals. Safe to run again: it changes nothing.

    Returns {'admin', 'customer', 'handyman': {kind: count}, 'kept': [(reference, why)], 'back': n, 'failed': n}.
    A dry run does the same work and then undoes it, so its numbers are exact."""
    days = archive_after_days() if days is None else days
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        raise ValidationError('The archive age must be a whole number of days, 1 or more.')
    result = {role: dict.fromkeys(KINDS, 0) for role in ('admin', 'customer', 'handyman')}
    result.update(kept=[], back=0, failed=0)
    with transaction.atomic():
        now = timezone.now()
        ArchiveSchedule.load()
        ArchiveSchedule.objects.filter(pk=1).update(last_run_at=now, next_run_at=now + timedelta(days=archive_every_days()))
        # Normally archive/signals.py does this at once. Here it also covers changes that send no signal.
        for kind, pk in set(ArchiveEntry.objects.filter(archived_at__isnull=False).values_list('kind', 'object_id')):
            result['back'] += recheck(kind, pk)
        for user in [None, *_people()]:
            role = get_role(user) if user else 'admin'
            if role not in result or (user and role == 'admin'):
                continue
            try:
                with transaction.atomic():
                    counts, kept = _archive_for(user, role, now, now - timedelta(days=days))
            except Exception:
                logger.exception('The archive failed for %s', user or 'the administrators')
                result['failed'] += 1
                continue
            for kind, count in counts.items():
                result[role][kind] += count
            result['kept'] += kept
        if dry_run:
            transaction.set_rollback(True)
    return result


def run_if_due():
    """Run the archive when 30 days have passed. Called by the website itself (archive/middleware.py).
    Returns when it is due next. Only one visitor starts it, and a failed run is tried again the next day."""
    schedule = ArchiveSchedule.load()
    now = timezone.now()
    if schedule.next_run_at > now:
        return schedule.next_run_at
    tomorrow = now + timedelta(days=1)
    if not ArchiveSchedule.objects.filter(pk=1, next_run_at__lte=now).update(next_run_at=tomorrow):
        return tomorrow                 # somebody else's visit has just started it
    if run_archive()['failed']:
        ArchiveSchedule.objects.filter(pk=1).update(next_run_at=tomorrow)
    return ArchiveSchedule.objects.get(pk=1).next_run_at
