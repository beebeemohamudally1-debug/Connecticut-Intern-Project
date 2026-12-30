"""Local testing only: put a demo handyman's subscription in one state, to see it on the website.

    python manage.py demo_subscription demo_marcus grace

States:  active    paid for 30 more days             ending   the paid period ends in 3 days
         grace     ended 2 days ago, can still work  last-day the last day of the grace period
         ended     the grace period is over
"""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from payments.subscriptions import HandymanSubscription, grace_days


class Command(BaseCommand):
    help = "Put a demo handyman's subscription in one state (local testing only)."

    def add_arguments(self, parser):
        parser.add_argument('username', help='demo_marcus or demo_alex')
        parser.add_argument('state', choices=['active', 'ending', 'grace', 'last-day', 'ended'])

    def handle(self, *args, username, state, **options):
        if not settings.DEBUG:
            raise CommandError('This command is for local testing only (DEBUG must be on).')
        user = get_user_model().objects.filter(username=username, role='handyman').first()
        if user is None or not username.startswith('demo_'):
            raise CommandError('Give the username of a demo handyman, for example demo_marcus.')
        days = {'active': 30, 'ending': 3, 'grace': -min(2, grace_days()), 'last-day': -grace_days(),
                'ended': -grace_days() - 1}[state]
        sub = HandymanSubscription.for_handyman(user)
        sub.expires_on = timezone.localdate() + timedelta(days=days)
        sub.auto_renew, sub.cancelled_at = True, None
        sub.save()
        self.stdout.write(self.style.SUCCESS(
            f'{username}: {sub.state_label}. Paid until {sub.expires_on:%d/%m/%Y}, can work until {sub.access_ends_on:%d/%m/%Y}.'))
