"""The inspection of a request as its handyman sees it. Job Requests, Assigned Jobs and services.request_inspection() use
the same rules, so a button is never shown for something the server refuses."""
from payments.inspection_fee import covers_fee, live_invoice
from payments.models import Quotation

from .models import Appointment, InspectionRequest, ServiceRequest, ServiceRequestAssignment


def _visits(sr):
    return [v for v in sr.appointments.all()
            if v.appointment_type == Appointment.TYPE_INSPECTION and v.status != Appointment.STATUS_CANCELLED]


def _quoted(sr):
    return any(q.status != Quotation.CANCELLED for q in sr.quotations.all())


def request_issue(sr, handyman):
    """Why this handyman cannot ask for an inspection now, in a sentence. '' means he can."""
    accepted = any(a.handyman_id == handyman.pk and a.status == ServiceRequestAssignment.STATUS_ACCEPTED
                   for a in sr.handyman_responses.all())
    if sr.status != ServiceRequest.STATUS_ASSIGNED or not accepted:
        return 'You can request an inspection only for a request you accepted and have not booked.'
    if _quoted(sr):
        return 'A quotation already exists for this request.'
    if any(i.handyman_id == handyman.pk for i in sr.inspection_requests.all()):
        return 'You already requested an inspection for this request.'
    if _visits(sr):                                  # an earlier handyman's visit: the customer pays for one only
        return 'An inspection visit already took place for this request. Quote from the details and photos.'
    return ''


class HandymanInspection:
    """What the handyman's pages show about the inspection of one request he accepted."""

    def __init__(self, sr, handyman):
        from .services import can_complete_inspection           # local import avoids a circular import
        self.sr = sr
        self.can_request = not request_issue(sr, handyman)
        # his own inspection request, not the one of an earlier handyman
        self.ask = next((i for i in sr.inspection_requests.all() if i.handyman_id == handyman.pk), None)
        self.visit = max((v for v in _visits(sr) if v.handyman_id == handyman.pk), key=lambda v: v.pk, default=None)
        self.can_mark_done = bool(self.visit and can_complete_inspection(self.visit))
        self.can_quote_now = sr.status == ServiceRequest.STATUS_ASSIGNED and not _quoted(sr)

    @property
    def fee(self):
        """'' (no fee invoice), 'paid', 'due' or 'refunded'."""
        if not hasattr(self, '_fee'):
            accepted = self.ask is not None and self.ask.status == InspectionRequest.ACCEPTED
            invoice = live_invoice(self.sr) if accepted else None
            self._fee = ('' if invoice is None else 'paid' if covers_fee(invoice) else
                         'refunded' if invoice.status == invoice.PAID else 'due')
        return self._fee

    @property
    def fee_refunded(self):
        return self.fee == 'refunded'
