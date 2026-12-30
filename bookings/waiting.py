"""Nobody left to choose (specification v6, 11.3 item 2): what the customer and the administrators are told, and
"Tell me when one is available".

    tell_who_is_next(sr, happened)   a handyman declined or left and nothing is paid: choose another, or nobody is left
    watch_for_handyman(sr, customer) the customer asks to be told
    notify_waiting_customers()       tells them, once. Every hour (run_hourly_tasks), every day (run_daily_tasks), and
                                     right after a handyman becomes free: somebody_may_be_free()
"""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from notifications.services import notify_admins, notify_user
from services.models import ServiceArea

from .handymen import one_pool, other_handymen
from .models import HandymanWatch, ServiceRequest
from .unanswered import no_other_handyman


def region_of(sr):
    """The region of a request, in words. The form asks for it but only the address is saved, so: the region named in
    the address, else the one of the customer's account, else ''."""
    address = (sr.service_address or '').lower()
    named = [n for n in ServiceArea.objects.values_list('name', flat=True) if n.lower() in address]
    if named:
        return max(named, key=len)
    return sr.customer.region.name if sr.customer.region else ''


def what_is_needed(sr):
    """'Plumbing, Moka': the service and region nobody covers."""
    return ', '.join(filter(None, [sr.service_category or 'Any service', region_of(sr)]))


def only_other_days(sr):
    """True when nobody is left only because of the preferred day: the others usually work on other days."""
    return bool(sr.preferred_date) and any(c['off_day'] and not c['full'] for c in other_handymen(sr, for_admin=True))


def _customer_url(sr):
    return reverse('customer_portal:request_submitted', args=[sr.pk]) + '#choose'


def tell_who_is_next(sr, happened, admin_title, admin_text='', admin_query=''):
    """A handyman declined, left or ran out of time, and nothing is paid. The customer chooses another one, or hears that
    nobody is left; the administrators are told which of the two it is. happened: one sentence with the reference."""
    admin_url = reverse('bookings:admin_request_detail', args=[sr.pk]) + admin_query
    detail = f'{happened} {admin_text}'.strip()
    if other_handymen(sr):
        notify_user(sr.customer, 'service_request', 'Choose another handyman',
                    f'{happened} You have paid nothing for the job. Choose another handyman and we send your request at once.',
                    url=_customer_url(sr))
        notify_admins('service_request', admin_title, f'{detail} The customer was asked to choose another handyman.', url=admin_url)
        return
    notify_user(sr.customer, 'service_request', 'No other handyman is available now',
                f'{happened} No other handyman covers this service now, and our team has been told. On the page of your '
                'request you can ask us to tell you when one is available, or cancel the request.', url=_customer_url(sr))
    notify_admins('service_request', f'Nobody can take {sr.reference}',
                  f'{detail} No other handyman can take it now ({what_is_needed(sr)}). Approve a handyman for this service, '
                  'or decline the request.', url=admin_url)


@transaction.atomic
def watch_for_handyman(service_request, customer):
    """The customer wants to be told when somebody can take the request. Asking twice changes nothing."""
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=service_request.pk)
    if sr.customer_id != customer.pk:
        raise ValidationError('Only the customer who made this request can ask for this.')
    if not no_other_handyman(sr):
        raise ValidationError('This is not needed now. Look at your request for the next step.')
    watch, new = HandymanWatch.objects.get_or_create(service_request=sr)
    if watch.notified_at is not None:           # told before, and that handyman is gone again
        watch.notified_at = None
        watch.save(update_fields=['notified_at'])
    if new:
        notify_admins('service_request', f'A customer waits for a handyman: {sr.reference}',
                      f'Nobody can take {sr.reference} now ({what_is_needed(sr)}). The customer asked to be told when '
                      'somebody is available.', url=reverse('bookings:admin_request_detail', args=[sr.pk]))
    return watch


def is_watching(sr):
    return HandymanWatch.objects.filter(service_request=sr, notified_at__isnull=True).exists()


def stop_watching(sr):
    """The request was cancelled, or sent to somebody."""
    HandymanWatch.objects.filter(service_request=sr).delete()


def notify_waiting_customers(now=None):
    """Tell each waiting customer once that a handyman can take the request. Returns the requests told about. Two
    customers who wait for the same handyman are both told: the first one to choose gets the place."""
    from .services import can_choose_another
    told = []
    with one_pool():
        for watch in HandymanWatch.objects.filter(notified_at__isnull=True).select_related('service_request__customer'):
            sr = watch.service_request
            if not can_choose_another(sr) or not other_handymen(sr):
                continue
            with transaction.atomic():
                # The update decides who sends it, so two runs at the same moment send one message
                if HandymanWatch.objects.filter(pk=watch.pk, notified_at__isnull=True).update(notified_at=now or timezone.now()):
                    notify_user(sr.customer, 'service_request', f'A handyman is available for {sr.reference}',
                                f'You can choose a handyman for {sr.reference} now.', url=_customer_url(sr))
                    told.append(sr)
    return told


def somebody_may_be_free():
    """A handyman was approved, paid, ended a pause or finished a job: tell the customers who wait. It runs after the
    change is saved, and a problem here never undoes that change."""
    transaction.on_commit(notify_waiting_customers, robust=True)
