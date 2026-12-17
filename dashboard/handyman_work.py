"""Real data for the handyman dashboard pages (Dashboard, Job Requests, Assigned Jobs, Job In Progress,
Job Completion). Read-only: every action on those pages posts to the existing endpoints in the bookings,
jobs and payments apps, so the business rules stay in one place.

One `Work` is one service request this handyman accepted, with everything the pages show about it:
the job (once booked), the labour estimate, the materials (who provides them, purchase requests, the
customer's approval and the receipts) and the next step.
"""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment
from jobs.models import Job
from payments.models import LabourEstimate, MaterialPurchaseRequest, Quotation


# ------------------------------------------------------------------ materials
class Purchase:
    """One material purchase request, described for the handyman."""

    def __init__(self, purchase):
        self.obj = purchase
        self.quotation = purchase.quotation
        self.receipts = list(purchase.receipts.all())
        q = self.quotation
        # (label, tone) - tone is a .pill class from handyman_base.css
        if purchase.status == MaterialPurchaseRequest.SUBMITTED:
            self.label, self.tone = 'With the admin to check', 'pending'
        elif purchase.status == MaterialPurchaseRequest.REVISION_REQUESTED:
            self.label, self.tone = 'Admin asked for changes', 'revision_requested'
        elif purchase.status == MaterialPurchaseRequest.REJECTED:
            self.label, self.tone = 'Rejected', 'rejected'
        elif q is None:
            self.label, self.tone = 'Sent', 'pending'
        elif q.status == Quotation.ACCEPTED:
            self.label, self.tone = ('Approved and paid: buy now' if q.is_paid else 'Approved by the customer: buy now'), 'approved'
        elif q.status in (Quotation.SENT, Quotation.REVISED):
            self.label, self.tone = 'Waiting for the customer to approve', 'pending'
        elif q.status == Quotation.REVISION_REQUESTED:
            self.label, self.tone = 'Customer asked for a new price', 'revision_requested'
        elif q.status == Quotation.DECLINED:
            self.label, self.tone = 'Declined by the customer', 'rejected'
        else:
            self.label, self.tone = q.get_status_display(), 'declined'

    @property
    def can_upload_receipt(self):
        """MaterialReceipt.clean() allows receipts only once the customer accepted the material quotation."""
        return (self.quotation is not None and self.quotation.status == Quotation.ACCEPTED
                and not (self.quotation.is_service and self.obj.upload_issue))   # Service Quotation upload rules

    @property
    def can_revise(self):
        return self.obj.status == MaterialPurchaseRequest.REVISION_REQUESTED

    @property
    def needs_receipt(self):
        return self.can_upload_receipt and not self.receipts

    @property
    def spent(self):
        return sum((r.amount_spent for r in self.receipts if r.status != 'rejected'), 0)


# ----------------------------------------------------------------------- work
class Work:
    """A request the handyman accepted, plus its job, estimate and materials."""

    def __init__(self, assignment, job, estimates, purchases, labour_quotations, appointments):
        self.assignment = assignment
        # A job an administrator created directly may have no accepted assignment, or no request at all
        self.sr = assignment.service_request if assignment else (job.service_request if job else None)
        self.job = job
        self.estimate = estimates[0] if estimates else None
        self.purchases = [Purchase(p) for p in purchases]
        self.labour_quotation = labour_quotations[0] if labour_quotations else None
        self.appointment = appointments[0] if appointments else None

    # ---- materials
    @property
    def provider(self):
        return self.sr.materials_provider if self.sr else ''

    @property
    def provider_label(self):
        return {
            ServiceRequest.MATERIALS_CUSTOMER: 'Customer provides the materials',
            ServiceRequest.MATERIALS_HANDYMAN: 'You buy the materials, the customer repays',
        }.get(self.provider, 'Not stated (older request): ask the customer')

    @property
    def materials_hint(self):
        if self.provider == ServiceRequest.MATERIALS_CUSTOMER:
            return ('Check the customer\'s materials on site. If they are wrong or not enough, take photos, add them to your '
                    'daily report and send a material request. Buy nothing until the customer approves the cost.')
        return ('Send a material request with what you will buy and its cost. Buy only after the customer approves it, '
                'then upload each receipt.')

    @property
    def materials_waiting(self):
        """Materials that still block buying: requests not yet approved."""
        return [p for p in self.purchases if p.tone in ('pending', 'revision_requested')]

    @property
    def receipts_missing(self):
        return [p for p in self.purchases if p.needs_receipt]

    # ---- links
    @property
    def key(self):
        """Stable id for ?job= links: j<job id> once booked, else r<request id>."""
        return f'j{self.job.pk}' if self.job else f'r{self.sr.pk}'

    @property
    def ref(self):
        return self.job.reference if self.job else self.sr.reference

    @property
    def title(self):
        return (self.job.service_name if self.job else self.sr.service_category) or 'Service request'

    @property
    def customer_name(self):
        if self.sr is None:
            return self.job.customer.get_full_name() or self.job.customer.get_username()
        return self.sr.contact_name or self.sr.customer.get_full_name() or self.sr.customer.get_username()

    @property
    def address(self):
        return (self.job.address if self.job else '') or (self.sr.service_address if self.sr else '')

    @property
    def can_use_payments(self):
        """Estimates and material requests need a request this handyman accepted (payments._handyman_has_accepted)."""
        return self.assignment is not None

    @property
    def material_url(self):
        return reverse('payments:material_request_submit', args=[self.sr.pk]) if self.can_use_payments else ''

    @property
    def estimate_url(self):
        return reverse('payments:estimate_submit', args=[self.sr.pk]) if self.can_use_payments else ''

    # ---- where it stands, for the Assigned Jobs list
    @property
    def stage(self):
        e, q, job = self.estimate, self.labour_quotation, self.job
        if job and job.status == Job.IN_PROGRESS:
            return 'In progress', 'in_progress'
        if job and job.status == Job.COMPLETED:
            return 'Completed', 'completed'
        if job and job.status == Job.ASSIGNED:
            return 'Booked: ready to start', 'approved'
        if self.date_declined:
            return 'Customer declined the date: propose another', 'rejected'
        if self.appointment and self.appointment.status == Appointment.STATUS_PENDING:
            return 'Date proposed to the customer', 'pending'
        if q and q.status == Quotation.ACCEPTED:
            return 'Quotation accepted: waiting for payment and booking', 'pending'
        if q and q.status in (Quotation.SENT, Quotation.REVISED):
            return 'Quotation with the customer', 'pending'
        if e is None:
            return 'Send your labour estimate', 'scheduled'
        if e.status == LabourEstimate.REVISION_REQUESTED:
            return 'Estimate: changes asked', 'revision_requested'
        if e.status == LabourEstimate.REJECTED:
            return 'Estimate rejected', 'rejected'
        if e.status == LabourEstimate.SUBMITTED:
            return 'Estimate with the admin', 'pending'
        return 'Estimate approved', 'approved'

    @property
    def can_propose_date(self):
        from bookings.services import service_payment_readiness
        if not self.can_use_payments or self.job:
            return False
        if self.appointment and not self.date_declined:
            return False
        return service_payment_readiness(self.sr)['ready']

    @property
    def date_declined(self):
        a = self.appointment
        return bool(a and a.status == Appointment.STATUS_PENDING
                    and a.customer_response == Appointment.CUSTOMER_REJECTED)

    @property
    def propose_url(self):
        return reverse('dashboard:propose_date', args=[self.sr.pk]) if self.can_use_payments else ''

    @property
    def slot_choices(self):
        return ServiceRequest.SLOT_CHOICES

    @property
    def today_iso(self):
        return timezone.localdate().isoformat()

    @property
    def default_date_iso(self):
        from bookings.services import MAX_DAYS_AHEAD
        wanted = self.sr.preferred_date
        today = timezone.localdate()
        if wanted and today <= wanted <= today + timedelta(days=MAX_DAYS_AHEAD):
            return wanted.isoformat()
        return ''

    @property
    def max_iso(self):
        from bookings.services import MAX_DAYS_AHEAD
        return (timezone.localdate() + timedelta(days=MAX_DAYS_AHEAD)).isoformat()
        
    @property
    def can_send_estimate(self):
        return self.can_use_payments and not self.job and (self.estimate is None or self.estimate.status == LabourEstimate.REJECTED)

    @property
    def can_revise_estimate(self):
        return self.estimate is not None and self.estimate.status == LabourEstimate.REVISION_REQUESTED


def _group(rows, key):
    out = {}
    for row in rows:
        out.setdefault(key(row), []).append(row)
    return out


def work_for(user, statuses=None):
    """Every request this handyman accepted (newest first) as Work, optionally only those whose job has one of `statuses`
    ('none' = no job yet)."""
    assignments = list(ServiceRequestAssignment.objects
                       .filter(handyman=user, status=ServiceRequestAssignment.STATUS_ACCEPTED)
                       .select_related('service_request', 'service_request__customer')
                       .prefetch_related('service_request__attachments')
                       .order_by('-responded_at', '-sent_at'))
    ids = [a.service_request_id for a in assignments]
    jobs = _group(Job.objects.filter(handyman=user, service_request_id__in=ids).exclude(status=Job.CANCELLED)
                  .order_by('-created_at'), lambda j: j.service_request_id)
    estimates = _group(LabourEstimate.objects.filter(handyman=user, request_id__in=ids).order_by('-created_at'),
                       lambda e: e.request_id)
    purchases = _group(MaterialPurchaseRequest.objects.filter(handyman=user, request_id__in=ids)
                       .select_related('quotation', 'quotation__payment').prefetch_related('receipts')
                       .order_by('created_at'), lambda p: p.request_id)
    labour = _group(Quotation.objects.filter(request_id__in=ids, quotation_type=Quotation.LABOUR)
                    .exclude(status=Quotation.CANCELLED).order_by('-created_at'), lambda q: q.request_id)
    appointments = _group(Appointment.objects.filter(handyman=user, service_request_id__in=ids,
                                                     appointment_type=Appointment.TYPE_SERVICE)
                          .exclude(status=Appointment.STATUS_CANCELLED).order_by('-created_at'),
                          lambda a: a.service_request_id)
    out, seen = [], set()
    for a in assignments:
        sr_id = a.service_request_id
        job = (jobs.get(sr_id) or [None])[0]
        w = Work(a, job, estimates.get(sr_id, []), purchases.get(sr_id, []), labour.get(sr_id, []),
                 appointments.get(sr_id, []))
        if statuses is not None:
            state = job.status if job else 'none'
            if state not in statuses:
                continue
        if w.sr.status == ServiceRequest.STATUS_CANCELLED and not job:
            continue
        if job:
            seen.add(job.pk)
        out.append(w)
    # Jobs not reached through an accepted request (created directly by an administrator)
    for job in (Job.objects.filter(handyman=user).exclude(status=Job.CANCELLED).exclude(pk__in=seen)
                .select_related('customer', 'service_request')):
        if job.service_request_id in ids:
            continue
        if statuses is not None and job.status not in statuses:
            continue
        out.append(Work(None, job, [], [], [], []))
    return out


def job_extras(job):
    """Time logs, reports and photos of one job, for the Job In Progress and Job Completion pages."""
    logs = list(job.time_logs.all())
    worked = sum((l.duration for l in logs if l.duration), timedelta())
    reports = list(job.reports.prefetch_related('photos'))
    return {
        'logs': logs,
        'open_log': next((l for l in logs if l.clocked_out_at is None), None),
        'hours': round(worked.total_seconds() / 3600, 1),
        'reports': reports,
        'today_report': next((r for r in reports if r.report_date == timezone.localdate()), None),
        'progress': reports[0].percent_complete if reports else 0,
        'photos': list(job.evidence.all()[:12]),
    }


def pick(works, key):
    """The Work with this key (see Work.key), else the first one."""
    for w in works:
        if key and w.key == key:
            return w
    return works[0] if works else None
