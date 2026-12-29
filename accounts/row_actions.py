"""Row actions on the admin lists (section 6.12, Action buttons): shared helpers.

back()            where a row action returns to: the list it was sent from (?next= or the form's "next"),
                  only when it is an address on this site, else the given page.
open_work(user)   what still depends on a customer or handyman account, so it is not deleted (or suspended
                  without a warning) while work, money or offers are still open.
open_notes(user)  worth knowing before Suspend or Delete, but no reason to refuse it.
invoice_notes()   what cancelling a request or a visit does to its invoices, in the words of the pop-up.
"""
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme


def back(request, fallback, *args):
    target = request.POST.get('next') or request.GET.get('next') or ''
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                                  require_https=request.is_secure()):
        return redirect(target)
    return redirect(fallback, *args)


def _plural(n, one, many=None):
    return f'{n} {one if n == 1 else (many or one + "s")}'


def open_work(user):
    """Sentences, one per kind of open record. Empty: nothing depends on the account any more."""
    from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment
    from complaints.models import Complaint
    from jobs.models import Job
    from payments.completion import JobCompletion
    from payments.models import Invoice, InvoicePayment, Penalty, Refund
    from payments.payouts import HandymanPayout

    finished = (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED)
    found = []
    # The job itself is checked for both sides: it can have no service request, or outlive it
    jobs = Job.objects.filter(Q(handyman=user) | Q(customer=user), status__in=Job.OPEN_STATUSES).count()
    if jobs:
        found.append(_plural(jobs, 'open job') + ' (assigned, in progress or on hold)')
    # a service visit whose job is completed is over, and can no longer be cancelled (bookings cancel_appointment)
    done = Job.objects.filter(service_request=OuterRef('service_request'), status=Job.COMPLETED)
    open_visits = (Appointment.objects
                   .filter(status__in=(Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED))
                   .exclude(Q(appointment_type=Appointment.TYPE_SERVICE) & Exists(done)))
    if user.role == 'handyman':
        offers = (ServiceRequestAssignment.objects.filter(handyman=user, status=ServiceRequestAssignment.STATUS_SENT)
                  .exclude(service_request__status__in=finished).count())
        if offers:
            found.append(_plural(offers, 'request offer') + ' waiting for an answer')
        # chosen by the customer, but the request never reached them: forward or decline it
        answered = ServiceRequestAssignment.objects.filter(service_request=OuterRef('pk')).filter(
            Q(handyman=user) | Q(status=ServiceRequestAssignment.STATUS_ACCEPTED))
        chosen = (ServiceRequest.objects.filter(chosen_handyman=user).exclude(status__in=finished)
                  .exclude(Exists(answered)).count())
        if chosen:
            found.append(_plural(chosen, 'request') + ' for them not sent yet')
        # a request with a job of theirs is already counted by the job; a cancelled job does not count,
        # since its request goes back to scheduling with the same handyman
        live_jobs = Job.objects.filter(handyman=user).exclude(status=Job.CANCELLED)
        accepted = (ServiceRequestAssignment.objects
                    .filter(handyman=user, status=ServiceRequestAssignment.STATUS_ACCEPTED)
                    .exclude(service_request__status__in=finished)
                    .exclude(service_request__in=live_jobs.filter(service_request__isnull=False)
                             .values('service_request')).distinct().count())
        if accepted:
            found.append(_plural(accepted, 'accepted request') + ' not finished yet')
        visits = open_visits.filter(handyman=user).count()
        if visits:
            found.append(_plural(visits, 'appointment') + ' not done or cancelled yet')
        payouts = _jobs_to_pay(user)
        if payouts:
            found.append(_plural(payouts, 'finished job') + ' not paid out yet')
        unconfirmed = HandymanPayout.objects.filter(handyman=user, status=HandymanPayout.PAID).count()
        if unconfirmed:
            found.append(_plural(unconfirmed, 'payout') + ' the handyman has not confirmed yet')
        transfers = InvoicePayment.objects.filter(
            invoice__subscription__handyman=user, invoice__status=Invoice.ISSUED,
            status=InvoicePayment.PENDING).count()
        if transfers:
            found.append(_plural(transfers, 'subscription transfer') + ' to check')
    else:
        requests = ServiceRequest.objects.filter(customer=user).exclude(status__in=finished).count()
        if requests:
            found.append(_plural(requests, 'open service request'))
        # a visit can stay open after its request is declined; an open request already covers its own visits
        visits = open_visits.filter(service_request__customer=user, service_request__status__in=finished).count()
        if visits:
            found.append(_plural(visits, 'appointment') + ' not done or cancelled yet')
        # a refund closes an invoice that was not paid in full: nothing more is due (Invoice.closed_by_refund)
        refunds = Refund.objects.filter(invoice=OuterRef('pk')).exclude(status=Refund.CANCELLED)
        unpaid = (Invoice.objects.filter(request__customer=user, status=Invoice.ISSUED)
                  .exclude(Exists(refunds)).count())
        if unpaid:
            found.append(_plural(unpaid, 'unpaid invoice'))
        pending = Refund.objects.filter(invoice__request__customer=user, status=Refund.PENDING).count()
        if pending:
            found.append(_plural(pending, 'refund') + ' still being processed')
        waiting = JobCompletion.objects.filter(job__customer=user, status=JobCompletion.WAITING).count()
        if waiting:
            found.append(_plural(waiting, 'finished job') + ' the customer has not confirmed yet')
        problems = JobCompletion.objects.filter(job__customer=user, status=JobCompletion.PROBLEM).count()
        if problems:
            found.append(_plural(problems, 'reported problem') + ' not settled yet')
    # through the job as well: "against" can be empty
    complaints = (Complaint.objects.filter(Q(submitted_by=user) | Q(against=user)
                                           | Q(job__customer=user) | Q(job__handyman=user))
                  .exclude(status=Complaint.RESOLVED).count())
    if complaints:
        found.append(_plural(complaints, 'open complaint'))
    penalties = Penalty.objects.filter(user=user, status=Penalty.UNPAID).count()
    if penalties:
        found.append(_plural(penalties, 'unpaid penalty', 'unpaid penalties'))
    return found


def _jobs_to_pay(user):
    """Finished jobs the handyman is still owed money for: no payout recorded, and money behind them. Only the
    invoices, refunds and payouts are read. The job's own payout stage is not trusted: the handyman sets it with a
    button, so "Finished work" is not a payout and "Waiting for payout" can be out of date. A job with nothing left
    to pay (all the money went back to the customer) does not count, or the account could never be deleted."""
    from jobs.models import Job
    from payments.models import Invoice, Refund
    from payments.payouts import payable_limit

    count = 0
    for job in Job.objects.filter(handyman=user, status=Job.COMPLETED, payout__isnull=True):
        invoices = list(Invoice.objects.filter(
            request_id=job.service_request_id, invoice_type__in=(Invoice.JOB, Invoice.ADDITIONAL))
            ) if job.service_request_id else []
        main = [i for i in invoices if i.invoice_type == Invoice.JOB]
        if not main:                             # an old job without a job invoice: only its stage can say
            count += job.payout_stage == Job.PAYOUT_WAITING
            continue
        paid = next((i for i in main if i.status == Invoice.PAID), None)
        if paid:
            left = sum(i.refundable for i in invoices if i.status == Invoice.PAID)
            count += left > 0 and payable_limit(job, paid) > 0
        else:                                    # owed once the customer pays; a refund closes an unpaid invoice
            count += any(i.status == Invoice.ISSUED and not i.refunds.exclude(status=Refund.CANCELLED).exists()
                         for i in main)
    return count


def open_notes(user):
    """Only mentioned, never a reason to refuse: an administrator cannot always clear these, so the account could
    never be deleted. An unpaid subscription invoice is not a debt (the subscription just lapses); a transfer
    already reported on it is in open_work()."""
    from bookings.models import ServiceRequest
    from helpdesk.models import Ticket
    from payments.models import Invoice, InvoicePayment, Refund
    notes = []
    tickets = Ticket.objects.filter(opened_by=user).exclude(status=Ticket.CLOSED).count()
    if tickets:
        notes.append(_plural(tickets, 'Help Centre ticket') + ' not closed yet.')
    if user.role != 'handyman':
        mine = Invoice.objects.filter(request__customer=user)
        refunds = Refund.objects.filter(invoice=OuterRef('pk')).exclude(status=Refund.CANCELLED)
        for number in (mine.filter(Exists(refunds), status=Invoice.ISSUED, payments__status=InvoicePayment.PENDING)
                       .distinct().values_list('number', flat=True)):
            notes.append(f'A transfer was reported on invoice {number}, which already has a refund. '
                         'Check whether that money must go back too.')
        for invoice in mine.filter(status=Invoice.PAID, request__status=ServiceRequest.STATUS_CANCELLED):
            if invoice.refundable > 0:
                notes.append(f'Invoice {invoice.number} is paid but its request was cancelled. '
                             'The money is not refunded automatically.')
        return notes
    invoices = (Invoice.objects.filter(subscription__handyman=user, status=Invoice.ISSUED)
                .exclude(payments__status=InvoicePayment.PENDING).values_list('number', flat=True))
    return notes + [f'Subscription invoice {number} is not paid.' for number in invoices]


def invoice_notes(invoices, *, visit=False):
    """One line per invoice, following payments/cancellation.py and payments/inspection_fee.py: only an invoice
    with no money behind it is cancelled. visit: an inspection visit is cancelled, so its money can also pay
    for a new visit. invoices: any iterable; payments are read through .all()."""
    from payments.models import Invoice, InvoicePayment, Refund
    or_visit = 'schedule a new visit or ' if visit else ''
    notes = []
    for invoice in invoices:
        if invoice.status not in (Invoice.ISSUED, Invoice.PAID):
            continue
        states = {p.status for p in invoice.payments.all()}
        if invoice.status == Invoice.PAID:
            if invoice.refundable > 0:
                notes.append(f'Invoice {invoice.number} is paid. The money is kept and not refunded '
                             f'automatically: {or_visit}record a refund.')
        elif any(r.status != Refund.CANCELLED for r in invoice.refunds.all()):
            notes.append(f'A refund is already recorded on invoice {invoice.number}, so it stays as it is.')
        elif InvoicePayment.PENDING in states:
            notes.append(f'The customer reported a transfer on invoice {invoice.number}, so it stays open: '
                         f'check the transfer, then {or_visit}record a refund.')
        elif InvoicePayment.CLEARED in states:
            notes.append(f'Invoice {invoice.number} is partly paid, so it stays open. The money is not refunded '
                         f'automatically: {or_visit}record a refund.')
        else:
            notes.append(f'Unpaid invoice {invoice.number} is cancelled.')
    return notes
