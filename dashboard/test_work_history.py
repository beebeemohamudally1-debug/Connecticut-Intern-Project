"""Work history (handyman My profile, admin Handyman Profile): completed jobs with the time really spent on site."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from jobs.models import Job, TimeLog
from reviews.models import Review

User = get_user_model()


class WorkHistoryTests(TestCase):
    def setUp(self):
        make = User.objects.create_user
        self.admin = make('admin1', password='x', role='admin', is_staff=True)
        self.customer = make('cust1', password='x', role='customer', first_name='Ann', last_name='Lee')
        self.handyman = make('hand1', password='x', role='handyman')
        self.other = make('hand2', password='x', role='handyman')
        HandymanProfile.objects.create(user=self.handyman, status=HandymanProfile.STATUS_ACTIVE)
        self.now = timezone.now()
        self.client.force_login(self.handyman)

    def job(self, *minutes, days_ago=1, status=Job.COMPLETED, handyman=None, name='Tap repair'):
        """A job with one visit per number of minutes; None is a visit that is still open."""
        job = Job.objects.create(customer=self.customer, handyman=handyman or self.handyman, service_name=name,
                                 description='x', address='x', status=status,
                                 completed_at=self.now - timedelta(days=days_ago) if status == Job.COMPLETED else None)
        for i, spent in enumerate(minutes):
            start = self.now - timedelta(days=days_ago + i, hours=8)
            TimeLog.objects.create(job=job, arrived_at=start,
                                   clocked_out_at=None if spent is None else start + timedelta(minutes=spent))
        return job

    def page(self, **query):
        return self.client.get(reverse('dashboard:handyman_profile'), {'tab': 'history', **query})

    def test_time_taken(self):
        for visits, label in (((), 'Time not recorded'), ((None,), 'Time not recorded'), ((195,), '3 h 15 min'),
                              ((120, 75), '3 h 15 min over 2 visits'), ((120, None), '2 h'), ((45,), '45 min'),
                              ((0.3,), 'Under 1 min'), ((59.6,), '1 h'), ((1500,), '25 h')):
            with self.subTest(visits=visits):
                self.assertEqual(self.job(*visits).time_taken_label, label)
        self.assertIsNone(self.job().time_taken)                           # unknown is not zero
        self.assertEqual(self.job(120, 75).time_taken, timedelta(minutes=195))

    def test_the_page_lists_only_my_completed_jobs_newest_first(self):
        old, new = self.job(30, days_ago=9), self.job(120, 75, days_ago=2)
        self.job(days_ago=1, handyman=self.other)
        self.job(status=Job.IN_PROGRESS), self.job(status=Job.CANCELLED)
        page = self.page()
        self.assertEqual([j.pk for j in page.context['history']['page']], [new.pk, old.pk])
        self.assertContains(page, '3 h 15 min over 2 visits')
        self.assertContains(page, 'Ann Lee')

    def test_a_rating_shows_only_once_the_review_is_approved(self):
        review = Review.objects.create(job=self.job(30), customer=self.customer, rating=4, comment='Neat work')
        self.assertContains(self.page(), 'Review waiting for approval')
        self.assertNotContains(self.page(), 'Neat work')
        Review.objects.filter(pk=review.pk).update(status=Review.REJECTED)
        page = self.page()
        self.assertNotContains(page, 'Neat work')
        self.assertNotContains(page, 'out of 5 stars')
        Review.objects.filter(pk=review.pk).update(status=Review.APPROVED)
        self.assertContains(self.page(), 'Neat work')
        self.assertContains(self.page(), '4 out of 5 stars')

    def test_every_job_can_be_reached_and_the_links_keep_the_tab(self):
        for i in range(53):                                                # more than the old limit of 50
            self.job(days_ago=i + 1)
        page = self.client.get(reverse('dashboard:handyman_profile'))      # opened on the Profile tab
        self.assertEqual(page.context['history']['total'], 53)
        self.assertIn('tab=history', page.context['history']['next_url'])
        self.assertTrue(page.context['history']['next_url'].endswith('#work-history'))
        self.assertEqual(len(self.page(history_page=11).context['history']['page']), 3)
        for wrong in ('0', '-1', 'abc', '999'):
            self.assertEqual(self.page(history_page=wrong).status_code, 200)

    def test_more_jobs_do_not_mean_more_queries(self):
        def queries():
            with CaptureQueriesContext(connection) as context:
                self.page()
            return len(context)
        self.job(30, 40)
        one = queries()
        for i in range(4):
            Review.objects.create(job=self.job(30, 40, days_ago=i + 2), customer=self.customer, rating=5, comment='Good')
        self.assertEqual(queries(), one)

    def test_the_admin_sees_the_time_too(self):
        self.job(120, 75), self.job(), self.job(status=Job.ASSIGNED)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('accounts_admin:handyman_profile', args=[self.handyman.pk]))
        self.assertEqual(sorted(j['time'] for j in page.context['handyman']['history']),
                         ['-', '3 h 15 min over 2 visits', 'Time not recorded'])
        self.assertContains(page, '<th>Time taken</th>')

