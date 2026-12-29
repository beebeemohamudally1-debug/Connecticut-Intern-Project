"""Integration coverage for automatic work-report warnings and safe late submission."""
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import IntegrityError, OperationalError
from django.test import Client, TestCase, override_settings
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from archive.models import ArchiveEntry
from payments.completion import JobCompletion

from .models import Job, ProgressReport, TimeLog, VisitAttempt
from .report_warnings import missing_report_dates


@override_settings(ARCHIVE_AUTOMATIC=False)
class MissingReportTests(TestCase):
    tz = ZoneInfo('Indian/Mauritius')
    now = datetime(2026, 12, 28, 12, tzinfo=tz)

    @classmethod
    def setUpTestData(cls):
        create = get_user_model().objects.create_user
        cls.handyman = create('reports_worker', role='handyman')
        cls.other = create('reports_other', role='handyman')
        cls.customer = create('reports_customer', role='customer')
        cls.admin = create('reports_admin', role='admin', is_staff=True)
        cls.job = Job.objects.create(handyman=cls.handyman, customer=cls.customer,
                                     service_name='Plumbing', description='Repair tap',
                                     address='Test address', status=Job.IN_PROGRESS)

    def setUp(self):
        self.enterContext(timezone.override(self.tz))
        current_time = patch('django.utils.timezone.now', return_value=self.now)
        current_time.start()
        self.addCleanup(current_time.stop)

    def visit(self, days=1, job=None, start_hour=9, end_hour=10):
        job = job or self.job
        start = (self.now - timedelta(days=days)).replace(hour=start_hour)
        return TimeLog.objects.create(job=job, arrived_at=start,
                                      clocked_out_at=start.replace(hour=end_hour))

    def report(self, days=1, job=None):
        job = job or self.job
        return ProgressReport.objects.create(job=job, author=job.handyman,
                                             report_date=(self.now - timedelta(days=days)).date(),
                                             details='Already recorded', percent_complete=40)

    def late_url(self):
        return reverse('jobs:missing_report', args=[self.job.pk])

    def admin_url(self):
        return reverse('accounts_admin:work_progress_job', args=[self.job.pk])

    def list_url(self):
        return reverse('accounts_admin:work_progress')

    def post_report(self, day=1, **over):
        return self.client.post(self.late_url(), {
            'report_date': (self.now - timedelta(days=day)).date().isoformat(),
            'details': 'Completed repair work', 'percent_complete': '50', **over,
        })

    def completed(self):
        self.job.status = Job.COMPLETED
        self.job.completed_at = self.now
        self.job.save(update_fields=['status', 'completed_at'])
        return JobCompletion.objects.create(job=self.job, deadline=self.now + timedelta(days=3))

    def test_schedule_and_failed_visit_do_not_generate_missing_report(self):
        self.job.scheduled_start = self.now - timedelta(days=3)
        self.job.save(update_fields=['scheduled_start'])
        VisitAttempt.objects.create(job=self.job, status=VisitAttempt.ABSENT,
                                    departed_at=self.now - timedelta(days=2))
        self.assertEqual(missing_report_dates(self.job), [])

    def test_filter_and_detail_keep_other_statuses_and_manual_flag(self):
        self.visit(days=3)
        self.visit(days=1)
        self.report(days=3)
        self.job.status = Job.ON_HOLD
        self.job.is_flagged = True
        self.job.flag_reason = 'Manual review needed'
        self.job.save(update_fields=['status', 'is_flagged', 'flag_reason'])
        other = Job.objects.create(handyman=self.handyman, customer=self.customer,
                                   service_name='Electrical', status=Job.ON_HOLD)
        self.client.force_login(self.admin)
        response = self.client.get(self.list_url(), {'report_status': 'missing', 'status': 'on_hold'})
        self.assertEqual([r['record'].pk for r in response.context['page']['jobs']], [self.job.pk])
        self.assertNotContains(response, other.reference)
        self.assertContains(response, 'Missing report (1)')
        self.assertContains(response, 'On Hold')
        detail = self.client.get(self.admin_url())
        self.assertEqual(detail.context['job']['missing_report_dates'], [(self.now - timedelta(days=1)).date()])
        self.assertContains(detail, 'Missing daily report (1)')
        self.assertContains(detail, '27 Dec 2026')
        self.assertContains(detail, 'Manual review needed')
        self.job.refresh_from_db()
        self.assertTrue(self.job.is_flagged)

    def test_filter_before_paginating_and_preserves_query(self):
        for _ in range(6):
            job = Job.objects.create(handyman=self.handyman, customer=self.customer,
                                     service_name='Plumbing', status=Job.IN_PROGRESS)
            self.visit(job=job)
        Job.objects.create(handyman=self.handyman, customer=self.customer,
                           service_name='Electrical', status=Job.IN_PROGRESS)
        self.client.force_login(self.admin)
        params = {'report_status': 'missing', 'service': 'Plumbing'}
        first = self.client.get(self.list_url(), params)
        self.assertEqual(first.context['pager'].total, 6)
        self.assertEqual(len(first.context['page']['jobs']), 5)
        self.assertIn('report_status=missing', first.context['pager'].next_url)
        second = self.client.get(self.list_url() + first.context['pager'].next_url)
        self.assertEqual(len(second.context['page']['jobs']), 1)
        self.assertEqual(second.context['pager'].total, 6)

    def test_handyman_can_clear_warning_without_changing_manual_flag(self):
        self.visit()
        self.job.is_flagged = True
        self.job.save(update_fields=['is_flagged'])
        self.client.force_login(self.handyman)
        page_url = reverse('dashboard:job_in_progress') + f'?job=j{self.job.pk}'
        page = self.client.get(page_url)
        self.assertContains(page, 'Submit a missing report')
        response = self.post_report(next=page_url)
        self.assertRedirects(response, page_url, fetch_redirect_response=False)
        report = self.job.reports.get()
        self.assertEqual(report.report_date, (self.now - timedelta(days=1)).date())
        self.assertEqual(report.updated_at, self.now)
        self.assertEqual(report.author, self.handyman)
        self.assertEqual(missing_report_dates(self.job), [])
        page = self.client.get(page_url)
        self.assertNotContains(page, 'Submit a missing report')
        self.job.refresh_from_db()
        self.assertTrue(self.job.is_flagged)
        self.assertEqual(self.job.status, Job.IN_PROGRESS)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.list_url(), {'report_status': 'missing'}).context['pager'].total, 0)

    def test_no_overwriting_and_invalid_dates_or_report_content(self):
        self.visit()
        existing = self.report()
        self.visit(days=2)
        self.client.force_login(self.handyman)
        for data in [
            {'day': 1}, {'day': 0}, {'day': -1}, {'day': 3},
            {'report_date': 'bad-date'}, {'report_date': ''},
            {'day': 2, 'details': '   '}, {'day': 2, 'percent_complete': 101},
            {'day': 2, 'percent_complete': -1},
        ]:
            with self.subTest(data=data):
                self.assertEqual(self.post_report(**data).status_code, 302)
                self.assertEqual(self.job.reports.count(), 1)
        existing.refresh_from_db()
        self.assertEqual(existing.details, 'Already recorded')
        self.assertEqual(existing.percent_complete, 40)
        self.assertEqual(self.post_report(day=2).status_code, 302)
        self.assertEqual(self.post_report(day=2).status_code, 302)
        self.assertEqual(self.job.reports.count(), 2)

    def test_access_controls_and_csrf(self):
        self.visit()
        for user, status in [(self.other, 404), (self.customer, 403), (self.admin, 403)]:
            self.client.force_login(user)
            self.assertEqual(self.post_report().status_code, status)
        self.client.force_login(self.handyman)
        self.assertEqual(self.client.get(self.late_url()).status_code, 405)
        self.assertEqual(self.client.get(self.list_url()).status_code, 403)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.handyman)
        self.assertEqual(csrf_client.post(self.late_url(), {}).status_code, 403)
        self.assertEqual(self.job.reports.count(), 0)

    def test_completed_final_day_can_be_reported_before_review(self):
        self.visit(days=0)
        completion = self.completed()
        self.assertEqual(missing_report_dates(self.job), [self.now.date()])
        self.client.force_login(self.handyman)
        page = self.client.get(reverse('dashboard:job_completed') + f'?job=j{self.job.pk}')
        self.assertContains(page, 'Submit a missing report')
        self.post_report(day=0)
        self.assertEqual(self.job.reports.get().report_date, self.now.date())
        self.assertEqual(missing_report_dates(self.job), [])
        completion.refresh_from_db()
        self.assertIsNone(completion.reviewed_at)

    def test_reviewed_and_archived_records_cannot_be_backfilled(self):
        self.visit()
        completion = self.completed()
        self.client.force_login(self.handyman)
        entry = ArchiveEntry.objects.create(user=self.handyman, kind=ArchiveEntry.JOBS,
                                            object_id=self.job.pk, archived_at=self.now)
        self.assertContains(self.client.get(reverse('jobs:detail', args=[self.job.pk])), 'Unarchive it first')
        self.post_report()
        self.assertEqual(self.job.reports.count(), 0)
        entry.delete()
        completion.reviewed_at = self.now
        completion.reviewed_by = self.admin
        completion.save(update_fields=['reviewed_at', 'reviewed_by'])
        self.post_report()
        self.assertEqual(self.job.reports.count(), 0)

    def test_cancelled_never_warns_and_completion_bounds_open_log(self):
        TimeLog.objects.create(job=self.job, arrived_at=self.now - timedelta(days=4))
        self.job.status = Job.COMPLETED
        self.job.completed_at = self.now - timedelta(days=3)
        self.job.save(update_fields=['status', 'completed_at'])
        JobCompletion.objects.create(job=self.job, deadline=self.now + timedelta(days=3))
        self.assertEqual(missing_report_dates(self.job), [
            (self.now - timedelta(days=4)).date(), (self.now - timedelta(days=3)).date(),
        ])
        self.job.status = Job.CANCELLED
        self.job.save(update_fields=['status'])
        self.assertEqual(missing_report_dates(self.job), [])
        self.client.force_login(self.handyman)
        self.post_report(day=4)
        self.assertFalse(self.job.reports.exists())

    def test_review_clears_active_warning_without_changing_history(self):
        self.visit(days=2)
        self.visit(days=1)
        saved = self.report(days=2)
        completion = self.completed()
        completion.status = JobCompletion.CONFIRMED
        completion.save(update_fields=['status'])
        self.job.is_flagged = True
        self.job.flag_reason = 'Separate manual flag'
        self.job.save(update_fields=['is_flagged', 'flag_reason'])
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.list_url(), {'report_status': 'missing'}), 'Missing report (1)')
        self.assertContains(self.client.get(self.admin_url()), 'Missing daily report (1)')

        completion.review(self.admin, 'Review complete')
        self.assertEqual(self.client.get(self.list_url(), {'report_status': 'missing'}).context['pager'].total, 0)
        detail = self.client.get(self.admin_url())
        self.assertEqual(detail.context['job']['missing_report_dates'], [])
        self.assertNotContains(detail, 'Missing daily report (')
        self.assertContains(detail, 'Separate manual flag')

        self.client.force_login(self.handyman)
        page = self.client.get(reverse('dashboard:job_completed') + f'?job=j{self.job.pk}')
        self.assertNotContains(page, 'Submit a missing report')
        self.assertNotContains(page, 'Missing daily report (')
        self.post_report()
        self.assertEqual(self.job.reports.count(), 1)
        saved.refresh_from_db()
        self.assertEqual(saved.details, 'Already recorded')
        self.assertEqual(self.job.time_logs.count(), 2)
        self.job.refresh_from_db()
        self.assertTrue(self.job.is_flagged)

    def test_legacy_completed_job_without_completion_does_not_warn(self):
        self.visit()
        self.job.status = Job.COMPLETED
        self.job.completed_at = self.now
        self.job.save(update_fields=['status', 'completed_at'])
        self.assertEqual(missing_report_dates(self.job), [])
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.list_url(), {'report_status': 'missing'}).context['pager'].total, 0)
        self.assertEqual(self.client.get(self.admin_url()).context['job']['missing_report_dates'], [])
        self.client.force_login(self.handyman)
        self.post_report()
        self.assertFalse(self.job.reports.exists())

    def test_payout_already_recorded_does_not_warn_even_without_review_timestamp(self):
        from payments.models import Invoice
        from payments.payouts import HandymanPayout

        self.visit()
        self.completed()
        invoice = Invoice.objects.create(number='INV-REPORT-TEST', total_amount=10, due_date=self.now.date())
        HandymanPayout.objects.create(job=self.job, handyman=self.handyman, invoice=invoice,
                                     number='PAY-REPORT-TEST', amount=1, date_paid=self.now.date(),
                                     method='bank_transfer', recorded_by=self.admin)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.list_url(), {'report_status': 'missing'}).context['pager'].total, 0)
        self.assertEqual(self.client.get(self.admin_url()).context['job']['missing_report_dates'], [])
        self.client.force_login(self.handyman)
        self.post_report()
        self.assertFalse(self.job.reports.exists())

    def test_late_entry_updates_last_saved_not_latest_work_date_progress(self):
        self.visit(days=3)
        self.visit(days=2)
        with patch('django.utils.timezone.now', return_value=self.now - timedelta(days=2)):
            newer = self.report(days=2)
        self.client.force_login(self.admin)
        initial = self.client.get(self.admin_url()).context['job']
        self.assertEqual(initial['last_report'], newer.updated_at)
        self.assertEqual(initial['percent'], 40)
        self.client.force_login(self.handyman)
        self.post_report(day=3, percent_complete='25')
        self.client.force_login(self.admin)
        detail = self.client.get(self.admin_url())
        self.assertEqual(detail.context['job']['last_report'], self.now)
        self.assertContains(detail, 'Last report: 28 Dec 2026')
        self.assertEqual(detail.context['job']['percent'], 40)
        self.assertEqual(detail.context['job']['latest_note'], 'Already recorded')
        self.assertEqual(self.client.get(self.list_url()).context['page']['jobs'][0]['percent'], 40)

    def test_contention_and_duplicate_errors_on_both_endpoints(self):
        self.visit()
        self.client.force_login(self.handyman)
        for url, data in [
            (self.late_url(), {'report_date': (self.now - timedelta(days=1)).date().isoformat()}),
            (reverse('jobs:report', args=[self.job.pk]), {}),
        ]:
            for error, expected in [
                (OperationalError('database is locked'), 'The system is busy'),
                (OperationalError('database table is locked: jobs_progressreport'), 'The system is busy'),
                (IntegrityError('UNIQUE constraint failed: jobs_progressreport.job_id, jobs_progressreport.report_date'),
                 'saved in another session'),
            ]:
                with self.subTest(url=url, error=error):
                    self.client.get(reverse('jobs:detail', args=[self.job.pk]))
                    with patch('jobs.models.ProgressReport.save', side_effect=error):
                        response = self.client.post(url, {'details': 'Repair', 'percent_complete': 15, **data})
                    self.assertEqual(response.status_code, 302)
                    feedback = [str(m) for m in get_messages(response.wsgi_request)]
                    self.assertTrue(any(expected in m for m in feedback), feedback)
                    self.assertFalse(any(m.endswith('report saved.') for m in feedback), feedback)
                    self.assertEqual(self.job.reports.count(), 0)
            # The next request succeeds, proving the failed transaction did not poison the connection.
            self.assertEqual(self.client.post(url, {'details': 'Repair', 'percent_complete': 15, **data}).status_code, 302)
            self.assertEqual(self.job.reports.count(), 1)
            self.job.reports.all().delete()
            self.client.get(reverse('jobs:detail', args=[self.job.pk]))

    def test_busy_edit_does_not_change_existing_report(self):
        today = self.report(days=0)
        self.client.force_login(self.handyman)
        with patch('jobs.models.ProgressReport.save', side_effect=OperationalError('database is locked')):
            response = self.client.post(reverse('jobs:report', args=[self.job.pk]),
                                        {'details': 'New progress', 'percent_complete': 80})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(any('The system is busy' in str(m) for m in get_messages(response.wsgi_request)))
        today.refresh_from_db()
        self.assertEqual(today.percent_complete, 40)
        self.assertEqual(today.details, 'Already recorded')
