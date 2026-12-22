"""Notifications the administrator sends from the payments pages. Uses the notifications app (notify_user),
so they appear in the recipient's bell menu. This module must not import payments.views (views imports it).

The 'Notify Handyman' button on the quotation page sends one of three messages, depending on the quotation:
  approved - the customer approved the MATERIAL quotation: buy the materials and upload the receipts
  accepted - the customer accepted the LABOUR quotation: send the material request (or one with cost 0)
  declined - the customer declined either quotation: do not buy the materials / plan the job
Each is sent at most once per quotation; the notification itself is the record, so no extra column is needed."""
from django.core.exceptions import ValidationError
from django.urls import reverse

from bookings.models import ServiceRequestAssignment
from notifications.models import Notification
from notifications.services import notify_user

from .models import Quotation
from .material_navigation import material_request_url
APPROVED, ACCEPTED, DECLINED = 'approved', 'accepted', 'declined'


def notice_kind(quotation):
    """Which message applies to this quotation right now, or None."""
    if quotation.status == Quotation.DECLINED:
        return DECLINED
    if quotation.status == Quotation.ACCEPTED:
        return APPROVED if quotation.quotation_type == Quotation.MATERIAL else ACCEPTED
    return None


def notice_title(quotation, kind):
    return {
        APPROVED: f"Material quotation {quotation.number} approved",
        ACCEPTED: f"Labour quotation {quotation.number} accepted",
        DECLINED: f"Quotation {quotation.number} declined by the customer",
    }[kind]


def handyman_for(quotation):
    """The handyman this quotation is about, or None."""
    purchase = getattr(quotation, 'purchase_request', None)          # material quotations
    if purchase is not None:
        return purchase.handyman
    if quotation.labour_estimate_id:                                  # labour quotations made from an estimate
        return quotation.labour_estimate.handyman
    assignment = (ServiceRequestAssignment.objects.filter(service_request=quotation.request, status='accepted')
                  .select_related('handyman').first())
    return assignment.handyman if assignment else None


def handyman_notified_on(quotation):
    """When the handyman was told about the customer's answer, or None. Safe to call for any quotation."""
    kind = notice_kind(quotation)
    handyman = handyman_for(quotation) if kind else None
    if handyman is None:
        return None
    sent = (Notification.objects.filter(recipient=handyman, title=notice_title(quotation, kind))
            .order_by('created_at').first())
    return sent.created_at if sent else None


def notify_handyman_about_quotation(quotation, by):
    """Tell the handyman what the customer decided. Raises ValidationError with a message the admin can read."""
    if getattr(by, 'role', None) != 'admin':
        raise ValidationError("Only an administrator can notify the handyman.")
    kind = notice_kind(quotation)
    if kind is None:
        raise ValidationError("The customer has not answered this quotation yet.")
    handyman = handyman_for(quotation)
    if handyman is None:
        raise ValidationError("No handyman is linked to this quotation.")
    sent = handyman_notified_on(quotation)
    if sent:
        raise ValidationError(f"The handyman was already notified on {sent:%d %b %Y}.")

    ref, number = quotation.request.reference, quotation.number
    is_material = quotation.quotation_type == Quotation.MATERIAL
    purchase = getattr(quotation, 'purchase_request', None)
    if kind == APPROVED:
        message = (f"The customer approved material quotation {number} for {ref}. "
                   "You can now buy the materials and upload the receipts.")
        url = material_request_url(purchase)
    elif kind == ACCEPTED:
        message = (f"The customer accepted labour quotation {number} for {ref}. "
                   "Send your material request now, or one with a cost of 0 if no materials are needed.")
        url = reverse('payments:my_materials')
    else:
        message = (f"The customer declined {'material' if is_material else 'labour'} quotation {number} for {ref}. "
                   f"Please do not {'buy the materials' if is_material else 'plan the job'}.")
        url = (
            material_request_url(purchase)
            if is_material
            else reverse('payments:my_estimates')
        )
    notification = notify_user(handyman, 'quotation', notice_title(quotation, kind), message, url=url)
    if notification is None:
        raise ValidationError("The handyman's account is inactive, so nothing was sent.")
    return notification


notify_handyman_material_approved = notify_handyman_about_quotation      # the name used in the first version
