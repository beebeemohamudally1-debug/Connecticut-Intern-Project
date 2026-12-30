"""No request waits for ever because a handyman says nothing (specification v6, 11.3 item 4 / V7 rule 1).

    accepted, and no quotation     reminded after quote_remind_days (2), released after quote_release_days (4). The customer
                                   chooses another handyman (a paid job: an administrator reassigns it), the administrators
                                   are told, and it counts as the handyman's cancellation (decision D10).
    a confirmed inspection visit   reminded the same way to mark the visit as done. He is not released then, because the
    that nobody marked as done     visit may have taken place and its fee is paid: the administrators are asked to look.

The days start when it became the handyman's turn: he accepted, his visit was done or cancelled, the customer declined the
visit, the fee was refunded, or his quotation came back. Whose turn it is comes from bookings/stages.py, so days on which
the customer or the administrator has to act are never counted.

The numbers are on the Settings page, tab "Time limits". A DeadlineNotice makes each step happen once. After days without
the server, a request still gets one step per run, and always the full time between the reminder and the release.
Run it every day: python manage.py run_deadlines (it is in run_daily_tasks)."""
from datetime import timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job
from notifications.services import notify_admins, notify_user
from payments.models import Quotation
from site_settings.values import current

from .models import (Appointment, AppointmentEvent, DeadlineNotice, InspectionRequest, ServiceRequest,
                     ServiceRequestAssignment as Offer)
from .slots import slot_end
from .stages import ASSIGNED, INSPECTION, QUOTING, stage_of

QUOTE, VISIT = 'quote', 'visit'


def limits():
    """(days until the reminder, days until the release)."""
    site = current()
    return site.quote_remind_days, max(site.quote_release_days, site.quote_remind_days + 1)


def open_visit(sr):
    """The confirmed inspection visit nobody marked as done yet. It can be the visit of a handyman who left since."""
    return (sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION, status=Appointment.STATUS_CONFIRMED)
            .select_related('handyman').order_by('-pk').first())


def waiting_since(sr, offer):
    """(QUOTE or VISIT, since when) while the request waits for this handyman to quote or to mark his visit as done,
    else (None, None)."""
    if (offer.status != Offer.STATUS_ACCEPTED or offer.responded_at is None or sr.status != ServiceRequest.STATUS_ASSIGNED
            or sr.jobs.exclude(status=Job.CANCELLED).exists()):
        return None, None
    stage = stage_of(sr)
    if 'Handyman' not in stage.waiting_on:
        return None, None
    visits = sr.appointments.filter(appointment_type=Appointment.TYPE_INSPECTION)
    if stage.key == INSPECTION:
        visit = open_visit(sr)
        return (VISIT, max(slot_end(visit.appointment_date, visit.time_slot), offer.responded_at)) if visit else (None, None)
    if stage.key == QUOTING:
        quote = (sr.quotations.filter(quotation_type=Quotation.SERVICE)
                 .exclude(status__in=[Quotation.CANCELLED, Quotation.REPLACED]).order_by('-created_at', '-pk').first())
        came_back = {Quotation.RETURNED: 'checked_at', Quotation.REVISION_REQUESTED: 'responded_at'}
        if quote is None or quote.status not in came_back:
            return None, None                                       # the earlier estimate process, or a draft
        return QUOTE, getattr(quote, came_back[quote.status]) or quote.created_at
    if stage.key != ASSIGNED:
        return None, None
    since = [offer.responded_at]
    since += AppointmentEvent.objects.filter(
        appointment__in=visits.filter(handyman=offer.handyman_id), event_type__in=[AppointmentEvent.COMPLETED, AppointmentEvent.CANCELLED]
    ).values_list('created_at', flat=True)
    ask = sr.inspection_requests.filter(handyman=offer.handyman_id).first()
    if ask and ask.responded_at and ask.status == InspectionRequest.DECLINED:
        since.append(ask.responded_at)
    if ask and ask.status == InspectionRequest.ACCEPTED:            # his turn again only because the fee was refunded
        from payments.models import Invoice, Refund
        since += (Refund.objects.filter(invoice__request=sr, invoice__invoice_type=Invoice.INSPECTION)
                  .exclude(status=Refund.CANCELLED).values_list('created_at', flat=True))
    return QUOTE, max(since)


def day_text(moment):
    day = timezone.localtime(moment)
    return f'{day.day} {day:%b %Y}'


def quote_by(sr, offer):
    """'4 Jan 2027': the day after which the handyman loses the request, for his page. '' when nothing waits for him."""
    what, since = waiting_since(sr, offer)
    if what != QUOTE:
        return ''
    sent = DeadlineNotice.objects.filter(service_request=sr, kind=f'{QUOTE}_reminder', key=_key(offer, since)).first()
    return day_text(_release_on(since, sent.sent_at if sent else timezone.now()))


def _key(offer, since):
    """A new start is a new wait, with its own reminder."""
    return f'{offer.pk}:{since:%Y%m%d%H%M%S}'


def _release_on(since, reminded):
    """He always has the full time between the reminder and the release, also when the reminder went out late."""
    remind_days, release_days = limits()
    return max(since + timedelta(days=release_days), reminded + timedelta(days=release_days - remind_days))


def _claim(sr, kind, key, now):
    """True for the one run that may do this step."""
    return DeadlineNotice.objects.get_or_create(service_request=sr, kind=kind, key=key, defaults={'sent_at': now})[1]


def _name(user):
    return user.get_full_name() or user.username


def _remind(sr, offer, what, release_on):
    url = reverse('dashboard:assigned_jobs') + f'?job=r{sr.pk}'
    if what == VISIT:
        visitor = open_visit(sr).handyman
        notify_user(visitor, 'service_request', f'Reminder: mark your visit for {sr.reference} as done',
                    f'The inspection visit for {sr.reference} is over. Mark it as done'
                    + (', then send your quotation.' if visitor == offer.handyman else ', so the next handyman can go on.'),
                    url=url if visitor == offer.handyman else reverse('dashboard:job_requests'))
    else:
        notify_user(offer.handyman, 'service_request', f'Reminder: send your quotation for {sr.reference}',
                    f'The customer is waiting for your quotation for {sr.reference}. Send it by {day_text(release_on)}. After that '
                    'the customer can choose another handyman, and it counts as a cancellation.', url=url)


def _ask_admin_about_visit(sr, offer):
    notify_admins('service_request', f'Inspection not marked as done: {sr.reference}',
                  f'{_name(open_visit(sr).handyman)} has not marked the inspection visit for {sr.reference} as done. Ask what happened, '
                  'then mark the visit, or give the request to another handyman.',
                  url=reverse('bookings:admin_request_detail', args=[sr.pk]))


def _release_silent(sr, offer, days):
    from .cancellation import SYSTEM, _release, _materials_note
    from .waiting import tell_who_is_next
    name = _name(offer.handyman)
    note = f'No quotation within {days} days.'
    paid = _release(sr, offer, role=SYSTEM, by=None, reason=Offer.END_NO_QUOTATION, note=note,
                    why='The handyman did not send a quotation in time.')
    notify_user(offer.handyman, 'service_request', f'You are no longer on {sr.reference}',
                f'You did not send a quotation for {sr.reference} within {days} days, so the request goes to somebody else. It '
                'counts as a cancellation. Do not travel to the customer.', url=reverse('dashboard:job_requests'))
    happened = f'{name} did not send a quotation for {sr.reference} in time.'
    if not paid:
        tell_who_is_next(sr, happened, f'No quotation in time for {sr.reference}')
        return
    notify_user(sr.customer, 'service_request', 'We are finding you another handyman',
                f'{happened} Your payment is safe. We are finding a replacement, who sends you his own price: what you paid '
                'counts towards it. You can also cancel for a refund.',
                url=reverse('customer_portal:request_submitted', args=[sr.pk]))
    notify_admins('service_request', f'{sr.reference} needs a new handyman',
                  f'{happened} The customer already paid or reported a transfer. Reassign the job.{_materials_note(sr)}',
                  url=reverse('bookings:admin_request_detail', args=[sr.pk]))


@transaction.atomic
def _step(offer_pk, now):
    """At most one step for one accepted request: 'reminded', 'released', 'admin' or ''. Everything is read again under
    the lock, so a quotation sent a moment before wins."""
    from .cancellation import _lock_work_and_money
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(handyman_responses=offer_pk)
    offer = Offer.objects.select_for_update().select_related('handyman').get(pk=offer_pk)
    _lock_work_and_money(sr)
    what, since = waiting_since(sr, offer)
    if what is None:
        return ''
    remind_days, release_days = limits()
    waited, gap = now - since, timedelta(days=release_days - remind_days)
    if waited < timedelta(days=remind_days):
        return ''
    key = _key(offer, since)
    if _claim(sr, f'{what}_reminder', key, now):
        _remind(sr, offer, what, _release_on(since, now))
        return 'reminded'
    reminded = DeadlineNotice.objects.get(service_request=sr, kind=f'{what}_reminder', key=key).sent_at
    # Whole days between the two, so a run that starts some seconds earlier than the last one is not a day late
    if waited < timedelta(days=release_days) or timezone.localdate(now) - timezone.localdate(reminded) < gap:
        return ''
    if not _claim(sr, f'{what}_end', key, now):
        return ''
    if what == VISIT:
        _ask_admin_about_visit(sr, offer)
        return 'admin'
    _release_silent(sr, offer, release_days)
    return 'released'


def run_deadlines(now=None):
    """Do what is due. Returns {'reminded': [...], 'released': [...], 'admin': [...], 'failed': [...]}, references of the
    requests. One request that fails does not stop the others."""
    now = now or timezone.now()
    done = {'reminded': [], 'released': [], 'admin': [], 'failed': []}
    early = now - timedelta(days=limits()[0])
    offers = (Offer.objects.filter(status=Offer.STATUS_ACCEPTED, responded_at__lte=early,
                                   service_request__status=ServiceRequest.STATUS_ASSIGNED)
              .order_by('responded_at', 'pk').values_list('pk', 'service_request__reference'))
    for pk, reference in list(offers):
        try:
            step = _step(pk, now)
        except Exception as error:                      # keep going, the command reports it
            done['failed'].append(f'{reference}: {error}')
            continue
        if step:
            done[step].append(reference)
    return done
