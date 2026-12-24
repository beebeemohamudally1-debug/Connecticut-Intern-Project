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
needs no migration. Run once a day: python manage.py send_unanswered_reminders (run_daily_tasks does it)."""
from datetime import timedelta

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from notifications.services import notify_admins, notify_user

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


def _already(recipient, title, offer, reference):
    return Notification.objects.filter(
        recipient=recipient, title=title, created_at__gte=offer.sent_at, message__contains=reference).exists()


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
    """Send what is due. Returns (reminded, returned): lists of ServiceRequest."""
    now = now or timezone.now()
    remind_after, expire_after = timedelta(hours=reminder_hours()), timedelta(hours=response_hours())
    reminded, returned = [], []
    for offer in _unanswered_offers():
        sr, waited = offer.service_request, now - offer.sent_at
        ref = sr.reference
        if waited >= expire_after:
            fresh = False
            if not _already(sr.customer, EXPIRED_CUSTOMER_TITLE, offer, ref):
                notify_user(sr.customer, 'service_request', EXPIRED_CUSTOMER_TITLE,
                            f'{ref} was not answered within {response_hours()} hours. You can choose another handyman.',
                            reverse('customer_portal:request_submitted', args=[sr.pk]) + '#choose')
                fresh = True
            if not _already_admin(offer, ref):
                notify_admins('service_request', EXPIRED_ADMIN_TITLE,
                              f'{ref} was not answered by {_name(offer.handyman)} within {response_hours()} hours. '
                              'The customer was told to choose another handyman.',
                              reverse('bookings:admin_request_detail', args=[sr.pk]))
                fresh = True
            if fresh:
                returned.append(sr)
        elif waited >= remind_after and not _already(offer.handyman, REMINDER_TITLE, offer, ref):
            notify_user(offer.handyman, 'service_request', REMINDER_TITLE,
                        f'{ref} was sent to you and has not been answered yet. The customer may choose another '
                        f'handyman after {response_hours()} hours.', reverse('dashboard:job_requests'))
            reminded.append(sr)
    return reminded, returned


def _already_admin(offer, reference):
    return Notification.objects.filter(
        title=EXPIRED_ADMIN_TITLE, created_at__gte=offer.sent_at, message__contains=reference).exists()


def _name(user):
    return user.get_full_name() or user.username
