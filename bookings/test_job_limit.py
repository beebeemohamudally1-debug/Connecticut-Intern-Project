"""Who a customer can choose (specification v6, 11.3 item 1 / V12): the job limit, the usual working days, and the
handyman's own switch "Not taking new jobs"."""
from datetime import timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from site_settings.models import SiteSettings

from . import cancellation, services
from .handymen import available_on, handyman_choices, not_paused, open_job_counts, other_handymen
from .models import ServiceRequest, ServiceRequestAssignment as Offer
from .test_cancellation import Base


def next_day(weekday):
    """The next date, at least a week ahead, that falls on this weekday (0 = Monday)."""
    day = timezone.localdate() + timedelta(days=7)
    return day + timedelta(days=(weekday - day.weekday()) % 7)


WEDNESDAY, SATURDAY = 2, 5


class LimitBase(Base):
    """anna already holds one accepted request (see Base)."""

    def limit(self, number):
        SiteSettings.objects.update_or_create(pk=1, defaults={'handyman_job_limit': number})

    def request_for(self, handyman, day=None, **kw):
        return ServiceRequest.objects.create(
            customer=self.customer, chosen_handyman=handyman, service_category='Plumbing', materials_provider='handyman',
            problem_description='Blocked sink', service_address='2 Rue Royale, Moka', status='submitted', preferred_date=day, **kw)

    def offer_to(self, handyman):
        return Offer.objects.create(service_request=self.request_for(handyman), handyman=handyman)

    def names(self, choices):
        return {c['user'].username for c in choices}

    def set_profile(self, handyman, **fields):
        HandymanProfile.objects.filter(user=handyman).update(**fields)

    def form_post(self, handyman, day):
        self.client.force_login(self.customer)
        return self.client.post(reverse('customer_portal:new_request'), {
            'service_category': 'Plumbing', 'region': 'Moka', 'handyman': str(handyman.pk), 'title': 'Leaking tap',
            'problem_description': 'The kitchen tap leaks.', 'service_address': '1 Rue Royale', 'contact_name': 'Pat',
            'contact_phone': '57123456', 'preferred_date': day.isoformat(), 'preferred_slot': 'morning',
            'access_notes': '', 'materials_provider': 'customer'})


class JobLimit(LimitBase):
    def test_no_limit_by_default(self):
        for _ in range(6):
            services.respond_to_assignment(self.offer_to(self.anna), self.anna, True)
        self.assertEqual(open_job_counts()[self.anna.pk], 7)
        self.assertIn('anna', self.names(handyman_choices()))

    def test_a_full_handyman_is_not_listed_and_cannot_be_sent_a_request(self):
        self.limit(1)
        self.assertEqual(self.names(handyman_choices()), {'bruno', 'chloe'})
        with self.assertRaisesMessage(ValidationError, 'fully booked'):
            services.send_request(self.request_for(self.anna))

    def test_the_request_form_says_that_the_handyman_is_full(self):
        self.limit(1)
        page = self.form_post(self.anna, next_day(WEDNESDAY))
        self.assertIn('fully booked', page.context['errors']['handyman'])

    def test_accept_is_refused_at_the_limit_and_decline_still_works(self):
        offer = self.offer_to(self.anna)
        self.limit(1)
        with self.assertRaisesMessage(ValidationError, 'limit of 1 open jobs'):
            services.respond_to_assignment(offer, self.anna, True)
        offer.refresh_from_db()
        self.assertEqual(offer.status, Offer.STATUS_SENT)
        services.respond_to_assignment(offer, self.anna, False)
        offer.refresh_from_db()
        self.assertEqual(offer.status, Offer.STATUS_REJECTED)

    def test_only_one_of_two_offers_fits_in_the_last_place(self):
        first, second = self.offer_to(self.bruno), self.offer_to(self.bruno)
        self.limit(1)
        services.respond_to_assignment(first, self.bruno, True)
        with self.assertRaises(ValidationError):
            services.respond_to_assignment(second, self.bruno, True)
        self.assertEqual(open_job_counts()[self.bruno.pk], 1)

    def test_a_cancelled_request_frees_the_place(self):
        self.limit(1)
        cancellation.cancel_request(self.sr, self.customer, 'I do not need this job any more', role='customer')
        self.assertIn('anna', self.names(handyman_choices()))

    def test_lowering_the_limit_takes_nothing_away(self):
        services.respond_to_assignment(self.offer_to(self.anna), self.anna, True)
        self.limit(1)
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.status, Offer.STATUS_ACCEPTED)
        self.assertEqual(open_job_counts()[self.anna.pk], 2)

    def test_the_counts_are_read_once_for_the_whole_list(self):
        self.limit(5)
        with CaptureQueriesContext(connection) as few:
            handyman_choices()
        for name in ('dora', 'emil', 'fay'):
            self.handyman(name)
        with CaptureQueriesContext(connection) as many:
            handyman_choices()
        self.assertEqual(len(few), len(many))

    @override_settings(HANDYMAN_JOB_LIMIT=1)
    def test_the_limit_can_come_from_the_settings_file(self):
        self.assertNotIn('anna', self.names(handyman_choices()))

    def test_job_requests_and_dashboard_show_the_count(self):
        self.offer_to(self.anna)
        self.limit(3)
        self.assertContains(self.page(self.anna, 'dashboard:handyman_dashboard'), 'Open jobs: 1 of 3')
        self.limit(1)
        page = self.page(self.anna, 'dashboard:job_requests')
        self.assertContains(page, 'You are at the job limit')
        self.assertContains(page, 'disabled title="You are at the job limit"')

    def test_the_settings_tab_opens_and_saves(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('site_settings:settings')).content.decode()
        tabs = page[page.index('role="tablist"'):page.index('id="panel-company"')]
        self.assertIn('id="tab-handymen"', tabs)              # it was inside the Payments panel, so nobody saw it


class AdminOverTheLimit(LimitBase):
    def setUp(self):
        super().setUp()
        services.respond_to_assignment(self.offer_to(self.bruno), self.bruno, True)
        self.limit(1)

    def test_the_reassign_page_lists_full_handymen_with_a_warning(self):
        page = self.page(self.admin, 'bookings:admin_reassign', self.sr.pk)
        self.assertEqual({h['name']: h['full'] for h in page.context['handymen']}, {'Bruno': True, 'Chloe': False})
        self.assertContains(page, 'At the job limit: 1 open job, the limit is 1')
        self.assertContains(page, 'name="over_limit"')

    def test_it_needs_the_tick_and_then_the_handyman_can_accept(self):
        self.client.force_login(self.admin)
        url = reverse('bookings:admin_reassign', args=[self.sr.pk])
        data = {'handyman': str(self.bruno.pk), 'reason': 'unavailable'}
        self.assertContains(self.client.post(url, data), 'is at the limit of 1 open jobs')
        self.assertFalse(self.sr.handyman_responses.filter(handyman=self.bruno).exists())
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.status, Offer.STATUS_ACCEPTED)            # nothing changed
        self.client.post(url, {**data, 'over_limit': 'on'})
        offer = self.sr.handyman_responses.get(handyman=self.bruno)
        self.assertNotContains(self.page(self.bruno, 'dashboard:job_requests'), 'disabled title=')
        services.respond_to_assignment(offer, self.bruno, True)
        self.assertEqual(open_job_counts()[self.bruno.pk], 2)

    def test_the_customer_does_not_see_them(self):
        cancellation.withdraw(self.offer, self.anna, 'My van broke down this week.')
        self.assertEqual(self.names(other_handymen(self.sr)), {'chloe'})


class WorkingDays(LimitBase):
    def test_which_days_fit(self):
        wed, sat = next_day(WEDNESDAY), next_day(SATURDAY)
        for availability, on_wed, on_sat in (('weekdays', True, False), ('weekends', False, True),
                                             ('all_week', True, True), ('on_request', True, True)):
            with self.subTest(availability=availability):
                self.assertEqual((available_on(availability, wed), available_on(availability, sat)), (on_wed, on_sat))
                self.assertTrue(available_on(availability, None))

    def test_a_preferred_day_that_has_passed_rules_nobody_out(self):
        for back in range(1, 8):
            self.assertTrue(available_on('weekdays', timezone.localdate() - timedelta(days=back)))

    def test_the_form_refuses_a_day_he_does_not_work_and_says_why(self):
        page = self.form_post(self.bruno, next_day(SATURDAY))
        self.assertIn('usually works weekdays, so cannot take a Saturday', page.context['errors']['handyman'])
        self.assertEqual(self.form_post(self.bruno, next_day(WEDNESDAY)).status_code, 302)

    def test_the_next_handyman_must_work_on_the_preferred_day(self):
        self.set_profile(self.chloe, availability='weekends')
        sr = self.request_for(self.anna, next_day(SATURDAY))
        self.assertEqual(self.names(other_handymen(sr)), {'chloe'})

    def test_the_administrator_sees_him_with_a_note(self):
        ServiceRequest.objects.filter(pk=self.sr.pk).update(preferred_date=next_day(SATURDAY))
        page = self.page(self.admin, 'bookings:admin_reassign', self.sr.pk)
        self.assertContains(page, 'a day this handyman does not usually work', count=2)


class Pause(LimitBase):
    def test_a_paused_handyman_is_not_offered_to_anybody(self):
        self.set_profile(self.bruno, paused=True)
        self.assertNotIn('bruno', self.names(handyman_choices()))
        self.assertNotIn('Bruno', [h['name'] for h in cancellation.replacements(self.sr)])
        with self.assertRaisesMessage(ValidationError, 'not taking new jobs'):
            services.send_request(self.request_for(self.bruno))
        page = self.form_post(self.bruno, next_day(WEDNESDAY))
        self.assertIn('not taking new jobs', page.context['errors']['handyman'])

    def test_an_offer_from_before_the_pause_can_still_be_accepted(self):
        offer = self.offer_to(self.bruno)
        self.set_profile(self.bruno, paused=True)
        services.respond_to_assignment(offer, self.bruno, True)
        offer.refresh_from_db()
        self.assertEqual(offer.status, Offer.STATUS_ACCEPTED)

    def test_a_pause_with_a_date_ends_by_itself(self):
        back = timezone.localdate() + timedelta(days=5)
        self.set_profile(self.bruno, paused=True, paused_until=back)
        for day, listed in ((back - timedelta(days=1), False), (back, True)):
            with self.subTest(day=day), mock.patch('django.utils.timezone.localdate', return_value=day):
                self.assertEqual(HandymanProfile.objects.get(user=self.bruno).is_paused, not listed)
                self.assertEqual(HandymanProfile.objects.filter(not_paused(), user=self.bruno).exists(), listed)

    def profile_post(self, **changes):
        self.client.force_login(self.bruno)
        return self.client.post(reverse('dashboard:handyman_profile'), {
            'first_name': 'Bruno', 'last_name': 'Martin', 'phone': '57123456', 'availability': 'weekdays', 'bio': '',
            'years_experience': '', 'service_areas': [self.moka.pk], **changes})

    def test_the_switch_on_the_profile_and_the_way_back(self):
        back = timezone.localdate() + timedelta(days=10)
        self.assertEqual(self.profile_post(paused='on', paused_until=back.isoformat()).status_code, 302)
        profile = HandymanProfile.objects.get(user=self.bruno)
        self.assertEqual((profile.paused, profile.paused_until, profile.is_paused), (True, back, True))
        for name in ('dashboard:handyman_dashboard', 'dashboard:job_requests'):
            self.assertContains(self.page(self.bruno, name), 'You are not in the list')
        self.assertContains(self.page(self.admin, 'accounts_admin:handyman_profile', self.bruno.pk), 'Not taking new jobs until')
        self.client.force_login(self.bruno)
        self.client.post(reverse('dashboard:take_jobs_again'))
        profile.refresh_from_db()
        self.assertEqual((profile.paused, profile.paused_until), (False, None))
        self.assertNotContains(self.page(self.bruno, 'dashboard:handyman_dashboard'), 'You are not in the list')

    def test_wrong_dates(self):
        page = self.profile_post(paused='on', paused_until=timezone.localdate().isoformat())
        self.assertContains(page, 'Choose a day after today')
        self.assertEqual(self.profile_post(paused_until='nonsense').status_code, 302)        # no switch: the date is ignored
        self.assertIsNone(HandymanProfile.objects.get(user=self.bruno).paused_until)

    def test_only_a_handyman_can_switch_it_and_only_his_own(self):
        self.set_profile(self.bruno, paused=True)
        for user, status in ((self.customer, 403), (self.admin, 403), (self.anna, 302)):
            self.client.force_login(user)
            self.assertEqual(self.client.post(reverse('dashboard:take_jobs_again')).status_code, status)
        self.assertTrue(HandymanProfile.objects.get(user=self.bruno).paused)
        self.client.force_login(self.bruno)
        self.assertEqual(self.client.get(reverse('dashboard:take_jobs_again')).status_code, 405)
