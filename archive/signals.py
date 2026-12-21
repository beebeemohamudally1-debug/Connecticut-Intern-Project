"""An archived record is finished. When something is open on it again, it goes back to the normal lists at once, for
the people it concerns, so nobody misses it. A deleted record also leaves the archive."""
from django.db.models.signals import post_delete, post_save

from bookings.models import Appointment, ServiceRequest
from complaints.models import Complaint
from helpdesk.models import Ticket
from jobs.models import Job
from payments.completion import JobCompletion
from payments.models import Invoice, InvoicePayment, Quotation, Refund

from payments.payouts import HandymanPayout

from .models import ArchiveEntry
from .services import APPOINTMENTS, COMPLAINTS, INVOICES, JOBS, QUOTATIONS, REQUESTS, TICKETS, recheck


def _job(job):
    recheck(JOBS, job.pk)
    if job.service_request_id:
        recheck(REQUESTS, job.service_request_id)


def _invoice(invoice):
    recheck(INVOICES, invoice.pk)
    if invoice.request_id:
        recheck(REQUESTS, invoice.request_id)


def saved(sender, instance, raw=False, **kwargs):
    if raw:
        return
    if sender is ServiceRequest:
        recheck(REQUESTS, instance.pk)
    elif sender is Job:
        _job(instance)
    elif sender in (JobCompletion, HandymanPayout):
        _job(instance.job)
    elif sender is Appointment:
        recheck(APPOINTMENTS, instance.pk)
        recheck(REQUESTS, instance.service_request_id)
    elif sender is Quotation:
        recheck(QUOTATIONS, instance.pk)
    elif sender is Complaint:
        recheck(COMPLAINTS, instance.pk)
        _job(instance.job)
    elif sender is Ticket:
        recheck(TICKETS, instance.pk)
        if instance.job_id:
            _job(instance.job)
    elif sender is Invoice:
        _invoice(instance)
    elif sender in (InvoicePayment, Refund):
        _invoice(instance.invoice)


def deleted(sender, instance, **kwargs):
    if sender is HandymanPayout:            # the job has to be paid out again
        job = Job.objects.filter(pk=instance.job_id).first()
        if job:
            _job(job)
        return
    kind = {ServiceRequest: REQUESTS, Appointment: APPOINTMENTS, Job: JOBS, Complaint: COMPLAINTS, Ticket: TICKETS,
            Quotation: QUOTATIONS, Invoice: INVOICES}.get(sender)
    if kind:
        ArchiveEntry.objects.filter(kind=kind, object_id=instance.pk).delete()


for model in (ServiceRequest, Job, Appointment, Quotation, Complaint, Ticket, Invoice, InvoicePayment, Refund,
              JobCompletion, HandymanPayout):
    post_save.connect(saved, sender=model, dispatch_uid='archive_saved')
for model in (ServiceRequest, Appointment, Job, Quotation, Complaint, Ticket, Invoice, HandymanPayout):
    post_delete.connect(deleted, sender=model, dispatch_uid='archive_deleted')
