"""Accepted, but no quotation (specification v6, 11.3 item 4 / V7 rule 1): bookings/deadlines.py."""
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from dashboard.performance import performance_for
from notifications.models import Notification
from payments.models import Quotation
from payments.quotations import submit_service_quotation
from site_settings.forms import SiteSettingsForm
from site_settings.models import SiteSettings
from site_settings.values import current

from . import services
from .deadlines import QUOTE, VISIT, day_text, limits, quote_by, run_deadlines, waiting_since
from .models import Appointment, AppointmentEvent, DeadlineNotice, InspectionRequest, ServiceRequestAssignment as Offer
from .stages import NOBODY_LEFT, stage_of, timeline_of
from .test_job_limit import LimitBase

NOTHING = {'reminded': [], 'released': [], 'admin': [], 'failed': []}


class DeadlineBase(LimitBase):
    """anna accepted the request "days" ago."""

    def setUp(self):
        super().setUp()
        self.start = timezone.now()

        Offer.objects.filter(pk=self.offer.pk).update(responded_at=self.start)
        self.refresh()
        Notification.objects.all().delete()

    def after(self, days, **kw):
        return run_deadlines(self.start + timedelta(days=days, **kw))

    def did(self, **steps):
        return {**NOTHING, **{step: [self.sr.reference] for step in steps}}

    def titles(self, user):
        return list(Notification.objects.filter(recipient=user).order_by('pk').values_list('title', flat=True))


class NoQuotation(DeadlineBase):
    def test_nothing_before_the_reminder(self):
        self.assertEqual(self.after(1, hours=23), NOTHING)
        self.assertEqual(Notification.objects.count(), 0)

    def test_reminded_once(self):
        self.assertEqual(self.after(2), self.did(reminded=1))
        self.assertEqual(self.after(2), NOTHING)
        self.assertEqual(self.after(3), NOTHING)
        self.assertEqual(self.titles(self.anna), [f'Reminder: send your quotation for {self.sr.reference}'])
        self.assertIn(f'?job=r{self.sr.pk}', Notification.objects.get().url)
        self.assertEqual(self.titles(self.customer) + self.titles(self.admin), [])

    def test_released_and_everybody_is_told(self):
        self.after(2)
        self.assertEqual(self.after(4), self.did(released=1))
        self.assertEqual(self.after(5), NOTHING)
        self.refresh()
        self.assertEqual((self.offer.status, self.offer.end_reason, self.offer.ended_by_role, self.offer.ended_by),
                         (Offer.STATUS_ENDED, Offer.END_NO_QUOTATION, 'system', None))
        self.assertEqual(self.titles(self.customer), ['Choose another handyman'])
        self.assertEqual(self.titles(self.admin), [f'No quotation in time for {self.sr.reference}'])
        self.assertEqual(self.titles(self.anna)[-1], f'You are no longer on {self.sr.reference}')
        stage = stage_of(self.sr)
        self.assertEqual((stage.key, stage.short, stage.waiting_on), ('declined', 'No quotation in time', 'Customer'))
        self.assertIn('Anna sent no quotation in time', [e['text'] for e in timeline_of(self.sr)])

    def test_the_pages_after_it(self):
        self.after(2), self.after(4)
        page = self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk)
        self.assertContains(page, 'did not send a quotation in time')
        self.assertContains(page, 'data-cp-picker')
        self.assertContains(self.page(self.anna, 'dashboard:job_requests'), 'No quotation in time')
        self.assertNotContains(self.page(self.anna, 'dashboard:assigned_jobs'), self.sr.reference)
        self.assertContains(self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk), 'No quotation in time (automatic)')
        offer = services.change_handyman(self.sr, self.bruno)
        services.respond_to_assignment(offer, self.bruno, True)
        self.assertEqual(stage_of(self.sr).key, 'assigned')

    def test_nobody_left_after_it(self):
        HandymanProfile.objects.exclude(user=self.anna).update(status=HandymanProfile.STATUS_PENDING)
        self.after(2), self.after(4)
        self.assertEqual(self.titles(self.customer), ['No other handyman is available now'])
        self.assertEqual(stage_of(self.sr).short, NOBODY_LEFT)

    def test_it_counts_as_his_cancellation(self):
        def rate():
            return performance_for(self.anna, 'month')['withdrawals']
        before = rate()
        self.after(2), self.after(4)
        Offer.objects.filter(pk=self.offer.pk).update(ended_at=timezone.now())
        self.assertNotEqual(rate(), before)

    def test_the_server_was_down(self):
        self.assertEqual(self.after(10), self.did(reminded=1))           # one step, not two
        self.assertEqual(self.after(11), NOTHING)                        # he keeps the full time after the reminder
        self.assertEqual(self.after(12), self.did(released=1))

    def test_a_quotation_stops_it(self):
        self.after(2)
        self.quote()
        self.assertEqual(self.after(30), NOTHING)

    def test_changes_asked_and_returned_start_the_time_again(self):
        quote = self.quote()
        for status, field in ((Quotation.REVISION_REQUESTED, 'responded_at'), (Quotation.RETURNED, 'checked_at')):
            with self.subTest(status=status):
                Quotation.objects.filter(pk=quote.pk).update(status=status, **{field: self.start + timedelta(days=10)})
                self.refresh()
                self.assertEqual(waiting_since(self.sr, self.offer), (QUOTE, self.start + timedelta(days=10)))
        self.assertEqual(self.after(11), NOTHING)
        self.assertEqual(self.after(12), self.did(reminded=1))
        self.assertEqual(self.after(14), self.did(released=1))
        quote.refresh_from_db()
        self.assertEqual(quote.status, Quotation.CANCELLED)

    def test_not_while_the_customer_or_the_admin_has_to_act(self):
        quote = self.quote()
        for status in (Quotation.SENT, Quotation.HELD, Quotation.DECLINED, Quotation.ACCEPTED):
            with self.subTest(status=status):
                Quotation.objects.filter(pk=quote.pk).update(status=status)
                self.refresh()
                self.assertEqual(waiting_since(self.sr, self.offer), (None, None))

    def test_cancelled_between_two_runs(self):
        from . import cancellation
        self.after(2)
        cancellation.cancel_request(self.sr, self.customer, 'I do not need it any more', role='customer')
        self.assertEqual(self.after(4), NOTHING)

    def test_a_paid_job_goes_to_the_administrator(self):
        self.paid()
        offer = self.reassign(reason='no_show')
        services.respond_to_assignment(offer, self.bruno, True)
        Offer.objects.filter(pk=offer.pk).update(responded_at=self.start)
        Notification.objects.all().delete()
        self.after(2)
        self.assertEqual(self.titles(self.bruno), [f'Reminder: send your quotation for {self.sr.reference}'])
        self.assertEqual(self.after(4), self.did(released=1))
        self.assertEqual(self.titles(self.customer), ['We are finding you another handyman'])
        self.assertEqual(self.titles(self.admin), [f'{self.sr.reference} needs a new handyman'])
        self.assertEqual(stage_of(self.sr).waiting_on, 'Admin')

    def test_a_late_quotation_is_refused(self):
        self.after(2), self.after(4)
        with self.assertRaisesMessage(ValidationError, 'have not accepted'):
            submit_service_quotation(self.anna, self.sr, work_to_do='Replace the leaking kitchen tap', parts_or_areas='Sink',
                                     labour_amount='1000')

    def test_his_page_shows_the_last_day(self):
        self.assertTrue(quote_by(self.sr, self.offer))
        self.assertContains(self.page(self.anna, 'dashboard:assigned_jobs'), f'Send your quotation by {quote_by(self.sr, self.offer)}')
        self.quote()
        self.assertNotContains(self.page(self.anna, 'dashboard:assigned_jobs'), 'Send your quotation by')

    def test_the_last_day_is_never_in_the_past(self):
        """A request accepted long before this rule existed: two full days after its first reminder."""
        Offer.objects.filter(pk=self.offer.pk).update(responded_at=timezone.now() - timedelta(days=40))
        self.refresh()
        last = day_text(timezone.now() + timedelta(days=2))
        self.assertEqual(quote_by(self.sr, self.offer), last)
        run_deadlines()
        self.assertIn(last, Notification.objects.get(recipient=self.anna).message)
        self.assertEqual(quote_by(self.sr, self.offer), last)


class WithAnInspection(DeadlineBase):
    def ask(self, accept=None):
        ask = services.request_inspection(self.sr, self.anna, 'The pipe is behind the wall')
        if accept is not None:
            services.answer_inspection(ask, self.customer, accept)
        return ask

    def visit(self, status, day=0):
        return Appointment.objects.create(service_request=self.sr, handyman=self.anna, appointment_type='inspection',
                                          appointment_date=timezone.localdate() + timedelta(days=day), time_slot='morning', status=status)

    def test_not_while_the_customer_thinks_or_the_admin_schedules(self):
        self.ask()
        self.assertEqual(self.after(30), NOTHING)
        InspectionRequest.objects.update(status=InspectionRequest.ACCEPTED, responded_at=self.start)
        self.assertEqual(self.after(30), NOTHING)
        self.visit(Appointment.STATUS_PENDING)
        self.assertEqual(self.after(30), NOTHING)

    def test_the_time_starts_when_the_customer_declines_the_visit(self):
        self.ask(accept=False)
        InspectionRequest.objects.update(responded_at=self.start + timedelta(days=5))
        self.assertEqual(self.after(6), NOTHING)
        self.assertEqual(self.after(7), self.did(reminded=1))

    def test_the_time_starts_when_the_visit_is_done(self):
        self.ask(accept=True)
        visit = self.visit(Appointment.STATUS_COMPLETED)
        AppointmentEvent.objects.create(appointment=visit, event_type=AppointmentEvent.COMPLETED,
                                        created_at=self.start + timedelta(days=6))
        self.assertEqual(self.after(7), NOTHING)
        self.assertEqual(self.after(8), self.did(reminded=1))
        self.assertEqual(self.after(10), self.did(released=1))

    def test_a_visit_nobody_marked_goes_to_the_administrator(self):
        self.ask(accept=True)
        self.visit(Appointment.STATUS_CONFIRMED)
        self.refresh()
        self.assertEqual(waiting_since(self.sr, self.offer)[0], VISIT)
        self.assertEqual(self.after(4), self.did(reminded=1))
        self.assertIn('mark your visit', self.titles(self.anna)[-1])
        self.assertEqual(self.after(6), self.did(admin=1))
        self.assertEqual(self.after(9), NOTHING)
        self.refresh()
        self.assertEqual(self.offer.status, Offer.STATUS_ACCEPTED)       # he keeps the request: the fee was paid
        self.assertIn(f'Inspection not marked as done: {self.sr.reference}', self.titles(self.admin))


    def test_the_visit_of_a_handyman_who_left(self):
        from . import cancellation
        self.ask(accept=True)
        self.visit(Appointment.STATUS_CONFIRMED, day=-1)
        cancellation.withdraw(self.offer, self.anna, 'I am ill this week')
        self.refresh()
        services.respond_to_assignment(services.change_handyman(self.sr, self.bruno), self.bruno, True)
        Offer.objects.filter(handyman=self.bruno).update(responded_at=self.start)
        Notification.objects.all().delete()
        self.assertEqual(self.after(2), self.did(reminded=1))
        self.assertEqual((len(self.titles(self.anna)), self.titles(self.bruno)), (1, []))
        self.assertEqual(self.after(4), self.did(admin=1))


class SettingsAndCommand(DeadlineBase):
    def form(self, **data):
        return SiteSettingsForm(data, instance=SiteSettings(pk=1))

    def test_the_numbers_come_from_the_settings(self):
        self.assertEqual(limits(), (2, 4))
        self.assertTrue(self.form(quote_remind_days=1, quote_release_days=3).is_valid())
        SiteSettings.objects.update_or_create(pk=1, defaults={'quote_remind_days': 1, 'quote_release_days': 3})
        self.assertEqual(limits(), (1, 3))
        self.assertEqual(self.after(1), self.did(reminded=1))
        self.assertEqual(self.after(3), self.did(released=1))

    def test_wrong_numbers(self):
        for data in ({'quote_remind_days': 0}, {'quote_release_days': 0}, {'quote_remind_days': 5}, {'quote_release_days': 2},
                     {'quote_remind_days': 3, 'quote_release_days': 3}):
            with self.subTest(data=data):
                form = self.form(**data)
                self.assertFalse(form.is_valid())
                self.assertEqual(form.tab_with_error(), 'limits')

    def test_the_tab(self):
        page = self.page(self.admin, 'site_settings:settings')
        self.assertContains(page, 'id="tab-limits"')
        self.assertContains(page, 'name="quote_release_days"')
        self.client.post(reverse('site_settings:settings'), {'tab': 'limits', 'quote_remind_days': '3', 'quote_release_days': '6'})
        self.assertEqual((current().quote_remind_days, current().quote_release_days), (3, 6))

    def test_the_command_is_in_the_daily_run(self):
        Offer.objects.filter(pk=self.offer.pk).update(responded_at=timezone.now() - timedelta(days=3))
        out = StringIO()
        call_command('run_daily_tasks', stdout=out, stderr=StringIO())
        self.assertIn(f'{self.sr.reference}: the handyman was reminded.', out.getvalue())
        self.assertEqual(DeadlineNotice.objects.count(), 1)

    def test_one_failure_does_not_stop_the_others(self):
        other = self.offer_to(self.bruno)
        services.respond_to_assignment(other, self.bruno, True)
        Offer.objects.all().update(responded_at=timezone.now() - timedelta(days=3))
        real = services.ServiceRequest.objects.get(pk=other.service_request_id)

        def broken(sr, offer, *args):
            if sr.pk == self.sr.pk:
                raise RuntimeError('broken')
        out = StringIO()
        with mock.patch('bookings.deadlines._remind', side_effect=broken), self.assertRaises(CommandError):
            call_command('run_deadlines', stdout=out, stderr=StringIO())
        self.assertIn(real.reference, out.getvalue())
        self.assertEqual(DeadlineNotice.objects.count(), 1)              # the failed one is tried again next time
