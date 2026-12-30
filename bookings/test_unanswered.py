from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from unittest import mock

from notifications.models import Notification

from .models import ServiceRequest, ServiceRequestAssignment
from .services import can_choose_another
from .stages import DECLINED, SUBMITTED, stage_of
from .unanswered import (EXPIRED_ADMIN_TITLE, EXPIRED_CUSTOMER_TITLE, REMINDER_TITLE, send_unanswered_reminders)

User = get_user_model()


class UnansweredRequestTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username='uc', email='uc@e.com', password='x12345678', role='customer')
        self.handyman = User.objects.create_user(username='uh', email='uh@e.com', password='x12345678', role='handyman')
        self.admin = User.objects.create_user(username='ua', email='ua@e.com', password='x12345678', role='admin',
                                              is_staff=True)
        self.sr = ServiceRequest.objects.create(customer=self.customer, problem_description='Leak',
                                                status=ServiceRequest.STATUS_ASSIGNED)
        self.offer = ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=self.handyman)
        self.sent = timezone.now()

    def age(self, hours, offer=None):
        offer = offer or self.offer
        ServiceRequestAssignment.objects.filter(pk=offer.pk).update(sent_at=self.sent - timedelta(hours=hours))

    def titles(self, user):
        return list(Notification.objects.filter(recipient=user).values_list('title', flat=True))

    def run_it(self):
        return send_unanswered_reminders(now=self.sent)

    def test_nothing_before_the_reminder_hours(self):
        self.age(11)
        self.assertEqual(self.run_it(), ([], []))
        self.assertEqual(Notification.objects.count(), 0)

    def test_handyman_is_reminded_once(self):
        self.age(13)
        reminded, returned = self.run_it()
        self.assertEqual([sr.pk for sr in reminded], [self.sr.pk])
        self.assertEqual(returned, [])
        self.assertEqual(self.titles(self.handyman), [REMINDER_TITLE])
        self.assertEqual(self.titles(self.customer), [])
        self.assertEqual(self.run_it(), ([], []))
        self.assertEqual(Notification.objects.count(), 1)

    def test_after_the_response_hours_customer_and_admin_are_told_once(self):
        self.age(25)
        reminded, returned = self.run_it()
        self.assertEqual([sr.pk for sr in reminded], [self.sr.pk])     # a once-a-day run still reminds him, once
        self.assertEqual([sr.pk for sr in returned], [self.sr.pk])
        self.assertEqual(self.titles(self.handyman), [REMINDER_TITLE])
        self.assertEqual(self.titles(self.customer), [EXPIRED_CUSTOMER_TITLE])
        self.assertIn(EXPIRED_ADMIN_TITLE, self.titles(self.admin))
        note = Notification.objects.get(recipient=self.customer)
        self.assertTrue(note.url.endswith('#choose'))
        self.assertEqual(self.run_it(), ([], []))
        self.assertEqual(Notification.objects.filter(recipient=self.customer).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.handyman).count(), 1)

    def test_reminder_then_expiry_on_later_days(self):
        self.age(13)
        self.run_it()
        self.age(30)
        reminded, returned = self.run_it()
        self.assertEqual(len(returned), 1)
        self.assertEqual(self.titles(self.handyman), [REMINDER_TITLE])

    def test_customer_can_choose_another_after_expiry_and_offer_is_not_withdrawn(self):
        self.age(25)
        self.run_it()
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.status, ServiceRequestAssignment.STATUS_SENT)
        self.assertTrue(can_choose_another(self.sr))

    def test_answered_offers_are_left_alone(self):
        for status in ('accepted', 'rejected', 'withdrawn'):
            with self.subTest(status=status):
                ServiceRequestAssignment.objects.filter(pk=self.offer.pk).update(status=status)
                self.age(48)
                self.assertEqual(self.run_it(), ([], []))
        self.assertEqual(Notification.objects.count(), 0)

    def test_closed_requests_are_skipped(self):
        self.age(48)
        for status in ('cancelled', 'completed', 'booked'):
            with self.subTest(status=status):
                ServiceRequest.objects.filter(pk=self.sr.pk).update(status=status)
                self.assertEqual(self.run_it(), ([], []))

    def test_only_the_newest_offer_counts(self):
        other = User.objects.create_user(username='uh2', email='uh2@e.com', password='x12345678', role='handyman')
        self.age(48)
        ServiceRequestAssignment.objects.filter(pk=self.offer.pk).update(status='withdrawn')
        second = ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=other)
        self.age(13, second)
        reminded, returned = self.run_it()
        self.assertEqual(len(reminded), 1)
        self.assertEqual(self.titles(other), [REMINDER_TITLE])
        self.assertEqual(self.titles(self.handyman), [])

    def test_a_new_offer_is_reminded_again(self):
        self.age(13)
        self.run_it()
        other = User.objects.create_user(username='uh3', email='uh3@e.com', password='x12345678', role='handyman')
        ServiceRequestAssignment.objects.filter(pk=self.offer.pk).update(status='withdrawn')
        second = ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=other)
        self.age(13, second)
        self.assertEqual(len(self.run_it()[0]), 1)

    @override_settings(UNANSWERED_REMINDER_HOURS=2, HANDYMAN_RESPONSE_HOURS=4)
    def test_hours_are_settings(self):
        self.age(3)
        self.assertEqual(len(self.run_it()[0]), 1)
        self.age(5)
        self.assertEqual(len(self.run_it()[1]), 1)

    @override_settings(UNANSWERED_REMINDER_HOURS='soon')
    def test_a_bad_setting_falls_back_to_the_default(self):
        self.age(13)
        self.assertEqual(len(self.run_it()[0]), 1)

    def test_inactive_handyman_is_not_notified_and_does_not_break(self):
        User.objects.filter(pk=self.handyman.pk).update(is_active=False)
        self.age(13)
        reminded, _ = self.run_it()
        self.assertEqual(self.titles(self.handyman), [])
        self.assertEqual(reminded, [])                      # nothing was sent, so nothing is counted
        out = StringIO()
        call_command('send_unanswered_reminders', stdout=out)
        self.assertIn('0 reminder(s)', out.getvalue())

    def test_a_reference_that_starts_the_same_is_not_mistaken_for_it(self):
        self.age(13)
        other = ServiceRequest.objects.create(customer=self.customer, problem_description='Other',
                                              status=ServiceRequest.STATUS_ASSIGNED)
        ServiceRequest.objects.filter(pk=other.pk).update(reference=self.sr.reference + '7')
        for title, who in ((REMINDER_TITLE, self.handyman), (EXPIRED_CUSTOMER_TITLE, self.customer),
                           (EXPIRED_ADMIN_TITLE, self.admin)):
            Notification.objects.create(recipient=who, notification_type='service_request', title=title,
                                        message=f'{self.sr.reference}7 was sent to you.')
        self.assertEqual(len(self.run_it()[0]), 1)           # SR-xxx7's notice does not hide SR-xxx's reminder
        self.age(25)
        self.assertEqual(len(self.run_it()[1]), 1)
        self.assertEqual(Notification.objects.filter(title=EXPIRED_CUSTOMER_TITLE, message__startswith=self.sr.reference + ' ').count(), 1)

    def test_wording_when_another_handyman_can_be_chosen(self):
        self.age(25)
        with mock.patch('bookings.unanswered.other_handymen', return_value=[{'id': '9'}]):
            self.run_it()
        self.assertIn('You can choose another handyman',
                      Notification.objects.get(recipient=self.customer, title=EXPIRED_CUSTOMER_TITLE).message)
        self.assertIn('told to choose another',
                      Notification.objects.get(title=EXPIRED_ADMIN_TITLE).message)

    def test_wording_when_no_other_handyman_exists(self):
        self.age(25)
        with mock.patch('bookings.unanswered.other_handymen', return_value=[]):
            self.run_it()
        message = Notification.objects.get(recipient=self.customer, title=EXPIRED_CUSTOMER_TITLE).message
        self.assertNotIn('choose another handyman', message)
        self.assertIn('no other handyman is available', message)
        self.assertNotIn('will help you', message)
        admin_message = Notification.objects.get(title=EXPIRED_ADMIN_TITLE).message
        self.assertIn('use Decline Request', admin_message)
        self.assertNotIn('reassign', admin_message)
        # the handyman's late reminder says what the customer was told
        reminder = Notification.objects.get(recipient=self.handyman, title=REMINDER_TITLE).message
        self.assertIn('no other handyman is available', reminder)
        self.assertNotIn('choose another handyman', reminder)

    def test_late_reminder_when_another_handyman_can_be_chosen(self):
        self.age(25)
        with mock.patch('bookings.unanswered.other_handymen', return_value=[{'id': '9'}]):
            self.run_it()
        reminder = Notification.objects.get(recipient=self.handyman, title=REMINDER_TITLE).message
        self.assertIn('can choose another handyman', reminder)

    def test_admin_page_matches_when_nobody_else_can_be_offered(self):
        from django.urls import reverse
        self.age(25)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('bookings:admin_request_detail', args=[self.sr.pk]))
        self.assertContains(page, 'No other eligible handyman exists')
        self.assertContains(page, 'decline the request')
        self.assertNotContains(page, 'the customer can choose another')
        self.assertContains(page, 'Decline Request')
        history = self.client.get(reverse('bookings:admin_requests'))
        self.assertContains(history, 'Waiting on handyman')
        self.assertNotContains(history, 'Waiting on customer')
        with mock.patch('bookings.handymen.other_handymen', return_value=[{'id': '9'}]):
            page = self.client.get(reverse('bookings:admin_request_detail', args=[self.sr.pk]))
        self.assertContains(page, 'told they can choose another handyman')
        self.assertNotContains(page, 'No other eligible handyman exists')

    def test_stage_after_the_expiry_is_back_with_the_customer(self):
        with mock.patch('bookings.handymen.other_handymen', return_value=[{'id': '9'}]):
            self.assertEqual(stage_of(self.sr).key, SUBMITTED)
            self.age(23)
            self.assertEqual(stage_of(ServiceRequest.objects.get(pk=self.sr.pk)).key, SUBMITTED)
            self.age(25)
            stage = stage_of(ServiceRequest.objects.get(pk=self.sr.pk))
        self.assertEqual(stage.key, DECLINED)
        self.assertEqual(stage.waiting_on, 'Customer')
        self.assertEqual(stage.short, 'Handyman not answered')
        self.assertIn('did not answer', stage.label)
        self.assertFalse(stage.no_other)

    def test_stage_waits_on_the_handyman_when_nobody_else_can_be_offered(self):
        self.age(25)
        stage = stage_of(ServiceRequest.objects.get(pk=self.sr.pk))
        self.assertEqual((stage.key, stage.waiting_on, stage.no_other), (DECLINED, 'Handyman', True))
        self.assertEqual(stage.short, 'Handyman not answered')
        self.assertNotIn('can choose another', stage.note)

    def test_customer_page_offers_no_choice_when_nobody_else_is_available(self):
        from django.urls import reverse
        self.age(25)
        self.client.force_login(self.customer)
        url = reverse('customer_portal:request_submitted', args=[self.sr.pk])
        page = self.client.get(url)
        self.assertContains(page, 'No other handyman is available for this request yet')
        self.assertNotContains(page, 'choose another handyman below')
        self.assertNotContains(page, 'data-cp-picker')
        self.assertContains(page, 'Tell me when one is available')
        self.assertFalse(page.context['can_choose'])
        listing = self.client.get(reverse('customer_portal:requests'))
        self.assertNotContains(listing, 'Choose another handyman')

    def test_customer_page_still_offers_the_choice_when_someone_else_exists(self):
        from django.urls import reverse
        self.age(25)
        self.client.force_login(self.customer)
        with mock.patch('customer_portal.views.other_handymen', return_value=[]), \
                mock.patch('bookings.unanswered.other_handymen', return_value=[{'id': '9'}]):
            page = self.client.get(reverse('customer_portal:request_submitted', args=[self.sr.pk]))
        self.assertContains(page, 'choose another handyman below')
        self.assertTrue(page.context['can_choose'])

    def test_a_declined_request_still_reads_declined(self):
        ServiceRequestAssignment.objects.filter(pk=self.offer.pk).update(status='rejected')
        with mock.patch('bookings.handymen.other_handymen', return_value=[{'id': '9'}]):
            stage = stage_of(ServiceRequest.objects.get(pk=self.sr.pk))
        self.assertEqual((stage.key, stage.short), (DECLINED, 'Handyman declined'))

    def test_the_customer_and_admin_pages_show_the_new_stage(self):
        self.age(25)
        self.client.force_login(self.customer)
        from django.urls import reverse
        page = self.client.get(reverse('customer_portal:request_submitted', args=[self.sr.pk]))
        self.assertContains(page, 'Handyman not answered')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('bookings:admin_request_detail', args=[self.sr.pk])),
                            'Handyman not answered')

    def test_command_and_daily_runner(self):
        self.age(13)
        out = StringIO()
        call_command('send_unanswered_reminders', stdout=out)
        self.assertIn('1 reminder(s)', out.getvalue())
        out = StringIO()
        call_command('run_daily_tasks', stdout=out, stderr=StringIO())
        self.assertIn('--- send_unanswered_reminders', out.getvalue())
        self.assertEqual(Notification.objects.filter(title=REMINDER_TITLE).count(), 1)
