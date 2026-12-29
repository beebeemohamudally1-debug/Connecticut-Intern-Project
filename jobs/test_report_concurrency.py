"""Exercise the two report POST handlers with separate concurrent DB sessions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages.storage.cookie import CookieStorage
from django.db import connection, connections
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Job, ProgressReport, TimeLog
from .views import submit_missing_report, submit_report


@override_settings(ARCHIVE_AUTOMATIC=False)
class SimultaneousReportTests(TransactionTestCase):
    def setUp(self):
        create = get_user_model().objects.create_user
        self.handyman = create('concurrent_reports_worker', role='handyman')
        self.customer = create('concurrent_reports_customer', role='customer')
        self.job = Job.objects.create(handyman=self.handyman, customer=self.customer,
                                      service_name='Plumbing', status=Job.IN_PROGRESS)
        self.now = timezone.localtime(timezone.now()).replace(hour=12)
        start = self.now - timedelta(days=1, hours=1)
        TimeLog.objects.create(job=self.job, arrived_at=start,
                               clocked_out_at=start + timedelta(minutes=30))

    def burst(self, late):
        view = submit_missing_report if late else submit_report
        url = reverse('jobs:missing_report' if late else 'jobs:report', args=[self.job.pk])
        payload = {'details': 'Fixed tap', 'percent_complete': '30',
                   'report_date': (self.now.date() - timedelta(days=1)).isoformat()}
        start = Barrier(2)
        save_gate = Barrier(2)
        original_save = ProgressReport.save

        def simultaneous_save(report, *args, **kwargs):
            # SQLite does not implement SELECT FOR UPDATE; let both read absence
            # of the report before attempting their first write. On row-locking
            # engines only the outer barrier is used, since the second waits for
            # the parent lock before reaching save().
            save_gate.wait(timeout=10)
            return original_save(report, *args, **kwargs)

        def send(wait=True):
            try:
                request = RequestFactory().post(url, payload)
                request.user = self.handyman
                request._messages = CookieStorage(request)
                if wait:
                    start.wait(timeout=10)
                response = view(request, self.job.pk)
                return response.status_code, [str(m) for m in request._messages]
            finally:
                connections.close_all()

        with patch('django.utils.timezone.now', return_value=self.now):
            with ThreadPoolExecutor(max_workers=2) as pool:
                if connection.vendor == 'sqlite':
                    with patch.object(ProgressReport, 'save', simultaneous_save):
                        futures = [pool.submit(send) for _ in range(2)]
                        outcomes = [future.result(timeout=25) for future in futures]
                else:
                    futures = [pool.submit(send) for _ in range(2)]
                    outcomes = [future.result(timeout=25) for future in futures]

            for status, messages in outcomes:
                self.assertEqual(status, 302, outcomes)
                self.assertTrue(any('saved' in m or 'already exists' in m for m in messages), outcomes)
            count = self.job.reports.count()
            self.assertLessEqual(count, 1, outcomes)
            # Shared-cache SQLite can refuse both read-to-write upgrades. The
            # friendly busy response tells the user to refresh and retry; after
            # contention clears, a valid submission must save successfully.
            if count == 0:
                self.assertTrue(all(any('system is busy' in m for m in msgs)
                                    for _, msgs in outcomes), outcomes)
                status, messages = send(wait=False)
                self.assertEqual(status, 302)
                self.assertTrue(any('saved' in m for m in messages))
            self.assertEqual(self.job.reports.count(), 1)
            report = self.job.reports.get()
            self.assertEqual(report.report_date, self.now.date() - timedelta(days=1 if late else 0))
            self.assertEqual(report.percent_complete, 30)

    def test_two_late_submissions(self):
        self.burst(late=True)

    def test_two_daily_submissions(self):
        self.burst(late=False)
