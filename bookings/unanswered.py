"""Requests the handyman has not answered (spec 1.10 / gap T10): a reminder, then the request goes back to the customer.

Rules
    reminder   an offer still unanswered after settings.UNANSWERED_REMINDER_HOURS (default 12) reminds the handyman once.
    expiry     after settings.HANDYMAN_RESPONSE_HOURS (the existing 24) the customer and the administrators are told
               once, and the customer's page already offers "Choose another handyman" (bookings.services.can_choose_another).
               The first offer stays open until the customer picks someone else, so a late answer is not lost; the
               handyman's response rate is not changed, because the offer is not withdrawn behind his back.
    only       the latest offer on a request that is still sent (not accepted, declined, withdrawn); requests that are
               cancelled, completed or booked are skipped.
The spec gives no hours, so both are plain settings (open decision), not numbers fixed in code.
Each message is sent once per offer: it is looked up in the notifications, so this can run as often as wanted and
needs no migration. Run it every hour (SCHEDULING.md) so each message goes out close to its time:
python manage.py send_unanswered_reminders. run_daily_tasks also runs it, as a safety net. When it only runs
once a day, an offer that is already past the expiry still gets its reminder (worded for that case) together with the
customer's notice, so no one is skipped."""
import re
from datetime import timedelta

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from notifications.services import notify_admins, notify_user

from .handymen import other_handymen
from .models import ServiceRequest, ServiceRequestAssignment

DEFAULT_REMINDER_HOURS = 12
REMINDER_TITLE = 'Reminder: a request is waiting for your answer'
EXPIRED_CUSTOMER_TITLE = 'Your request was not answered'
EXPIRED_ADMIN_TITLE = 'A request was not answered in time'
_CLOSED = (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED, ServiceRequest.STATUS_BOOKED)


def _hours(name, default):
    try:
        return max(1, int(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return default


def reminder_hours():
    return _hours('UNANSWERED_REMINDER_HOURS', DEFAULT_REMINDER_HOURS)


def response_hours():
    return _hours('HANDYMAN_RESPONSE_HOURS', 24)


def _mentions(reference):
    """The reference as a whole: SR-1042 does not match SR-10427."""
    return re.compile(rf'(?<![0-9A-Za-z-]){re.escape(reference)}(?![0-9A-Za-z-])')


def _already(offer, title, reference, recipient=None):
    """True when this message was already sent for this offer (sent after the offer, naming exactly this request)."""
    found = Notification.objects.filter(title=title, created_at__gte=offer.sent_at, message__contains=reference)
    if recipient is not None:
        found = found.filter(recipient=recipient)
    pattern = _mentions(reference)
    return any(pattern.search(message) for message in found.values_list('message', flat=True))


def no_other_handyman(sr):
    """True when the request is past the handyman's response time and nobody else can be offered it (the customer
    has nobody to choose, so the pages must not offer a choice)."""
    from .services import can_choose_another
    latest = sr.handyman_responses.order_by('-sent_at', '-pk').first()
    return bool(latest is not None and latest.status == ServiceRequestAssignment.STATUS_SENT
                and can_choose_another(sr) and not other_handymen(sr))


def _unanswered_offers():
    """The latest offer of every open request, when it is still waiting for an answer."""
    offers = ServiceRequestAssignment.objects.filter(status=ServiceRequestAssignment.STATUS_SENT) \
        .exclude(service_request__status__in=_CLOSED).select_related('service_request__customer', 'handyman') \
        .order_by('sent_at', 'pk')
    for offer in offers:
        newest = offer.service_request.handyman_responses.order_by('-sent_at', '-pk').first()
        if newest is not None and newest.pk == offer.pk:
            yield offer


def send_unanswered_reminders(now=None):
    """Send what is due. Returns (reminded, returned): the requests whose reminder / notice was really sent."""
    now = now or timezone.now()
    remind_after, expire_after = timedelta(hours=reminder_hours()), timedelta(hours=response_hours())
    reminded, returned = [], []
    for offer in _unanswered_offers():
        sr, waited = offer.service_request, now - offer.sent_at
        ref = sr.reference
        expired = waited >= expire_after
        others = bool(other_handymen(sr)) if expired else True
        if waited >= remind_after and not _already(offer, REMINDER_TITLE, ref, offer.handyman):
            if not expired:
                when = f'The customer may choose another handyman after {response_hours()} hours.'
            elif others:
                when = 'The customer has been told they can choose another handyman. You can still answer it.'
            else:
                when = 'The customer has been told no other handyman is available, so your answer is needed. You can still answer it.'
            sent = notify_user(offer.handyman, 'service_request', REMINDER_TITLE,
                               f'{ref} was sent to you and has not been answered yet. {when}', reverse('dashboard:job_requests'))
            if sent is not None:                            # None: the handyman's account is inactive
                reminded.append(sr)
        if expired:
            fresh = False
            who = _name(offer.handyman)
            if not _already(offer, EXPIRED_CUSTOMER_TITLE, ref, sr.customer):
                text = (f'{ref} was not answered within {response_hours()} hours. You can choose another handyman.'
                        if others else
                        f'{ref} was not answered within {response_hours()} hours, and no other handyman is available '
                        f'for it yet. {who} can still answer it, and the office has been told.')
                if notify_user(sr.customer, 'service_request', EXPIRED_CUSTOMER_TITLE, text,
                               reverse('customer_portal:request_submitted', args=[sr.pk]) + '#choose') is not None:
                    fresh = True
            if not _already(offer, EXPIRED_ADMIN_TITLE, ref):
                notify_admins('service_request', EXPIRED_ADMIN_TITLE,
                              f'{ref} was not answered by {who} within {response_hours()} hours. '
                              + ('The customer was told to choose another handyman.' if others else
                                 f'No other eligible handyman exists for it. {who} can still answer; if the request '
                                 'cannot be filled, open it and use Decline Request.'),
                              reverse('bookings:admin_request_detail', args=[sr.pk]))
                fresh = True
            if fresh:
                returned.append(sr)
    return reminded, returned


def _name(user):
    return user.get_full_name() or user.username
