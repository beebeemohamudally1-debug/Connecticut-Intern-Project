"""Request stages (Feature Specification v4, "Request stages"): where a service request has got to, and who it
is waiting on. Admin, customer and handyman pages all use this file, so the three portals always agree.

The stage is worked out from the records the request already has (handyman answers, estimates, quotations,
invoices, appointments, the job, its completion, complaints and payout); it is not saved. So it can never
disagree with what really happened, and there is nothing to keep up to date.

    stage_of(service_request)  -> Stage(key, label, number, waiting_on, note)
    customer_stage(service_request) -> the same, but a held quotation shows as Quoting (customers never see
                                  quotations held by a check) and without the administrator's notes
    timeline_of(service_request) -> [{when, text}], oldest first
    STAGE_CHOICES               -> [(key, label)] for stage filters
"""
from dataclasses import dataclass


SUBMITTED = 'submitted'
DECLINED = 'declined'
ASSIGNED = 'assigned'
INSPECTION = 'inspection'
QUOTING = 'quoting'
QUOTATION_HELD = 'quotation_held'
QUOTATION_SENT = 'quotation_sent'
AWAITING_PAYMENT = 'awaiting_payment'
READY_TO_SCHEDULE = 'ready_to_schedule'
BOOKED = 'booked'
IN_PROGRESS = 'in_progress'
ON_HOLD = 'on_hold'
COMPLETED = 'completed'
AWAITING_PAYOUT = 'awaiting_payout'
CLOSED = 'closed'
ARCHIVED = 'archived'
CANCELLED = 'cancelled'

# key: (number, label, waiting on) - the spec's table, in its order. Cancelled can happen at any point.
STAGES = {
    SUBMITTED: (1, 'Submitted', 'Handyman'),
    DECLINED: (2, 'Handyman declined / choosing another', 'Customer'),
    ASSIGNED: (3, 'Assigned', 'Handyman'),
    INSPECTION: (4, 'Inspection', 'Admin'),
    QUOTING: (5, 'Quoting', 'Handyman'),
    QUOTATION_HELD: (6, 'Quotation held', 'Admin'),
    QUOTATION_SENT: (7, 'Quotation sent', 'Customer'),
    AWAITING_PAYMENT: (8, 'Awaiting payment', 'Customer'),
    READY_TO_SCHEDULE: (9, 'Ready to schedule', 'Handyman and customer'),
    BOOKED: (10, 'Booked', 'Work day'),
    IN_PROGRESS: (11, 'In progress', 'Handyman'),
    ON_HOLD: (12, 'On hold', 'Admin'),
    COMPLETED: (13, 'Completed', 'Customer'),
    AWAITING_PAYOUT: (14, 'Awaiting payout', 'Admin'),
    CLOSED: (15, 'Closed', 'Nobody'),
    ARCHIVED: (16, 'Archived', 'Nobody'),
    CANCELLED: (17, 'Cancelled', 'Nobody'),
}
STAGE_CHOICES = [(key, label) for key, (_, label, _) in STAGES.items()]
CUSTOMER_STAGE_CHOICES = [(key, label) for key, label in STAGE_CHOICES if key != QUOTATION_HELD]


@dataclass(frozen=True)
class Stage:
    key: str
    label: str
    number: int
    waiting_on: str
    note: str = ''          # a short reason, e.g. "A complaint is open on the job."

    @property
    def short(self):
        """The label for small badges."""
        return 'Handyman declined' if self.key == DECLINED else self.label

    @property
    def tone(self):
        """A colour group for the badge: ok (done), bad (stopped), wait (someone must act), info (in hand)."""
        if self.key in (CLOSED, ARCHIVED, COMPLETED, AWAITING_PAYOUT):
            return 'ok'
        if self.key in (CANCELLED, ON_HOLD, DECLINED, QUOTATION_HELD):
            return 'bad'
        if self.key in (BOOKED, IN_PROGRESS):
            return 'info'
        return 'wait'


def make(key, note='', waiting_on=None):
    number, label, default_waiting = STAGES[key]
    return Stage(key, label, number, waiting_on or default_waiting, note)


# ------------------------------------------------------------------ stage
def _active_job(sr):
    from jobs.models import Job
    return (Job.objects.filter(service_request=sr).exclude(status=Job.CANCELLED)
            .order_by('-created_at', '-pk').first())


def _open_complaint(job):
    from complaints.models import Complaint
    return job.complaints.exclude(status=Complaint.RESOLVED).exists()


def _extra_materials_waiting(sr):
    """A higher material cost or extra materials not answered or not paid yet."""
    from payments.models import Invoice, Quotation
    return (sr.quotations.filter(quotation_type=Quotation.EXTRA,
                                 status__in=[Quotation.SENT, Quotation.REVISION_REQUESTED, Quotation.HELD]).exists()
            or Invoice.objects.filter(request=sr, invoice_type=Invoice.ADDITIONAL, status=Invoice.ISSUED).exists())


def _job_stage(sr, job):
    """The stage once the job exists, or None when the job has not started and nothing is booked yet
    (then the earlier steps decide)."""
    from jobs.models import Job
    from payments.completion import JobCompletion, completion_of, confirmation_blocker, review_blocker
    from payments.payouts import HandymanPayout

    payout = HandymanPayout.objects.filter(job=job).first()
    if payout and payout.status == HandymanPayout.CONFIRMED:
        return make(CLOSED)
    if _open_complaint(job):
        return make(ON_HOLD, 'A complaint is open on the job.')
    if job.status == Job.COMPLETED:
        completion = completion_of(job)
        if completion is not None and completion.status == JobCompletion.PROBLEM:
            return make(ON_HOLD, 'The customer reported a problem with the work.')
        if payout:
            return make(AWAITING_PAYOUT, 'Paid; waiting for the handyman to confirm the payout.', 'Handyman')
        if not confirmation_blocker(job):
            if not review_blocker(job):
                return make(AWAITING_PAYOUT)
            return make(COMPLETED, 'Waiting for the administrator to review the job.', 'Admin')
        return make(COMPLETED, 'Waiting for the customer to confirm the work.')
    if _extra_materials_waiting(sr):
        return make(ON_HOLD, 'Extra materials are waiting for an answer or payment.', 'Customer')
    if job.status == Job.IN_PROGRESS:
        return make(IN_PROGRESS)
    # A job that has not started counts as Booked only once the service appointment is confirmed
    from .models import Appointment
    if sr.appointments.filter(appointment_type=Appointment.TYPE_SERVICE, status=Appointment.STATUS_CONFIRMED).exists():
        return make(BOOKED)
    return None


def _quotation_stage(sr, quote):
    """The stage from the Service Quotation (or the older labour quotation)."""
    from payments.models import Quotation, request_payment_state
    from .models import Appointment

    if quote.status == Quotation.ACCEPTED:
        higher = quote.extra_costs.filter(status__in=[Quotation.SENT, Quotation.REVISION_REQUESTED]).exists()
        if higher:
            return make(QUOTATION_SENT, 'The materials cost more than quoted; waiting for the customer.')
        if quote.extra_costs.filter(status=Quotation.HELD).exists():
            return make(QUOTATION_HELD, 'The higher material cost was held by a check.')
        payment = request_payment_state(sr)
        if payment != 'paid':
            note = 'Part of the payment is still due.' if payment == 'partial' else ''
            return make(AWAITING_PAYMENT, note)
        proposed = sr.appointments.filter(appointment_type=Appointment.TYPE_SERVICE,
                                          status=Appointment.STATUS_PENDING).exists()
        return make(READY_TO_SCHEDULE, 'A date was proposed; waiting for an answer.' if proposed else '')
    if quote.status == Quotation.HELD:
        return make(QUOTATION_HELD)
    if quote.status in (Quotation.SENT, Quotation.REVISED):
        return make(QUOTATION_SENT)
    if quote.status == Quotation.REVISION_REQUESTED:
        return make(QUOTING, 'The customer asked for changes; waiting for the new version.')
    if quote.status == Quotation.RETURNED:
        return make(QUOTING, 'The administrator returned the quotation to the handyman.')
    if quote.status == Quotation.DECLINED:
        return make(QUOTING, 'The customer declined the quotation.', 'Admin')
    return make(QUOTING)                                                       # draft


def stage_of(sr):
    """Where this service request has got to. See the module notes."""
    from payments.models import LabourEstimate, Quotation
    from .models import Appointment, ServiceRequest, ServiceRequestAssignment

    if sr.status == ServiceRequest.STATUS_CANCELLED:
        return make(CANCELLED)
    if getattr(sr, 'is_archived', False):                      # set by the monthly archive (later task)
        return make(ARCHIVED)

    job = _active_job(sr)
    if job is not None:
        stage = _job_stage(sr, job)
        if stage is not None:
            return stage
    if sr.status == ServiceRequest.STATUS_COMPLETED:          # older requests completed without a job record
        return make(COMPLETED)
    if sr.appointments.filter(appointment_type=Appointment.TYPE_SERVICE, status=Appointment.STATUS_CONFIRMED).exists():
        return make(BOOKED)

    quote = (sr.quotations.filter(quotation_type__in=[Quotation.SERVICE, Quotation.LABOUR])
             .exclude(status__in=[Quotation.CANCELLED, Quotation.REPLACED]).order_by('-created_at', '-pk').first())
    if quote is not None:
        return _quotation_stage(sr, quote)

    inspection = sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION).exclude(
        status=Appointment.STATUS_CANCELLED)
    if inspection.exclude(status=Appointment.STATUS_COMPLETED).exists():
        return make(INSPECTION, 'The inspection visit is being arranged or is due.', 'Customer and handyman')
    if sr.inspection_requests.exists() and not inspection.exists():
        return make(INSPECTION, 'The handyman asked for an inspection; the administrator schedules it.')

    estimate = sr.labour_estimates.order_by('-created_at', '-pk').first()
    if estimate is not None:
        if estimate.status == LabourEstimate.SUBMITTED:
            return make(QUOTING, 'The labour estimate is waiting for the administrator.', 'Admin')
        if estimate.status == LabourEstimate.APPROVED:
            return make(QUOTING, 'The labour estimate is approved; the quotation is being prepared.')
        return make(QUOTING, 'Waiting for a new labour estimate.')

    latest = sr.handyman_responses.order_by('-sent_at', '-pk').first()
    if sr.status == ServiceRequest.STATUS_REVIEWING or (latest and latest.status == ServiceRequestAssignment.STATUS_REJECTED):
        return make(DECLINED)
    if latest and latest.status == ServiceRequestAssignment.STATUS_ACCEPTED:
        done = inspection.filter(status=Appointment.STATUS_COMPLETED).exists()
        return make(ASSIGNED, 'The inspection is done; waiting for the labour estimate.' if done else '')
    if sr.status in (ServiceRequest.STATUS_ASSIGNED, ServiceRequest.STATUS_BOOKED) and latest is None:
        return make(BOOKED if sr.status == ServiceRequest.STATUS_BOOKED else ASSIGNED)
    if latest is None or latest.status == ServiceRequestAssignment.STATUS_WITHDRAWN:
        return make(SUBMITTED, 'Not sent to a handyman yet.', 'Admin')
    return make(SUBMITTED)


def customer_stage(sr):
    """The stage as the customer may see it: a held quotation is still being prepared for them."""
    stage = stage_of(sr)
    if stage.key == QUOTATION_HELD:
        return make(QUOTING)
    if stage.waiting_on == 'Admin' and stage.key in (QUOTING, SUBMITTED, INSPECTION):
        return make(stage.key)                           # no notes about the administrator's checks
    return stage


# ------------------------------------------------------------------ timeline
def _name(user):
    return (user.get_full_name() or user.username) if user else 'the handyman'


def timeline_of(sr):
    """What happened to the request, oldest first: [{when (aware datetime), text}]."""
    from jobs.models import Job
    from payments.completion import JobCompletion
    from payments.models import Invoice, InvoicePayment, Quotation
    from payments.payouts import HandymanPayout
    from .models import Appointment, ServiceRequestAssignment

    events = [(sr.created_at, f'Request {sr.reference} submitted')]
    for answer in sr.handyman_responses.select_related('handyman'):
        events.append((answer.sent_at, f'Sent to {_name(answer.handyman)}'))
        if answer.responded_at and answer.status == ServiceRequestAssignment.STATUS_ACCEPTED:
            events.append((answer.responded_at, f'Accepted by {_name(answer.handyman)}'))
        elif answer.responded_at and answer.status == ServiceRequestAssignment.STATUS_REJECTED:
            events.append((answer.responded_at, f'Declined by {_name(answer.handyman)}'))
    for ask in sr.inspection_requests.all():
        events.append((ask.created_at, 'Inspection requested by the handyman'))
    for quote in sr.quotations.exclude(status=Quotation.DRAFT):
        name = 'Higher material cost' if quote.quotation_type == Quotation.EXTRA else 'Quotation'
        if quote.sent_at:
            events.append((quote.sent_at, f'{name} {quote.number} sent'))
        if quote.responded_at and quote.status == Quotation.ACCEPTED:
            events.append((quote.responded_at, f'{name} {quote.number} accepted'))
        elif quote.responded_at and quote.status == Quotation.DECLINED:
            events.append((quote.responded_at, f'{name} {quote.number} declined'))
    for invoice in Invoice.objects.filter(request=sr).exclude(status=Invoice.CANCELLED):
        events.append((invoice.issued_at, f'Invoice {invoice.number} issued'))
    for payment in InvoicePayment.objects.filter(invoice__request=sr, status=InvoicePayment.CLEARED).select_related('invoice'):
        if payment.cleared_at:
            events.append((payment.cleared_at, f'Payment cleared on {payment.invoice.number}'))
    for visit in sr.appointments.filter(confirmed_at__isnull=False):
        kind = 'Inspection' if visit.appointment_type == Appointment.TYPE_INSPECTION else 'Service'
        events.append((visit.confirmed_at, f'{kind} booked for {visit.appointment_date:%d %b %Y}'))
    for job in Job.objects.filter(service_request=sr):
        first = job.time_logs.order_by('arrived_at').first()
        if first:
            events.append((first.arrived_at, 'Work started'))
        if job.completed_at:
            events.append((job.completed_at, 'Work completed'))
        completion = JobCompletion.objects.filter(job=job).first()
        if completion and completion.responded_at and completion.status == JobCompletion.CONFIRMED:
            events.append((completion.responded_at, 'Confirmed by the customer'))
        if completion and completion.reviewed_at:
            events.append((completion.reviewed_at, 'Reviewed by the administrator'))
        payout = HandymanPayout.objects.filter(job=job).first()
        if payout:
            events.append((payout.recorded_at, f'Payout {payout.number} paid on {payout.date_paid:%d %b %Y}'))
            if payout.confirmed_at:
                events.append((payout.confirmed_at, 'Payout confirmed by the handyman'))
    events.sort(key=lambda e: e[0])
    return [{'when': when, 'text': text} for when, text in events]
