"""The grace period: 7 days after the paid period in which a handyman can go on working."""
from datetime import timedelta

from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bookings.handymen import forward_block, handyman_choices
from bookings.models import ServiceRequest, ServiceRequestAssignment
from notifications.models import Notification

from .subscriptions import (HandymanSubscription, add_months, has_active_subscription, run_daily,
                            subscribed_handymen, subscribers_per_plan)
from .test_invoicing import make_user
from .test_subscriptions import make_handyman

ONE = timedelta(days=1)


class GraceBase(TestCase):
    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.handyman = make_handyman('kevin', 'kevin@example.com')
        self.sub = HandymanSubscription.for_handyman(self.handyman)
        self.today = timezone.localdate()

    def ended(self, days_ago, **more):
        """The paid period ended this many days ago (0 = today is the last paid day)."""
        HandymanSubscription.objects.filter(pk=self.sub.pk).update(expires_on=self.today - days_ago * ONE, **more)
        self.sub.refresh_from_db()
        return self.sub

    def pay(self, invoice):
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=self.today,
                               method='bank_transfer', reference='TRF', received=True, clear=True)
        self.sub.refresh_from_db()


class AccessTests(GraceBase):
    def check(self, works):
        """Every place that decides "may this handyman work" gives the same answer."""
        self.assertEqual(self.sub.is_active, works)
        self.assertEqual(has_active_subscription(self.handyman), works)
        self.assertEqual(self.handyman in subscribed_handymen(), works)
        self.assertEqual(forward_block(self.handyman) == '', works)
        self.assertEqual([c['user'] for c in handyman_choices()] == [self.handyman], works)
        self.assertEqual(subscribers_per_plan(), {'monthly': 1} if works else {})

    def test_every_day_around_the_end(self):
        for days_ago, state, works in ((-1, 'active', True), (0, 'active', True), (1, 'grace', True), (7, 'grace', True),
                                       (8, 'lapsed', False)):
            with self.subTest(days_ago=days_ago):
                self.ended(days_ago)
                self.assertEqual(self.sub.state, state)
                self.check(works)

    def test_no_grace_after_cancelling_or_without_ever_paying(self):
        self.ended(1, auto_renew=False, cancelled_at=timezone.now())
        self.assertEqual(self.sub.state, 'cancelled')
        self.check(False)
        HandymanSubscription.objects.filter(pk=self.sub.pk).update(expires_on=None, auto_renew=True, cancelled_at=None)
        self.sub.refresh_from_db()
        self.check(False)

    def test_subscribing_again_after_a_cancelled_period_gives_no_free_days(self):
        self.ended(2, auto_renew=False, cancelled_at=timezone.now())
        invoice = self.sub.subscribe('monthly', by=self.handyman)
        self.assertEqual(self.sub.state, 'awaiting')
        self.check(False)
        self.pay(invoice)
        self.assertEqual(self.sub.expires_on, add_months(self.today, 1) - ONE)      # from today: nothing was used
        self.ended(1)
        self.check(True)                                                            # the next time there is grace again

    def test_cancelling_inside_the_grace_period_ends_it(self):
        self.ended(2)
        self.sub.cancel(by=self.handyman)
        self.check(False)

    @override_settings(SUBSCRIPTION_GRACE_DAYS=0)
    def test_it_can_be_switched_off(self):
        self.ended(0)
        self.check(True)
        self.ended(1)
        self.assertEqual(self.sub.state, 'lapsed')
        self.check(False)

    @override_settings(SUBSCRIPTION_GRACE_DAYS=3)
    def test_the_length_comes_from_the_setting(self):
        self.ended(3)
        self.check(True)
        self.ended(4)
        self.check(False)


class PayingTests(GraceBase):
    def test_paying_in_grace_continues_from_the_old_end_date(self):
        self.ended(5)
        old_end = self.sub.expires_on
        invoice = self.sub.issue_invoice()
        self.assertEqual(invoice.due_date, self.today + 2 * ONE)                    # the last day of grace
        self.pay(invoice)
        self.assertEqual(self.sub.expires_on, add_months(old_end + ONE, 1) - ONE)
        invoice.refresh_from_db()
        self.assertEqual(invoice.period_start, old_end + ONE)

    def test_paying_after_grace_starts_today(self):
        self.ended(8)
        self.pay(self.sub.issue_invoice())
        self.assertEqual(self.sub.expires_on, add_months(self.today, 1) - ONE)

    def test_a_free_extension_counts_from_today(self):
        self.ended(3)
        self.sub.admin_extend(self.admin, 10)
        self.assertEqual(self.sub.expires_on, self.today + 9 * ONE)


class MessageTests(GraceBase):
    def subjects(self):
        return list(Notification.objects.filter(recipient=self.handyman).exclude(title__startswith='Subscription invoice')
                    .order_by('pk').values_list('title', flat=True))

    def test_each_message_once_also_when_days_were_missed(self):
        self.ended(1)
        for day in (2, 3, 6, 6, 7, 8):                                              # days after the end: 3, 4, 7, 7, 8, 9
            run_daily(today=self.today + day * ONE)
        self.assertEqual(self.subjects(), ['Your HandyConnect subscription needs a payment',
                                           'Last day to renew your HandyConnect subscription',
                                           'Your HandyConnect subscription has lapsed'])
        text = self.sub.reminders.get(kind__startswith='grace:').message
        self.assertIn(f'until {self.today + 6 * ONE:%d/%m/%Y}', text)

    def test_the_reminder_before_the_end_names_the_last_day(self):
        self.ended(-3)
        run_daily()
        self.assertIn(f'you have until {self.today + 10 * ONE:%d/%m/%Y}', self.sub.reminders.get(kind__startswith='expiring:3').message)

    @override_settings(SUBSCRIPTION_GRACE_DAYS=0)
    def test_without_grace_the_text_says_hidden_after_the_end(self):
        self.ended(-3)
        run_daily()
        self.assertIn('After that you are hidden', self.sub.reminders.get(kind__startswith='expiring:3').message)


class PageTests(GraceBase):
    def test_banner_in_grace_on_the_last_day_and_after(self):
        self.client.force_login(self.handyman)
        page = reverse('payments:my_earnings')
        self.ended(2)
        self.assertContains(self.client.get(page), f'You can take new requests until {self.today + 5 * ONE:%d/%m/%Y}.')
        self.ended(7)
        self.assertContains(self.client.get(page), 'until the end of today.')
        self.ended(8)
        self.assertContains(self.client.get(page), 'You are hidden from search and cannot take new requests')

    def test_after_grace_only_new_jobs_are_blocked(self):
        self.ended(8)
        self.client.force_login(self.handyman)
        for name in ('dashboard:assigned_jobs', 'dashboard:job_in_progress', 'payments:my_earnings', 'payments:my_subscription'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

    def test_a_request_can_be_accepted_in_grace_but_not_after(self):
        sr = ServiceRequest.objects.create(customer=make_user('cust', 'customer'), service_category='Plumbing')
        offer = ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, sent_by=self.admin)
        self.client.force_login(self.handyman)
        url = reverse('bookings:handyman_respond', args=[offer.pk])
        self.ended(8)
        self.client.post(url, {'action': 'accept'})
        offer.refresh_from_db()
        self.assertEqual(offer.status, 'sent')
        self.ended(7)
        self.client.post(url, {'action': 'accept'})
        offer.refresh_from_db()
        self.assertEqual(offer.status, 'accepted')


class DemoCommandTests(GraceBase):
    """demo_subscription: shows each state on the website while testing."""

    @override_settings(DEBUG=True)
    def test_each_state(self):
        demo = make_handyman('demo_marcus')
        for state, expected in (('grace', 'grace'), ('last-day', 'grace'), ('ended', 'lapsed'), ('active', 'active'), ('ending', 'active')):
            call_command('demo_subscription', 'demo_marcus', state, verbosity=0)
            self.assertEqual(HandymanSubscription.objects.get(handyman=demo).state, expected, state)

    def test_only_locally_and_only_for_demo_accounts(self):
        with self.assertRaises(CommandError):
            call_command('demo_subscription', 'demo_marcus', 'grace')
        with override_settings(DEBUG=True), self.assertRaises(CommandError):
            call_command('demo_subscription', 'kevin', 'grace')
