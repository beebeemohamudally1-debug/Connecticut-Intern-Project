from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequest, ServiceRequestAssignment
from complaints.models import Complaint
from jobs.models import Job, TimeLog
from reviews.models import Review

from .performance import performance_for, period_bounds

User = get_user_model()
A = ServiceRequestAssignment


class Base(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username='c', email='c@e.com', password='x12345678', role='customer')
        self.h = User.objects.create_user(username='h', email='h@e.com', password='x12345678', role='handyman')
        self.today = timezone.localdate()
        self.monday = self.today - timedelta(days=self.today.weekday())
        self.in_week = timezone.make_aware(datetime.combine(self.monday, time(10, 0)))   # Monday 10:00 this week
        self.last_week = self.in_week - timedelta(days=7)

    def sr(self):
        return ServiceRequest.objects.create(customer=self.customer, problem_description='x')

    def job(self, **kw):
        return Job.objects.create(service_request=self.sr(), customer=self.customer, handyman=self.h, **kw)

    def visit(self, job, start, hours):
        return TimeLog.objects.create(job=job, arrived_at=start, clocked_out_at=start + timedelta(hours=hours))

    def set_created(self, job, when):
        Job.objects.filter(pk=job.pk).update(created_at=when)


class PeriodTests(Base):
    def test_bounds(self):
        d = datetime(2026, 12, 23).date()      # a Wednesday
        self.assertEqual(period_bounds('week', d)[:2], (datetime(2026, 12, 21).date(), datetime(2026, 12, 28).date()))
        self.assertEqual(period_bounds('last_week', d)[:2], (datetime(2026, 12, 14).date(), datetime(2026, 12, 21).date()))
        self.assertEqual(period_bounds('month', d)[:2], (datetime(2026, 12, 1).date(), datetime(2027, 1, 1).date()))
        self.assertEqual(period_bounds('last_month', d)[:2], (datetime(2026, 11, 1).date(), datetime(2026, 12, 1).date()))
        self.assertEqual(period_bounds('nonsense', d), period_bounds('week', d))

    def test_nothing_is_none_and_counts_are_zero(self):
        p = performance_for(self.h)
        self.assertEqual((p['completed'], p['upheld_complaints']), (0, 0))
        for key in ('avg_time', 'on_time_pct', 'one_visit_pct', 'avg_response', 'response_rate', 'acceptance_rate',
                    'cancellation_rate', 'average_rating'):
            self.assertIsNone(p[key], key)


class CompletedAndTimeTests(Base):
    def test_completed_counts_completion_date_not_schedule(self):
        self.job(status=Job.COMPLETED, completed_at=self.in_week, scheduled_start=self.last_week)
        self.job(status=Job.COMPLETED, completed_at=self.last_week)
        self.job(status=Job.ASSIGNED, scheduled_start=self.in_week)                  # scheduled, not completed
        self.assertEqual(performance_for(self.h, 'week', self.today)['completed'], 1)
        self.assertEqual(performance_for(self.h, 'last_week', self.today)['completed'], 1)

    def test_month_period(self):
        today = timezone.localdate()
        first = timezone.make_aware(datetime.combine(today.replace(day=1), time(9, 0)))
        self.job(status=Job.COMPLETED, completed_at=first)
        self.assertEqual(performance_for(self.h, 'month', today)['completed'], 1)

    def test_time_adds_repeat_visits_and_averages_jobs(self):
        one = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(one, self.in_week - timedelta(hours=3), 2)
        two = self.job(status=Job.COMPLETED, completed_at=self.in_week)              # two visits: 1 h + 3 h = 4 h
        self.visit(two, self.in_week - timedelta(days=1), 1)
        self.visit(two, self.in_week - timedelta(hours=5), 3)
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['avg_time'], p['avg_time_jobs']), ('3 h 00 min', 2))     # (2 + 4) / 2

    def test_job_with_an_invalid_visit_has_no_trustworthy_total(self):
        good = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(good, self.in_week - timedelta(hours=4), 2)
        job = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(job, self.in_week - timedelta(days=1), 5)
        TimeLog.objects.create(job=job, arrived_at=self.in_week)                      # second visit never clocked out
        p = performance_for(self.h, 'week', self.today)
        # the 5 h on the first visit is not the job's total, so the job is left out, not averaged as 5 h
        self.assertEqual((p['avg_time'], p['avg_time_jobs'], p['time_excluded']), ('2 h 00 min', 1, 1))
        self.assertEqual(p['invalid_visits'], 1)

    def test_all_jobs_invalid_gives_no_data_and_says_so(self):
        job = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        TimeLog.objects.create(job=job, arrived_at=self.in_week)
        p = performance_for(self.h, 'week', self.today)
        self.assertIsNone(p['avg_time'])
        self.assertEqual(p['time_excluded'], 1)
        self.client.force_login(self.h)
        url = reverse('dashboard:performance')                  # this card is on the Performance page
        r = self.client.get(url)
        r = self.client.get(url) if r.status_code == 302 else r
        self.assertContains(r, 'missing or invalid time')

    def test_multi_visit_job_with_missing_timestamps_is_not_one_visit(self):
        job = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(job, self.in_week - timedelta(days=1), 1)
        TimeLog.objects.create(job=job, arrived_at=self.in_week - timedelta(hours=3))    # second visit, no clock-out
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['one_visit'], p['one_visit_of'], p['one_visit_pct']), (0, 1, 0))

    def test_single_invalid_visit_is_left_out_not_counted_as_one_visit(self):
        job = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        TimeLog.objects.create(job=job, arrived_at=self.in_week)
        p = performance_for(self.h, 'week', self.today)
        self.assertIsNone(p['one_visit_pct'])
        self.assertEqual(p['visit_excluded'], 1)

    def test_one_visit_counts_a_valid_single_visit(self):
        job = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(job, self.in_week - timedelta(hours=3), 1)
        self.assertEqual(performance_for(self.h, 'week', self.today)['one_visit_pct'], 100)

    def test_job_with_no_visits_is_left_out_of_both(self):
        self.job(status=Job.COMPLETED, completed_at=self.in_week)
        p = performance_for(self.h, 'week', self.today)
        self.assertIsNone(p['avg_time'])
        self.assertIsNone(p['one_visit_pct'])
        self.assertEqual((p['time_excluded'], p['visit_excluded'], p['completed']), (1, 1, 1))

    def test_one_visit_percentage(self):
        a = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(a, self.in_week - timedelta(hours=3), 1)
        b = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(b, self.in_week - timedelta(days=1), 1)
        self.visit(b, self.in_week - timedelta(hours=3), 1)
        c = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        self.visit(c, self.in_week - timedelta(hours=3), 1)
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['one_visit_pct'], p['one_visit'], p['one_visit_of']), (67, 2, 3))

    def test_other_handyman_not_counted(self):
        other = User.objects.create_user(username='o', email='o@e.com', password='x12345678', role='handyman')
        Job.objects.create(service_request=self.sr(), customer=self.customer, handyman=other,
                           status=Job.COMPLETED, completed_at=self.in_week)
        self.assertEqual(performance_for(self.h, 'week', self.today)['completed'], 0)


class ArrivalTests(Base):
    def booked(self, start_arrival_offset_minutes, when=None):
        slot = (when or self.in_week).replace(hour=8, minute=0)
        job = self.job(status=Job.IN_PROGRESS, scheduled_start=slot)
        TimeLog.objects.create(job=job, arrived_at=slot + timedelta(minutes=start_arrival_offset_minutes))
        return job

    def test_on_time_and_late(self):
        self.booked(-10)
        self.booked(15)          # exactly at the grace limit: on time
        self.booked(16)          # late
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['on_time'], p['arrivals'], p['on_time_pct']), (2, 3, 67))

    @override_settings(ARRIVAL_GRACE_MINUTES=0)
    def test_grace_is_a_setting(self):
        self.booked(5)
        self.assertEqual(performance_for(self.h, 'week', self.today)['on_time_pct'], 0)

    def test_only_the_first_visit_counts(self):
        job = self.booked(0)
        TimeLog.objects.create(job=job, arrived_at=job.scheduled_start + timedelta(days=1, hours=3))
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['on_time'], p['arrivals']), (1, 1))

    def test_job_without_a_booked_slot_is_not_judged_but_counted(self):
        job = self.job(status=Job.IN_PROGRESS)
        TimeLog.objects.create(job=job, arrived_at=self.in_week)
        p = performance_for(self.h, 'week', self.today)
        self.assertIsNone(p['on_time_pct'])
        self.assertEqual(p['arrival_excluded'], 1)

    def test_first_visit_is_found_before_the_period_is_applied(self):
        # First visit last week (late), second this week (on time): the job belongs to last week, not this week
        slot = self.last_week.replace(hour=8, minute=0)
        job = self.job(status=Job.IN_PROGRESS, scheduled_start=slot)
        TimeLog.objects.create(job=job, arrived_at=slot + timedelta(hours=2))
        TimeLog.objects.create(job=job, arrived_at=self.in_week)
        this_week = performance_for(self.h, 'week', self.today)
        last_week = performance_for(self.h, 'last_week', self.today)
        self.assertIsNone(this_week['on_time_pct'])                       # the return visit is not an arrival
        self.assertEqual((last_week['on_time'], last_week['arrivals']), (0, 1))


class ResponseTests(Base):
    def offer(self, status, sent_hours_ago=5, answered_after_minutes=None, when=None):
        a = A.objects.create(service_request=self.sr(), handyman=self.h, status=status)
        sent = (when or self.in_week) - timedelta(hours=sent_hours_ago)
        responded = sent + timedelta(minutes=answered_after_minutes) if answered_after_minutes is not None else None
        A.objects.filter(pk=a.pk).update(sent_at=sent, responded_at=responded)
        return a

    def test_average_response_time(self):
        self.offer(A.STATUS_ACCEPTED, answered_after_minutes=30)
        self.offer(A.STATUS_REJECTED, answered_after_minutes=90)
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['avg_response'], p['response_n']), ('1 h 00 min', 2))

    def test_invalid_response_times_are_left_out(self):
        self.offer(A.STATUS_ACCEPTED, answered_after_minutes=30)
        self.offer(A.STATUS_ACCEPTED, answered_after_minutes=-45)       # answered before it was sent
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['avg_response'], p['response_n'], p['bad_gaps']), ('30 min', 1, 1))

    def test_acceptance_response_and_cancellation_are_separate(self):
        self.offer(A.STATUS_ACCEPTED, answered_after_minutes=10)
        self.offer(A.STATUS_ACCEPTED, answered_after_minutes=10)
        self.offer(A.STATUS_REJECTED, answered_after_minutes=10)
        self.offer(A.STATUS_SENT)                                       # still waiting
        self.offer(A.STATUS_WITHDRAWN)                                  # office took it back: not counted
        j1 = self.job(status=Job.CANCELLED)
        self.job(status=Job.ASSIGNED)
        for j in Job.objects.filter(handyman=self.h):
            self.set_created(j, self.in_week)
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['acceptance_rate'], p['accepted'], p['answered']), (67, 2, 3))
        self.assertEqual((p['response_rate'], p['offered'], p['offers_answered']), (75, 4, 3))
        self.assertEqual((p['cancellation_rate'], p['cancelled'], p['jobs_given']), (50, 1, 2))

    def test_answers_without_times_are_counted_not_guessed(self):
        a = A.objects.create(service_request=self.sr(), handyman=self.h, status=A.STATUS_ACCEPTED)
        A.objects.filter(pk=a.pk).update(sent_at=self.in_week, responded_at=None)      # answered, time not recorded
        b = A.objects.create(service_request=self.sr(), handyman=self.h, status=A.STATUS_REJECTED)
        A.objects.filter(pk=b.pk).update(sent_at=self.in_week + timedelta(hours=2), responded_at=self.in_week)  # backwards
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual(p['untimed_answers'], 1)                  # a cannot be placed in any period
        self.assertEqual((p['answered'], p['response_n'], p['bad_gaps']), (1, 0, 1))
        self.assertIsNone(p['avg_response'])                       # the only timed answer is invalid: no data
        self.assertEqual(p['offers_answered'], 2)                  # both were answered, so the response rate counts them
        self.assertEqual(p['acceptance_rate'], 0)

    def test_all_response_times_invalid_page_says_so(self):
        a = A.objects.create(service_request=self.sr(), handyman=self.h, status=A.STATUS_ACCEPTED)
        A.objects.filter(pk=a.pk).update(sent_at=self.in_week + timedelta(hours=1), responded_at=self.in_week)
        self.client.force_login(self.h)
        url = reverse('dashboard:performance')                  # this card is on the Performance page
        r = self.client.get(url)
        r = self.client.get(url) if r.status_code == 302 else r
        self.assertContains(r, 'has a missing or invalid time')

    def test_cancellation_uses_jobs_given_in_the_period_even_if_cancelled_later(self):
        job = self.job(status=Job.CANCELLED)
        self.set_created(job, self.last_week)
        ok = self.job(status=Job.ASSIGNED)
        self.set_created(ok, self.last_week)
        self.assertIsNone(performance_for(self.h, 'week', self.today)['cancellation_rate'])
        p = performance_for(self.h, 'last_week', self.today)
        self.assertEqual((p['cancellation_rate'], p['cancelled'], p['jobs_given']), (50, 1, 2))

    def test_zero_percent_is_not_no_data(self):
        self.offer(A.STATUS_REJECTED, answered_after_minutes=10)
        self.assertEqual(performance_for(self.h, 'week', self.today)['acceptance_rate'], 0)

    def test_other_period_not_counted(self):
        self.offer(A.STATUS_ACCEPTED, answered_after_minutes=10, when=self.last_week)
        self.assertIsNone(performance_for(self.h, 'week', self.today)['acceptance_rate'])
        self.assertEqual(performance_for(self.h, 'last_week', self.today)['acceptance_rate'], 100)


class RatingAndComplaintTests(Base):
    def review(self, rating, status, when):
        job = self.job(status=Job.COMPLETED, completed_at=when)
        review = Review.objects.create(job=job, customer=self.customer, rating=rating, status=status, comment='ok')
        Review.objects.filter(pk=review.pk).update(created_at=when)

    def test_rating_counts_approved_reviews_of_the_period(self):
        self.review(5, Review.APPROVED, self.in_week)
        self.review(4, Review.APPROVED, self.in_week)
        self.review(1, Review.PENDING, self.in_week)
        self.review(1, Review.APPROVED, self.last_week)
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['average_rating'], p['review_count']), (4.5, 2))

    def complaint(self, outcome_type, status=Complaint.RESOLVED, when=None, against=None):
        job = self.job(status=Job.COMPLETED, completed_at=self.in_week)
        c = Complaint.objects.create(submitted_by=self.customer, against=against or self.h, job=job, subject='s',
                                     description='d', status=status, outcome='looked into', outcome_type=outcome_type)
        Complaint.objects.filter(pk=c.pk).update(resolved_at=when or self.in_week)

    def test_only_upheld_resolved_complaints_count(self):
        self.complaint(Complaint.REFUND)
        self.complaint(Complaint.REWORK)
        self.complaint(Complaint.REJECTED)                               # not upheld
        self.complaint(Complaint.REFUND, status=Complaint.IN_PROGRESS)   # not resolved yet
        self.complaint(Complaint.REFUND, when=self.last_week)            # other period
        with override_settings(UPHELD_COMPLAINT_OUTCOMES=('refund',)):
            self.assertEqual(performance_for(self.h, 'week', self.today)['upheld_complaints'], 1)
        other = User.objects.create_user(username='o', email='o@e.com', password='x12345678', role='handyman')
        self.complaint(Complaint.REFUND, against=other)
        self.assertEqual(performance_for(self.h, 'week', self.today)['upheld_complaints'], 2)


class PageTests(Base):
    def get(self, query=''):
        self.client.force_login(self.h)
        url = reverse('dashboard:performance') + query      # all measures; the dashboard shows four (review 23 Dec)
        r = self.client.get(url)
        return self.client.get(url) if r.status_code == 302 else r

    def test_all_measures_are_shown_with_no_data_wording(self):
        r = self.get()
        for text in ('Jobs completed', 'Average time on site', 'On-time arrival', 'Completed in one visit',
                     'Average response time', 'Response rate', 'Acceptance rate', 'Cancellation rate',
                     'Average rating', 'Upheld complaints', 'No data'):
            self.assertContains(r, text)

    def test_period_switch(self):
        self.assertContains(self.get('?period=month'), 'This month')
        self.assertContains(self.get('?period=last_week'), 'Last week')
        self.assertContains(self.get('?period=bogus'), 'This week')

    def test_no_combined_score(self):
        r = self.get()
        self.assertNotContains(r, 'ranking')
        self.assertNotContains(r, 'score')


class WordingTests(Base):
    def page(self):
        self.client.force_login(self.h)
        url = reverse('dashboard:performance')
        r = self.client.get(url)
        return self.client.get(url) if r.status_code == 302 else r

    def test_upheld_description_follows_the_setting(self):
        self.assertContains(self.page(), 'resolved with rework or refund')
        with override_settings(UPHELD_COMPLAINT_OUTCOMES=('refund',)):
            r = self.page()
        self.assertContains(r, 'resolved with refund)')
        self.assertNotContains(r, 'rework or refund')

    def test_untimed_answers_are_shown_on_the_response_time_card(self):
        a = A.objects.create(service_request=ServiceRequest.objects.create(customer=self.customer, problem_description='x'),
                             handyman=self.h, status=A.STATUS_ACCEPTED)
        A.objects.filter(pk=a.pk).update(sent_at=self.in_week, responded_at=None)
        html = self.page().content.decode()
        card = html[html.index('Average response time'):html.index('Response rate')]
        self.assertIn('no answer time recorded', card)

    def test_period_buttons_use_the_theme_colour(self):
        css = open('static/dashboard/css/performance.css').read()
        self.assertIn('var(--orange', css)
        self.assertNotIn('#1d4ed8', css)
