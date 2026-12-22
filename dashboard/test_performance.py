"""My performance: every measure with numbers worked out by hand, the pages that show them, and the ranking."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile, User
from bookings.handymen import handyman_choices
from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment as Offer
from bookings.services import _slot_start
from complaints.models import Complaint
from jobs.models import Job, TimeLog
from payments.subscriptions import HandymanSubscription
from reviews.models import Review

from .performance import NOT_ENOUGH, _scores, duration_text, performance_for, performance_of, rank, weekly_jobs

MRU = ZoneInfo('Indian/Mauritius')
NOW = datetime(2026, 12, 16, 15, 0, tzinfo=MRU)            # a Wednesday; the week started on Monday 14
HOUR = timedelta(hours=1)


class Base(TestCase):
    def setUp(self):
        self.customer = User.objects.create(username='cust', role='customer')
        self.anna = self.handyman('anna')

    def handyman(self, name):
        return User.objects.create(username=name, first_name=name.title(), email=f'{name}@t.mu', role='handyman')

    def job(self, who=None, done=None, visits=(), planned=None, status='completed'):
        """visits: (arrived, minutes) ; minutes None = still clocked in."""
        job = Job.objects.create(customer=self.customer, handyman=who or self.anna, service_name='Tap', description='x',
                                 address='Moka', status=status, completed_at=done, scheduled_start=planned)
        for arrived, minutes in visits:
            TimeLog.objects.create(job=job, arrived_at=arrived,
                                   clocked_out_at=None if minutes is None else arrived + timedelta(minutes=minutes))
        return job

    def offer(self, sent, answered=None, status='sent', who=None, **more):
        sr = ServiceRequest.objects.create(customer=self.customer, service_category='Plumbing')
        offer = Offer.objects.create(service_request=sr, handyman=who or self.anna, status=status, responded_at=answered, **more)
        Offer.objects.filter(pk=offer.pk).update(sent_at=sent)
        return offer

    def review(self, job, rating, status='approved'):
        return Review.objects.create(job=job, customer=self.customer, rating=rating, comment='x', status=status)

    def of(self, who=None):
        return performance_of(who or self.anna, NOW)


class MeasureTests(Base):
    def test_no_data_is_never_zero_percent(self):
        m = self.of().measures
        for key in ('response', 'on_time', 'left', 'completion', 'response_time'):
            self.assertEqual((m[key]['value'], m[key]['empty']), (NOT_ENOUGH, True), key)
        self.assertEqual((m['rating']['value'], m['week']['value'], m['complaints']['value']), ('No reviews yet', '0', 'None'))

    def test_week_and_month_start_at_midnight_in_mauritius(self):
        for day, hour, minute in ((13, 23, 59), (14, 0, 0), (1, 0, 0)):
            self.job(done=datetime(2026, 12, day, hour, minute, tzinfo=MRU))
        self.job(done=datetime(2026, 11, 30, 23, 59, tzinfo=MRU))
        self.job(done=NOW, status='in_progress')
        p = self.of()
        self.assertEqual((p.jobs_week, p.jobs_month), (1, 3))

    def test_a_week_that_started_last_month(self):
        self.job(done=datetime(2026, 11, 30, 8, 0, tzinfo=MRU))                 # Monday
        self.job(done=datetime(2026, 12, 1, 8, 0, tzinfo=MRU))
        p = performance_of(self.anna, datetime(2026, 12, 2, 12, 0, tzinfo=MRU))
        self.assertEqual((p.jobs_week, p.jobs_month), (2, 1))

    def test_completion_time(self):
        self.job(done=NOW, visits=[(NOW - 5 * HOUR, 60), (NOW - 3 * HOUR, 30)])     # 1 h 30 over two visits
        self.job(done=NOW, visits=[(NOW - 4 * HOUR, 150)])                          # 2 h 30
        self.job(done=NOW)                                                          # no recorded time: left out
        self.job(done=NOW - timedelta(days=91), visits=[(NOW - timedelta(days=91), 600)])   # too old
        m = self.of().measures['completion']
        self.assertEqual((m['value'], m['detail']), ('2 h', 'From 2 jobs'))

    def test_rating_uses_every_approved_review(self):
        for rating, days, status in ((5, 1, 'approved'), (4, 400, 'approved'), (1, 2, 'pending'), (1, 3, 'rejected')):
            self.review(self.job(done=NOW - timedelta(days=days)), rating, status)
        m = self.of().measures['rating']
        self.assertEqual((m['value'], m['detail']), ('4.5 out of 5', '2 reviews'))

    def test_response_rate(self):
        day = timedelta(days=1)
        self.offer(NOW - 10 * day, NOW - 10 * day + 2 * HOUR, 'accepted')
        self.offer(NOW - 9 * day, NOW - 9 * day + 4 * HOUR, 'rejected')
        self.offer(NOW - 8 * day, NOW - 8 * day + 30 * HOUR, 'ended', ended_by_role='customer', end_reason='customer_cancelled')
        self.offer(NOW - 2 * day)                                                          # left past 24 hours
        self.offer(NOW - 7 * day, status='withdrawn', ended_at=NOW - 5 * day)              # taken back after 48 hours
        self.offer(NOW - 2 * HOUR)                                                         # still has time
        self.offer(NOW - 6 * day, status='withdrawn', ended_at=NOW - 6 * day + HOUR)       # taken back before
        self.offer(NOW - 6 * day, status='withdrawn')                                      # old record: time not known
        self.offer(NOW - 100 * day, NOW - 100 * day + HOUR, 'rejected')                    # too old
        m = self.of().measures
        self.assertEqual((m['response']['value'], m['response']['detail']), ('60%', '3 of 5 requests answered'))
        self.assertEqual(m['response_time']['value'], '12 h')                              # (2 + 4 + 30) / 3

    def test_below_and_at_the_minimum(self):
        for expected in (NOT_ENOUGH, NOT_ENOUGH, '100%'):
            self.offer(NOW - 5 * HOUR, NOW - 4 * HOUR, 'rejected')
            self.assertEqual(self.of().measures['response']['value'], expected)

    def test_on_time(self):
        planned = NOW - timedelta(days=3)
        for minutes in (-20, 0, 15, 16):                                # early, on the dot, the last minute, late
            self.job(planned=planned, visits=[(planned + timedelta(minutes=minutes), 30)], done=NOW)
        self.job(planned=planned, visits=[(planned + timedelta(days=1), 30), (planned, 30)], done=NOW)   # first visit counts
        self.job(visits=[(NOW, 5)], done=NOW)                           # no planned start
        self.job(planned=planned, status='assigned')                    # nobody arrived yet
        m = self.of().measures['on_time']
        self.assertEqual((m['value'], m['detail']), ('80%', '4 of 5 jobs'))

    def test_withdrawals_and_no_shows(self):
        sent, answered = NOW - 3 * HOUR, NOW - 2 * HOUR
        for status, role, reason in (('accepted', '', ''), ('ended', 'handyman', 'unavailable'), ('ended', 'admin', 'no_show'),
                                     ('ended', 'customer', 'customer_cancelled'), ('ended', 'admin', 'other'), ('rejected', '', '')):
            self.offer(sent, answered, status, ended_by_role=role, end_reason=reason)
        p = self.of()
        self.assertEqual((p.left, p.no_shows, p.accepted), (1, 1, 5))
        self.assertEqual(p.measures['left']['value'], '40%')

    def test_only_complaints_decided_for_the_customer(self):
        job = self.job(done=NOW)
        for status, outcome, days in (('resolved', 'refund', 1), ('resolved', 'rejected', 1), ('in_progress', 'rework', 1),
                                      ('resolved', 'rework', 100)):
            Complaint.objects.create(job=job, submitted_by=self.customer, against=self.anna, subject='x', description='x',
                                     status=status, outcome='x', outcome_type=outcome, resolved_at=NOW - timedelta(days=days))
        self.assertEqual(self.of().upheld, 1)

    def test_weekly_jobs(self):
        self.job(done=datetime(2026, 12, 14, 0, 5, tzinfo=MRU))
        self.job(done=datetime(2026, 12, 13, 23, 55, tzinfo=MRU))
        self.job(done=datetime(2026, 12, 8, 9, 0, tzinfo=MRU))
        weeks = weekly_jobs(self.anna, now=NOW)
        self.assertEqual(len(weeks), 12)
        self.assertEqual([(w['jobs'], w['height'], w['now']) for w in weeks[-2:]], [(2, 100, False), (1, 50, True)])
        self.assertEqual(sum(w['jobs'] for w in weeks), 3)

    def test_duration_text(self):
        for minutes, text in ((0.2, 'Under 1 min'), (45, '45 min'), (195, '3 h 15 min'), (1500, '1 day 1 h'), (2880, '2 days')):
            self.assertEqual(duration_text(timedelta(minutes=minutes)), text)

    def test_the_same_queries_for_one_or_fifty(self):
        self.job(done=NOW - HOUR, visits=[(NOW - HOUR, 5)], planned=NOW)
        with self.assertNumQueries(6):          # jobs, their time logs, reviews, offers, arrivals, complaints
            self.of()
        many = [self.handyman(f'h{n}') for n in range(50)]
        for user in many:
            self.job(who=user, done=NOW - HOUR, visits=[(NOW - 2 * HOUR, 30)], planned=NOW - 2 * HOUR)
            self.offer(NOW - 3 * HOUR, NOW - 2 * HOUR, 'accepted', who=user)
        with self.assertNumQueries(6):
            stats = performance_for(many, NOW)
        self.assertEqual({p.jobs_week for p in stats.values()}, {1})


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
    def get(self, user, name, *args):
        self.client.force_login(user)
        return self.client.get(reverse(name, args=args))

    def test_who_can_open_it(self):
        HandymanProfile.objects.create(user=self.anna, status='ACTIVE')
        admin = User.objects.create(username='boss', role='admin', is_staff=True)
        page = self.get(self.anna, 'dashboard:performance')
        self.assertContains(page, 'On-time arrival')
        self.assertContains(page, 'Back to Dashboard')
        for user in (self.customer, admin):
            self.assertEqual(self.get(user, 'dashboard:performance').status_code, 403)
        profile = self.get(admin, 'accounts_admin:handyman_profile', self.anna.pk)
        self.assertContains(profile, 'Withdrawals and no-shows')
        self.assertContains(profile, 'Handymen are listed by star rating first')

    def test_dashboard_cards(self):
        self.get(self.anna, 'dashboard:handyman_dashboard')              # the first visit opens the plans instead
        page = self.client.get(reverse('dashboard:handyman_dashboard'))
        self.assertEqual([m['key'] for m in page.context['performance']], ['week', 'rating', 'response', 'completion'])
        self.assertContains(page, reverse('dashboard:performance') + '#m-response')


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
        for n in range(answered + ignored):
            sent = self.now - timedelta(days=3)
            self.offer(sent, sent + HOUR if n < answered else None, 'rejected' if n < answered else 'sent', who=user)

    def names(self):
        return [c['name'] for c in handyman_choices()]

    def test_stars_first_by_default(self):
        bruno, chloe, david = self.people
        self.rate(bruno, 4, 4)
        self.rate(chloe, 5)
        self.rate(david, 4)
        self.assertEqual(self.names(), ['Chloe', 'Bruno', 'David'])
        self.assertEqual({c['name']: c['jobs'] for c in handyman_choices()}, {'Chloe': 1, 'Bruno': 2, 'David': 1})

    def test_without_reviews_by_name(self):
        self.assertEqual(self.names(), ['Bruno', 'Chloe', 'David'])

    @override_settings(HANDYMAN_RANKING_MODE='score')
    def test_combined_score(self):
        bruno, chloe, david = self.people
        self.rate(bruno, *[4] * 10)             # good reviews, but he ignores most requests
        self.answers(bruno, 1, 9)
        self.rate(chloe, *[5] * 10)
        self.answers(chloe, 10, 0)
        self.rate(david, 1)                     # one bad review is pulled toward the average, 4.33
        # rating: (sum + 5 x 4.33) / (reviews + 5) / 5 x 0.6, plus 0.2 x response rate. David has no answers yet, so he
        # gets the average of the others: 55%. Nobody has an on-time rate, so it adds nothing.
        scores = _scores([{'user': u} for u in self.people])
        for user, expected in ((bruno, 0.513), (chloe, 0.773), (david, 0.563)):
            self.assertAlmostEqual(scores[user.pk], expected, places=3)
        self.assertEqual(self.names(), ['Chloe', 'David', 'Bruno'])

    @override_settings(HANDYMAN_RANKING_MODE='score')
    def test_score_with_no_data_at_all(self):
        self.assertEqual(self.names(), ['Bruno', 'Chloe', 'David'])
        self.assertEqual(rank([]), [])

    @override_settings(HANDYMAN_RANKING_MODE='anything')
    def test_an_unknown_mode_means_stars(self):
        self.rate(self.people[2], 5)
        self.assertEqual(self.names()[0], 'David')
