from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from notifications.models import Notification

from .models import ServiceRequest, ServiceRequestAssignment
from .services import can_choose_another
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
        self.assertEqual(reminded, [])
        self.assertEqual([sr.pk for sr in returned], [self.sr.pk])
        self.assertEqual(self.titles(self.customer), [EXPIRED_CUSTOMER_TITLE])
        self.assertIn(EXPIRED_ADMIN_TITLE, self.titles(self.admin))
        note = Notification.objects.get(recipient=self.customer)
        self.assertTrue(note.url.endswith('#choose'))
        self.assertEqual(self.run_it(), ([], []))
        self.assertEqual(Notification.objects.filter(recipient=self.customer).count(), 1)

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
        self.run_it()
        self.assertEqual(self.titles(self.handyman), [])

    def test_command_and_daily_runner(self):
        self.age(13)
        out = StringIO()
        call_command('send_unanswered_reminders', stdout=out)
        self.assertIn('1 reminder(s)', out.getvalue())
        out = StringIO()
        call_command('run_daily_tasks', stdout=out, stderr=StringIO())
        self.assertIn('--- send_unanswered_reminders', out.getvalue())
        self.assertEqual(Notification.objects.filter(title=REMINDER_TITLE).count(), 1)
