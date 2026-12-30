"""Review of 23 Dec, point 5: withdrawals count, accepted-then-ended answers stay in the history, four key cards."""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from jobs.models import Job

from .performance import performance_for
from .test_performance import A, Base


class Withdrawals(Base):
    def took_then_left(self, by='handyman', when=None):
        when = when or self.in_week
        a = A.objects.create(service_request=self.sr(), handyman=self.h, status=A.STATUS_ENDED, ended_by_role=by)
        A.objects.filter(pk=a.pk).update(sent_at=when - timedelta(hours=2), responded_at=when - timedelta(hours=1),
                                         ended_at=when)
        return a

    def test_two_withdrawals_are_not_zero_percent(self):
        self.job(status=Job.COMPLETED)                  # one job done this week
        self.took_then_left()
        self.took_then_left()
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['cancellation_rate'], p['cancelled'], p['jobs_given'], p['withdrawals']), (67, 2, 3, 2))

    def test_old_jobs_without_a_request_do_not_hide_the_withdrawals(self):
        for _ in range(8):
            self.job(status=Job.COMPLETED)
        Job.objects.filter(handyman=self.h).update(service_request=None)           # made before requests were linked
        self.took_then_left()
        self.took_then_left()
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['cancellation_rate'], p['cancelled'], p['jobs_given'], p['withdrawals']), (20, 2, 10, 2))

    def test_a_withdrawn_job_is_counted_once(self):
        a = self.took_then_left()
        Job.objects.create(service_request=a.service_request, customer=self.customer, handyman=self.h, status=Job.CANCELLED)
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['cancelled'], p['jobs_given']), (1, 1))

    def test_replacement_by_the_office_is_not_a_withdrawal(self):
        self.took_then_left(by='admin')
        self.assertEqual(performance_for(self.h, 'week', self.today)['withdrawals'], 0)

    def test_ended_answers_stay_in_acceptance_and_response_time(self):
        self.took_then_left()
        p = performance_for(self.h, 'week', self.today)
        self.assertEqual((p['acceptance_rate'], p['accepted'], p['response_n'], p['avg_response']), (100, 1, 1, '1 h 00 min'))

    def test_the_card_says_withdrawals_are_included(self):
        self.took_then_left()
        self.client.force_login(self.h)
        self.assertContains(self.client.get(reverse('dashboard:performance')), 'Includes 1 withdrawal.')


class DashboardCards(Base):
    def test_four_key_cards_and_a_link(self):
        self.client.force_login(self.h)
        url = reverse('dashboard:handyman_dashboard')
        self.client.get(url)                                    # the first visit opens Billing once
        html = self.client.get(url).content.decode()
        for text in ('Jobs completed', 'On-time arrival', 'Cancellation rate', 'Average rating'):
            self.assertIn(text, html)
        for text in ('Average time on site', 'Completed in one visit', 'Response rate', 'Upheld complaints'):
            self.assertNotIn(text, html)
        self.assertIn(reverse('dashboard:performance') + '?period=week', html)
        self.assertIn('See all measures', html)
