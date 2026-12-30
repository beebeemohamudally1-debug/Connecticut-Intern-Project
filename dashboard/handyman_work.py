"""Real data for the handyman dashboard pages (Dashboard, Job Requests, Assigned Jobs, Job In Progress,
Job Completion). Read-only: every action on those pages posts to the existing endpoints in the bookings,
jobs and payments apps, so the business rules stay in one place.

One `Work` is one service request this handyman accepted, with everything the pages show about it:
the job (once booked), the quotation (or the earlier labour estimate), the materials (who provides them, purchase requests, the
customer's approval and the receipts) and the next step.
"""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from bookings.inspections import HandymanInspection
from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment
from jobs.directions import directions_url
from jobs.models import Job
from payments import quotations as service_quotes
from payments.models import LabourEstimate, MaterialPurchaseRequest, Quotation
from bookings.stages import stage_of

# Request stage tone -> .pill class (handyman_theme.css)
_PILL = {'ok': 'completed', 'bad': 'rejected', 'wait': 'pending', 'info': 'in_progress'}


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
        elif q.status == Quotation.HELD:
            self.label, self.tone = 'Quotation being checked by the admin', 'pending'
        elif q.status == Quotation.RETURNED:
            self.label, self.tone = 'Quotation returned: edit and resend', 'revision_requested'
        elif q.status == Quotation.ACCEPTED and self.bought:
            self.label, self.tone = 'Bought: receipts sent to the admin', 'approved'
        elif q.status == Quotation.ACCEPTED and self.wait_reason:
            self.label, self.tone = 'Approved: do not buy yet', 'pending'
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
    def bought(self):
        """Check whether a higher cost or on-site additional
        material quotation can be submitted."""
        q = self.quotation
        return bool(q is not None and q.is_service and q.status == Quotation.ACCEPTED
                    and (self.receipts or self.obj.receipts_done_at or getattr(q, 'final_material', None) is not None))

    @property
    def can_send_higher_cost(self):
        """Same rule as My Materials: only before buying anything, and only when none is already waiting or approved."""
        q = self.quotation
        return bool(q is not None and q.is_service and not service_quotes.higher_cost_issue(self.obj.handyman, self.obj))

    @property
    def wait_reason(self):
        """Why an approved Service Quotation's materials cannot be bought yet (payment or higher cost), or ''."""
        q = self.quotation
        if q is None or not q.is_service or q.status != Quotation.ACCEPTED:
            return ''
        if self.bought:
            return ''               # already bought
        return self.obj.upload_issue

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
        return (
            self.obj.estimated_cost > 0
            and self.can_upload_receipt
            and not self.receipts
        )

    @property
    def spent(self):
        return sum((r.amount_spent for r in self.receipts if r.status != 'rejected'), 0)


# ----------------------------------------------------------------------- work
class Work:
    """A request the handyman accepted, plus its job, estimate and materials."""

    def __init__(self, assignment, job, estimates, purchases, labour_quotations, appointments,
                 service_quotations=()):
        self.assignment = assignment
        # A job an administrator created directly may have no accepted assignment, or no request at all
        self.sr = assignment.service_request if assignment else (job.service_request if job else None)
        self.job = job
        self.estimate = estimates[0] if estimates else None
        self.purchases = [Purchase(p) for p in purchases]
        self.labour_quotation = labour_quotations[0] if labour_quotations else None
        self.appointment = appointments[0] if appointments else None
        self.service_quotation = service_quotations[0] if service_quotations else None
        # Requests started the earlier way (estimate reviewed by the admin) finish that way (quotations.can_quote)
        self.uses_old_estimate = self.service_quotation is None and bool(estimates or labour_quotations)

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
        if self.quotes_materials:
            return ('List the materials you will buy on your quotation. Buy nothing until the customer has approved it and '
                    'the payment is confirmed. If they will cost more than quoted, send a higher cost before buying.')
        if self.provider == ServiceRequest.MATERIALS_CUSTOMER:
            return ('Check the customer\'s materials on site. If they are wrong or not enough, take photos, add them to your '
                    'daily report and send a material request. Buy nothing until the customer approves the cost.')
        return ('Send a material request with what you will buy and its cost. Buy only after the customer approves it, '
                'then upload each receipt.')

    @property
    def materials_step(self):
        """How far the materials are: 1 request or quotation sent, 3 approved and paid so the handyman can buy
        (this also marks step 2, "Customer approves and pays"), 4 receipts in. While any payment or answer is still
        due, including for extra materials, it stays at 1."""
        if self.on_hold and self.job.waiting_on != 'material_confirmation':
            return 1                    # Site Duty: additional materials not answered, not paid or not decided yet
        step = 1
        for p in self.purchases:
            if p.receipts or p.bought:
                return 4
            if p.can_upload_receipt:
                step = 3
        return step

    @property
    def materials_waiting(self):
        """Materials that still block buying: requests not yet approved."""
        return [p for p in self.purchases if p.tone in ('pending', 'revision_requested')]

    @property
    def receipts_missing(self):
        return [p for p in self.purchases if p.needs_receipt]

    @property
    def quotes_materials(self):
        """True when materials belong on the Service Quotation, so no separate material request is wanted."""
        if not self.can_use_payments or self.uses_old_estimate:
            return False
        q = self.service_quotation
        if q is None and self.job:
            return False            # booked without a quotation: materials still go by request
        if q is None or q.status in (Quotation.DECLINED, Quotation.CANCELLED):
            return self.provider != ServiceRequest.MATERIALS_CUSTOMER
        return q.materials_amount > 0
    
    @property
    def on_hold(self):
        return bool(
            self.job and self.job.status == Job.ON_HOLD
        )

    @property
    def hold_reason(self):
        return self.job.hold_reason if self.on_hold else ''

    @property
    def hold_waiting_label(self):
        if not self.on_hold:
            return ''

        return {
            'quotation_review': 'Waiting for administrator review',
            'quotation_correction': 'Quotation needs correction',
            'customer_decision': 'Waiting for customer decision',
            'additional_payment': 'Waiting for payment confirmation',
            'material_confirmation': 'Waiting for material confirmation',
            'admin_decision': 'Waiting for administrator decision',
        }.get(self.job.waiting_on, 'Waiting for resolution')

    @property
    def can_request_on_site_materials(self):
        q = self.service_quotation

        return bool(
            self.job
            and self.job.status == Job.IN_PROGRESS
            and q is not None
            and q.status == Quotation.ACCEPTED
            and getattr(q, 'final_material', None) is None
            and (
                not self.purchases
                or any(
                    p.can_send_higher_cost
                    for p in self.purchases
                )
            )
        )

    @property
    def can_declare_no_materials_purchased(self):
        return bool(
            self.job
            and self.job.status == Job.IN_PROGRESS
            and self.receipts_missing
            and not any(p.receipts for p in self.purchases)
        )
    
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
    def directions_url(self):
        return directions_url(self.address)

    @property
    def can_use_payments(self):
        """Estimates and material requests need a request this handyman accepted (payments._handyman_has_accepted)."""
        return self.assignment is not None

    @property
    def can_withdraw(self):
        """Same rule as bookings.cancellation.withdraw_issue: until the first clock-in."""
        return (self.assignment is not None and self.sr.status not in ('cancelled', 'completed')
                and (self.job is None or self.job.status == Job.ASSIGNED))

    @property
    def material_url(self):
        return reverse('payments:material_request_submit', args=[self.sr.pk]) if self.can_use_payments else ''

    # ---- where it stands, for the Assigned Jobs list
    @property
    def stage(self):
        """(label, pill class): the request stage (bookings/stages.py), the same one the admin and customer see.
        A job without a service request keeps the step below."""
        if self.sr is None:
            return self.step
        stage = self.request_stage
        return stage.short, _PILL[stage.tone]

    @property
    def request_stage(self):
        if not hasattr(self, '_request_stage'):
            self._request_stage = stage_of(self.sr) if self.sr is not None else None
        return self._request_stage

    @property
    def step_hint(self):
        """The next-step text under the stage, only while the request waits on the handyman."""
        stage = self.request_stage
        if stage is None or 'Handyman' not in stage.waiting_on:
            return ''
        label = self.step[0]
        return '' if label == stage.short else label

    @property
    def step(self):
        """(label, pill class): what this handyman does next, shown under the stage."""
        e, job = self.estimate, self.job
        q = self.labour_quotation if self.uses_old_estimate else self.service_quotation
        if job and job.status == Job.ON_HOLD:
            return 'On hold', 'pending'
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
            if not self.uses_old_estimate and q.is_paid:
                return 'Quotation paid: waiting for booking', 'pending'
            return 'Quotation accepted: waiting for payment and booking', 'pending'
        if q and q.status in (Quotation.SENT, Quotation.REVISED):
            return 'Quotation with the customer', 'pending'
        if not self.uses_old_estimate:
            if q is None:
                return 'Send your quotation', 'scheduled'
            return {
                Quotation.HELD: ('Quotation being checked', 'pending'),
                Quotation.RETURNED: ('Quotation returned: edit and resend', 'revision_requested'),
                Quotation.REVISION_REQUESTED: ('Customer asked for changes', 'revision_requested'),
                Quotation.DECLINED: ('Quotation declined', 'rejected'),
                Quotation.CANCELLED: ('Quotation cancelled', 'rejected'),
            }.get(q.status, (q.get_status_display(), 'pending'))
        if e is None:
            return 'Waiting for the earlier estimate process', 'pending'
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
    def can_create_quotation(self):
        return (self.can_use_payments and not self.job
                and not service_quotes.can_quote(self.assignment.handyman, self.sr))    

    @property
    def inspection_text(self):
        """The Inspection line: the customer's answer, then the visit once it is scheduled. '' = no inspection."""
        visit = (self.sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION, handyman=self.assignment.handyman)
                 .exclude(status=Appointment.STATUS_CANCELLED).order_by('-pk').first())
        if visit:
            when = f'{visit.appointment_date.day} {visit.appointment_date:%b %Y} \u00b7 {visit.get_time_slot_display()}'
            if visit.status == Appointment.STATUS_COMPLETED:
                return f'{when} (done)'
            if visit.status == Appointment.STATUS_CONFIRMED:
                return f'{when} (confirmed)'
            if visit.customer_response == Appointment.CUSTOMER_REJECTED:
                return f'{when} (date declined by customer)'
            return f'{when} (not confirmed yet)'
        ask = self.sr.inspection_requests.filter(handyman=self.assignment.handyman).first()
        if ask is None:
            return ''
        if ask.status == ask.ACCEPTED:
            from payments.inspection_fee import fee_refunded
            return 'Not needed (fee refunded)' if fee_refunded(self.sr) else 'Accepted, waiting for a date'
        return ask.get_status_display()

    @property
    def quote_by(self):
        """The last day for the quotation ('' when it is not his turn): bookings/deadlines.py."""
        from bookings.deadlines import quote_by
        return quote_by(self.sr, self.assignment) if self.assignment else ''

    @property
    def inspection(self):
        """The Inspection box: the visit, the request for one, or the button (bookings/inspections.py)."""
        if not hasattr(self, '_inspection'):
            self._inspection = HandymanInspection(self.sr, self.assignment.handyman)
        return self._inspection

    @property
    def inspection_first(self):
        """An inspection visit is still to be done, so the quotation waits (quotations.can_quote)."""
        return not self.service_quotation and self.sr.appointments.filter(
            appointment_type=Appointment.TYPE_INSPECTION,
            status__in=[Appointment.STATUS_PENDING, Appointment.STATUS_CONFIRMED]).exists()

    @property
    def can_revise_quotation(self):
        q = self.service_quotation
        return q is not None and q.status in (Quotation.REVISION_REQUESTED, Quotation.RETURNED)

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
                       .order_by('-responded_at', '-sent_at', '-pk'))
    ids = [a.service_request_id for a in assignments]
    jobs = _group(Job.objects.filter(handyman=user, service_request_id__in=ids).exclude(status=Job.CANCELLED)
                  .order_by('-created_at'), lambda j: j.service_request_id)
    estimates = _group(LabourEstimate.objects.filter(handyman=user, request_id__in=ids)
                       .exclude(quotations__quotation_type=Quotation.SERVICE).order_by('-created_at'),
                       lambda e: e.request_id)
    purchases = _group(MaterialPurchaseRequest.objects.filter(handyman=user, request_id__in=ids)
                       .select_related('quotation', 'quotation__payment').prefetch_related('receipts')
                       .order_by('created_at', 'pk'), lambda p: p.request_id)
    labour = _group(Quotation.objects.filter(request_id__in=ids, quotation_type=Quotation.LABOUR)
                    .exclude(status=Quotation.CANCELLED).order_by('-created_at'), lambda q: q.request_id)
    service = _group(Quotation.objects.filter(request_id__in=ids, quotation_type=Quotation.SERVICE,
                                              labour_estimate__handyman=user)
                     .exclude(status=Quotation.REPLACED).order_by('-created_at', '-pk'), lambda q: q.request_id)
    appointments = _group(Appointment.objects.filter(handyman=user, service_request_id__in=ids,
                                                     appointment_type=Appointment.TYPE_SERVICE)
                          .exclude(status=Appointment.STATUS_CANCELLED).order_by('-created_at'),
                          lambda a: a.service_request_id)
    out, seen = [], set()
    for a in assignments:
        sr_id = a.service_request_id
        job = (jobs.get(sr_id) or [None])[0]
        w = Work(a, job, estimates.get(sr_id, []), purchases.get(sr_id, []), labour.get(sr_id, []),
                 appointments.get(sr_id, []), service.get(sr_id, []))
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
                .select_related('customer', 'service_request').order_by('-created_at', '-pk')):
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
    from jobs.report_warnings import missing_report_context
    return {
        **missing_report_context(job, job.handyman, logs=logs, reports=reports),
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
