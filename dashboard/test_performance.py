from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequest, ServiceRequestAssignment
from jobs.models import Job, TimeLog
from reviews.models import Review

from .performance import performance_for

User = get_user_model()


class PerformanceTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username='c', email='c@e.com', password='x12345678', role='customer')
        self.h = User.objects.create_user(username='h', email='h@e.com', password='x12345678', role='handyman')
        self.now = timezone.now()

    def sr(self):
        return ServiceRequest.objects.create(customer=self.customer, problem_description='x')

    def job(self, **kw):
        return Job.objects.create(service_request=self.sr(), customer=self.customer, handyman=self.h, **kw)

    def test_nothing_yet_is_none_not_zero(self):
        p = performance_for(self.h)
        self.assertIsNone(p['average_rating'])
        self.assertIsNone(p['response_rate'])
        self.assertIsNone(p['completion_time'])
        self.assertEqual(p['jobs_this_week'], 0)

    def test_jobs_this_week(self):
        today = timezone.localdate()
        monday = timezone.make_aware(timezone.datetime.combine(today - timedelta(days=today.weekday()), timezone.datetime.min.time()))
        self.job(status=Job.ASSIGNED, scheduled_start=monday + timedelta(hours=9))
        self.job(status=Job.COMPLETED, completed_at=monday + timedelta(hours=10))
        self.job(status=Job.ASSIGNED, scheduled_start=monday - timedelta(days=3))     # last week
        self.job(status=Job.CANCELLED, scheduled_start=monday + timedelta(hours=9))   # cancelled
        p = performance_for(self.h, today=today)
        self.assertEqual((p['jobs_this_week'], p['completed_this_week']), (2, 1))

    def test_average_rating_counts_approved_only(self):
        for rating, status in ((5, Review.APPROVED), (4, Review.APPROVED), (1, Review.PENDING)):
            job = self.job(status=Job.COMPLETED, completed_at=self.now)
            Review.objects.create(job=job, customer=self.customer, rating=rating, status=status, comment='Good work')
        p = performance_for(self.h)
        self.assertEqual((p['average_rating'], p['rating_count']), (4.5, 2))

    def test_response_rate_and_time(self):
        for status, minutes in ((ServiceRequestAssignment.STATUS_ACCEPTED, 30), (ServiceRequestAssignment.STATUS_REJECTED, 90),
                                (ServiceRequestAssignment.STATUS_SENT, None), (ServiceRequestAssignment.STATUS_WITHDRAWN, None)):
            a = ServiceRequestAssignment.objects.create(service_request=self.sr(), handyman=self.h, status=status)
            if minutes:
                ServiceRequestAssignment.objects.filter(pk=a.pk).update(
                    sent_at=self.now - timedelta(hours=5), responded_at=self.now - timedelta(hours=5) + timedelta(minutes=minutes))
        p = performance_for(self.h)
        self.assertEqual((p['offered'], p['answered'], p['response_rate']), (3, 2, 67))   # withdrawn does not count
        self.assertEqual(p['response_time'], '1 h 00 min')

    def test_completion_time(self):
        for hours in (2, 4):
            job = self.job(status=Job.COMPLETED, completed_at=self.now)
            TimeLog.objects.create(job=job, arrived_at=self.now - timedelta(hours=hours), clocked_out_at=self.now)
        self.job(status=Job.COMPLETED, completed_at=self.now)                 # no time recorded: left out
        p = performance_for(self.h)
        self.assertEqual((p['completion_time'], p['completion_count']), ('3 h 00 min', 2))

    def test_other_handymans_data_not_counted(self):
        other = User.objects.create_user(username='o', email='o@e.com', password='x12345678', role='handyman')
        Job.objects.create(service_request=self.sr(), customer=self.customer, handyman=other,
                           status=Job.COMPLETED, completed_at=self.now)
        self.assertEqual(performance_for(self.h)['completed_this_week'], 0)

    def test_dashboard_shows_cards(self):
        self.client.force_login(self.h)
        url = reverse('dashboard:handyman_dashboard')
        r = self.client.get(url)
        if r.status_code == 302:            # first visit may redirect to subscriptions
            r = self.client.get(url)
        self.assertContains(r, 'Your performance')
        self.assertContains(r, 'No ratings yet')
