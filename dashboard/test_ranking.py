"""Ranking of handymen, the weekly chart and the Performance page (dashboard/ranking.py), and the visit slot times.
The measures themselves are tested in test_performance.py."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile, User
from bookings.handymen import handyman_choices
from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment as Offer
from bookings.services import _slot_start
from jobs.models import Job
from payments.subscriptions import HandymanSubscription
from reviews.models import Review

from .ranking import _scores, rank, ranking_label, weekly_jobs

MRU = ZoneInfo('Indian/Mauritius')
NOW = datetime(2026, 12, 16, 15, 0, tzinfo=MRU)            # a Wednesday; the week started on Monday 14
HOUR = timedelta(hours=1)


class Base(TestCase):
    def setUp(self):
        self.customer = User.objects.create(username='cust', role='customer')
        self.anna = self.handyman('anna')

    def handyman(self, name):
        return User.objects.create(username=name, first_name=name.title(), email=f'{name}@t.mu', role='handyman')

    def job(self, who=None, done=None, status='completed'):
        return Job.objects.create(customer=self.customer, handyman=who or self.anna, service_name='Tap', description='x',
                                  address='Moka', status=status, completed_at=done)

    def offer(self, sent, answered=None, status='sent', who=None):
        sr = ServiceRequest.objects.create(customer=self.customer, service_category='Plumbing')
        offer = Offer.objects.create(service_request=sr, handyman=who or self.anna, status=status, responded_at=answered)
        Offer.objects.filter(pk=offer.pk).update(sent_at=sent)
        return offer

    def review(self, job, rating):
        return Review.objects.create(job=job, customer=self.customer, rating=rating, comment='x', status='approved')


class WeeklyJobsTests(Base):
    def test_weeks_start_on_monday_in_mauritius(self):
        self.job(done=datetime(2026, 12, 14, 0, 5, tzinfo=MRU))
        self.job(done=datetime(2026, 12, 13, 23, 55, tzinfo=MRU))
        self.job(done=datetime(2026, 12, 8, 9, 0, tzinfo=MRU))
        self.job(done=NOW, status='in_progress')
        weeks = weekly_jobs(self.anna, now=NOW)
        self.assertEqual(len(weeks), 12)
        self.assertEqual([(w['jobs'], w['height'], w['now']) for w in weeks[-2:]], [(2, 100, False), (1, 50, True)])
        self.assertEqual(sum(w['jobs'] for w in weeks), 3)


class SlotTests(Base):
    def test_the_morning_starts_at_nine_everywhere(self):
        visit = Appointment(appointment_date=NOW.date(), time_slot='morning')
        self.assertEqual(timezone.localtime(_slot_start(visit)).hour, 9)
        visit.time_slot = 'afternoon'
        self.assertEqual(timezone.localtime(_slot_start(visit)).hour, 13)
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('customer_portal:new_request')), 'Morning · 09:00–12:00')
        self.assertContains(self.client.get(reverse('customer_portal:history')), 'AM = Morning · 09:00–12:00')
        from accounts.admin_appointments import SLOT_TIMES
        self.assertEqual(SLOT_TIMES['morning'], '09:00 - 12:00')


class PageTests(Base):
    def get(self, user, name, *args, query=''):
        self.client.force_login(user)
        return self.client.get(reverse(name, args=args) + query)

    def test_the_performance_page_shows_the_dashboard_measures(self):
        HandymanProfile.objects.create(user=self.anna, status='ACTIVE')
        self.job(done=timezone.now())
        page = self.get(self.anna, 'dashboard:performance')
        for text in ('Completed jobs, last 12 weeks', 'Jobs completed', 'On-time arrival', 'Cancellation rate',
                     'Back to Dashboard', 'This week'):
            self.assertContains(page, text)
        self.assertEqual(page.context['performance']['completed'], 1)
        self.assertContains(self.get(self.anna, 'dashboard:performance', query='?period=last_month'), 'aria-current="true">Last month')

    def test_who_can_open_it(self):
        admin = User.objects.create(username='boss', role='admin', is_staff=True)
        for user in (self.customer, admin):
            self.assertEqual(self.get(user, 'dashboard:performance').status_code, 403)

    def test_the_admin_sees_the_same_measures_and_the_ranking(self):
        HandymanProfile.objects.create(user=self.anna, status='ACTIVE')
        admin = User.objects.create(username='boss', role='admin', is_staff=True)
        profile = self.get(admin, 'accounts_admin:handyman_profile', self.anna.pk)
        for text in ('<h2 id="perf-h">Performance</h2>', 'Average response time', 'Handymen are listed by star rating first'):
            self.assertContains(profile, text)
        self.assertEqual(self.get(admin, 'accounts_admin:handyman_profile', self.anna.pk, query='?period=month')
                         .context['handyman']['performance']['period'], 'month')

    def test_the_dashboard_shows_the_measures_once(self):
        self.get(self.anna, 'dashboard:handyman_dashboard')               # the first visit opens the plans instead
        page = self.client.get(reverse('dashboard:handyman_dashboard'))
        self.assertContains(page, 'id="perf-h"', count=1)


class RankingTests(Base):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.people = [self.listed(n) for n in ('bruno', 'chloe', 'david')]

    def listed(self, name):
        user = self.handyman(name)
        HandymanProfile.objects.create(user=user, status=HandymanProfile.STATUS_ACTIVE)
        HandymanSubscription.objects.create(handyman=user, expires_on=timezone.localdate() + timedelta(days=30))
        return user

    def rate(self, user, *ratings):
        for rating in ratings:
            self.review(self.job(who=user, done=self.now), rating)

    def answers(self, user, answered, ignored):
        sent = max(self.now - HOUR, timezone.make_aware(datetime.combine(timezone.localdate().replace(day=1), datetime.min.time())))
        for n in range(answered + ignored):
            self.offer(sent, self.now if n < answered else None, 'rejected' if n < answered else 'sent', who=user)

    def names(self):
        return [c['name'] for c in handyman_choices()]

    def test_stars_first_by_default(self):
        bruno, chloe, david = self.people
        self.rate(bruno, 4, 4)
        self.rate(chloe, 5)
        self.rate(david, 4)
        self.assertEqual(self.names(), ['Chloe', 'Bruno', 'David'])
        self.assertEqual({c['name']: c['jobs'] for c in handyman_choices()}, {'Chloe': 1, 'Bruno': 2, 'David': 1})
        self.assertEqual(ranking_label(), 'star rating first, then number of reviews, then name')

    def test_without_reviews_by_name(self):
        self.assertEqual(self.names(), ['Bruno', 'Chloe', 'David'])

    @override_settings(HANDYMAN_RANKING_MODE='score')
    def test_combined_score_reads_this_months_measures(self):
        bruno, chloe, david = self.people
        self.rate(bruno, *[4] * 10)             # good reviews, but he answers 1 request in 10
        self.answers(bruno, 1, 9)
        self.rate(chloe, *[5] * 10)
        self.answers(chloe, 10, 0)
        self.rate(david, 1)                     # one bad review is pulled toward the average, 4.33
        # rating: (sum + 5 x 4.33) / (reviews + 5) / 5 x 0.6, plus 0.2 x response rate. David has no requests, so he
        # gets the average of the others: 55%. Nobody has an on-time rate, so it adds nothing.
        rows = {c['user'].pk: c for c in handyman_choices()}
        scores = _scores(list(rows.values()))
        for user, expected in ((bruno, 0.513), (chloe, 0.773), (david, 0.563)):
            self.assertAlmostEqual(scores[user.pk], expected, places=3)
        self.assertEqual(self.names(), ['Chloe', 'David', 'Bruno'])
        self.assertIn('combined score', ranking_label())

    @override_settings(HANDYMAN_RANKING_MODE='score')
    def test_score_with_no_data_at_all(self):
        self.assertEqual(self.names(), ['Bruno', 'Chloe', 'David'])
        self.assertEqual(rank([]), [])

    @override_settings(HANDYMAN_RANKING_MODE='anything')
    def test_an_unknown_mode_means_stars(self):
        self.rate(self.people[2], 5)
        self.assertEqual(self.names()[0], 'David')
