"""Quotations nobody answered by their validity date (spec 2.10).

A sent Service Quotation with a validity date in the past becomes Expired. The customer can no longer answer it
(Quotation._respond refuses too, so it is safe even before this runs), the customer, the handyman and the
administrators are told, and the handyman can send a new quotation (an expired quotation is not a live one).
Nothing is charged: an unanswered quotation has no invoice. Running it again never expires a quotation twice.

How long a quotation stays valid is an open decision, so it is a setting: QUOTATION_VALID_DAYS in config/settings.py
(empty = quotations never expire by themselves, unless the handyman sets a date).

Run it every day:   python manage.py expire_quotations      (or python manage.py run_daily_tasks)"""
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from notifications.services import notify_admins, notify_user

from .models import Quotation


def _expire(quotation):
    """Mark one sent quotation expired and tell everyone. Returns False when it was answered a moment ago."""
    updated = Quotation.objects.filter(pk=quotation.pk, status=Quotation.SENT).update(status=Quotation.EXPIRED)
    if not updated:
        return False
    quotation.status = Quotation.EXPIRED
    ref, day = quotation.request.reference, f"{quotation.valid_until:%d/%m/%Y}"
    notify_user(quotation.request.customer, 'quotation', f"Quotation expired for {ref}",
                f"Quotation {quotation.number} was valid until {day} and was not answered. "
                "Ask your handyman to send a new quotation, or raise a ticket in the Help Centre.",
                url=reverse('payments:quotation_detail', args=[quotation.pk]))
    if quotation.handyman:
        notify_user(quotation.handyman, 'quotation', f"Quotation expired for {ref}",
                    f"The customer did not answer quotation {quotation.number} by {day}. "
                    "You can send a new quotation.",
                    url=reverse('payments:handyman_quotation_detail', args=[quotation.pk]))
    notify_admins('quotation', f"Quotation expired for {ref}",
                  f"Quotation {quotation.number} for {ref} expired on {day} without an answer.",
                  url=reverse('payments:quotation_detail_admin', args=[quotation.pk]))
    return True


def _past_due(today):
    return (Quotation.objects.filter(quotation_type=Quotation.SERVICE, status=Quotation.SENT, valid_until__lt=today)
            .select_related('request', 'request__customer', 'labour_estimate__handyman').order_by('valid_until', 'pk'))


def expire_quotations(today=None):
    """Expire every sent Service Quotation whose validity date has passed. Returns the quotations expired now."""
    today = today or timezone.localdate()
    expired = []
    for quotation in _past_due(today):
        with transaction.atomic():
            if _expire(quotation):
                expired.append(quotation)
    return expired


def expire_for_request(service_request, today=None):
    """Expire this request's out-of-date sent quotation now, without waiting for the daily job. The handyman
    sending a new quotation calls it, so an expired quotation never blocks the new one."""
    today = today or timezone.localdate()
    return [q for q in _past_due(today).filter(request=service_request) if _expire(q)]
