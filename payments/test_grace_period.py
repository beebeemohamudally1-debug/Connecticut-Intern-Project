"""The subscription grace period (SUBSCRIPTION_GRACE_DAYS): listed a few more days, then no new jobs."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .subscriptions import HandymanSubscription, has_active_subscription, subscribed_handymen

User = get_user_model()


class GracePeriodTests(TestCase):
    def setUp(self):
        self.handyman = User.objects.create_user('grace1', password='x', role='handyman')
        today = timezone.localdate()
        self.sub = HandymanSubscription.objects.create(handyman=self.handyman, expires_on=today - timedelta(days=2))

    def test_no_grace_by_default(self):
        self.assertFalse(has_active_subscription(self.handyman))
        self.assertFalse(self.sub.is_active)
        self.assertNotIn(self.handyman, subscribed_handymen())

    @override_settings(SUBSCRIPTION_GRACE_DAYS=3)
    def test_still_active_inside_the_grace_period(self):
        self.assertTrue(has_active_subscription(self.handyman))
        self.assertTrue(self.sub.is_active)
        self.assertEqual(self.sub.days_left, 0)                      # never negative
        self.assertIn(self.handyman, subscribed_handymen())

    @override_settings(SUBSCRIPTION_GRACE_DAYS=1)
    def test_not_active_after_the_grace_period(self):
        self.assertFalse(has_active_subscription(self.handyman))
        self.assertNotIn(self.handyman, subscribed_handymen())

    @override_settings(SUBSCRIPTION_GRACE_DAYS='abc')
    def test_a_bad_setting_means_no_grace(self):
        self.assertFalse(has_active_subscription(self.handyman))
