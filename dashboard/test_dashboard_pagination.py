"""Regression tests for the four independently paginated dashboard lists."""
from datetime import datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from archive.models import ArchiveEntry
from bookings.models import ServiceRequest, ServiceRequestAssignment
from jobs.models import Job, ProgressReport, TimeLog, VisitAttempt
from notifications.models import Notification
from payments.middleware import SESSION_KEY
from payments.models import Invoice, MaterialPurchaseRequest
from payments.completion import JobCompletion
from payments.payouts import HandymanPayout


class DashboardPaginationTests(TestCase):
    sections = {'todo': 'todo-h', 'materials': 'mat-h',
                'upcoming': 'next-h', 'recent': 'note-h'}

    @classmethod
    def setUpTestData(cls):
        create = get_user_model().objects.create_user
        cls.handyman = create('dashboard_list_worker', role='handyman')
        cls.other = create('dashboard_list_other', role='handyman')
        cls.empty = create('dashboard_list_empty', role='handyman')
        cls.customer = create('dashboard_list_customer', role='customer')
        cls.admin = create('dashboard_list_admin', role='admin', is_staff=True)
        cls.url = reverse('dashboard:handyman_dashboard')
        cls.today = timezone.make_aware(datetime.combine(timezone.localdate(), time(10)))
        cls.offers, cls.jobs, cls.materials, cls.notices = [], [], [], []
        for i in range(12):
            sr = ServiceRequest.objects.create(customer=cls.customer, service_category=f'Offer {i}')
            cls.offers.append(ServiceRequestAssignment.objects.create(
                service_request=sr, handyman=cls.handyman, status=ServiceRequestAssignment.STATUS_SENT))
            sr = ServiceRequest.objects.create(
                customer=cls.customer, service_category=f'Booked job {i}', status=ServiceRequest.STATUS_BOOKED)
            ServiceRequestAssignment.objects.create(
                service_request=sr, handyman=cls.handyman, status=ServiceRequestAssignment.STATUS_ACCEPTED)
            job = Job.objects.create(
                service_request=sr, customer=cls.customer, handyman=cls.handyman,
                service_name=f'Booked job {i}', address=f'Address {i}',
                scheduled_start=cls.today + timedelta(days=i - 1),
                status=Job.ASSIGNED)
            cls.jobs.append(job)
            cls.materials.append(MaterialPurchaseRequest.objects.create(
                request=sr, handyman=cls.handyman, items=f'Material {i}', estimated_cost=100))
            cls.notices.append(Notification.objects.create(
                recipient=cls.handyman, title=f'Dashboard notice {i}', message='Test'))
        # Equal timestamps are a realistic source of cross-page duplicates if
        # the queries lack a unique secondary ordering.
        ServiceRequestAssignment.objects.filter(handyman=cls.handyman).update(sent_at=cls.today)
        Notification.objects.filter(recipient=cls.handyman).update(created_at=cls.today)
        MaterialPurchaseRequest.objects.filter(handyman=cls.handyman).update(created_at=cls.today)

        other_sr = ServiceRequest.objects.create(customer=cls.customer, service_category='Private other job')
        ServiceRequestAssignment.objects.create(
            service_request=other_sr, handyman=cls.other, status=ServiceRequestAssignment.STATUS_ACCEPTED)
        Job.objects.create(service_request=other_sr, customer=cls.customer, handyman=cls.other,
                           service_name='Private other job', scheduled_start=cls.today)
        MaterialPurchaseRequest.objects.create(
            request=other_sr, handyman=cls.other, items='Private other material', estimated_cost=100)
        Notification.objects.create(recipient=cls.other, title='Private other notice', message='Test')
        other_offer = ServiceRequest.objects.create(customer=cls.customer, service_category='Private other offer')
        ServiceRequestAssignment.objects.create(
            service_request=other_offer, handyman=cls.other, status=ServiceRequestAssignment.STATUS_SENT)

    def login(self, user):
        self.client.force_login(user)
        session = self.client.session
        session[SESSION_KEY] = True  # exercise dashboard, not first-login onboarding
        session.save()

    def setUp(self):
        self.login(self.handyman)

    def get_page(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200)
        return response

    def test_all_four_lists_are_paginated_with_full_totals(self):
        response = self.get_page()
        self.assertEqual(response.context['stats']['new'], 12)
        self.assertEqual(response.context['stats']['active'], 12)
        for name, expected in [('todo', 14), ('materials', 12), ('upcoming', 11), ('recent', 12)]:
            with self.subTest(section=name):
                page = response.context[f'{name}_pagination']
                self.assertEqual(page['total'], expected)
                self.assertEqual((page['start'], page['end']), (1, 5))
                self.assertEqual(len(response.context[name]), 5)
                self.assertEqual(page['page'].number, 1)
        for label in ('To do pagination', 'Materials pagination', 'Booked jobs pagination',
                      'Notifications pagination'):
            self.assertContains(response, 'aria-label="' + label + '"', count=1)

    def test_urgent_work_comes_before_other_tasks(self):
        tasks = self.get_page().context['todo']
        self.assertEqual([task[0] for task in tasks[:2]], ['Start the job today', 'Overdue booked job'])
        self.assertTrue(tasks[0][2].endswith(f'?job=j{self.jobs[1].pk}'))
        self.assertTrue(tasks[1][2].endswith(f'?job=j{self.jobs[0].pk}'))
        self.assertIn((timezone.localdate() - timedelta(days=1)).strftime('%d %b %Y'), tasks[1][1])
        self.assertEqual(tasks[2][0], 'New request to answer')
        self.assertIn(self.offers[-1].service_request.reference, tasks[2][1])

    def test_every_list_exposes_all_records_once_across_pages(self):
        todos, materials, jobs, notices = [], [], [], []
        for i in (1, 2, 3):
            r = self.get_page(todo_page=i, materials_page=i, upcoming_page=i, recent_page=i)
            todos.extend(r.context['todo'])
            materials.extend(p.obj.pk for _, p in r.context['materials'])
            jobs.extend(w.job.pk for w in r.context['upcoming'])
            notices.extend(n.pk for n in r.context['recent'])
        self.assertEqual(len(todos), 14)
        self.assertEqual(len(set(todos)), 14)
        self.assertEqual(materials, [p.pk for p in reversed(self.materials)])
        self.assertEqual(jobs, [job.pk for job in self.jobs[1:]])
        self.assertEqual(notices, [n.pk for n in reversed(self.notices)])

    def test_older_offer_links_to_its_inbox_page(self):
        r = self.get_page(todo_page=3)
        task = next(t for t in r.context['todo'] if self.offers[0].service_request.reference in t[1])
        self.assertTrue(task[2].endswith(f'?request={self.offers[0].service_request_id}#new-requests'))
        inbox = self.client.get(task[2])
        self.assertEqual(inbox.status_code, 200)
        self.assertEqual(inbox.context['new_pagination']['page'].number, 3)
        self.assertIn(self.offers[0], inbox.context['new'])
        # Moving the answered list must keep the resolved pending page.
        url = inbox.context['answered_pagination']['next_url']
        self.assertNotIn('request', parse_qs(urlsplit(url).query))
        moved = self.client.get(reverse('dashboard:job_requests') + url)
        self.assertEqual(moved.context['new_pagination']['page'].number, 3)
        self.assertEqual(moved.context['answered_pagination']['page'].number, 2)
        # Explicit pending-page navigation must no longer force the selection.
        url = moved.context['new_pagination']['previous_url']
        self.assertNotIn('request', parse_qs(urlsplit(url).query))
        moved = self.client.get(reverse('dashboard:job_requests') + url)
        self.assertEqual(moved.context['new_pagination']['page'].number, 2)
        self.assertEqual(moved.context['answered_pagination']['page'].number, 2)

    def test_stable_request_link_follows_new_and_withdrawn_offers(self):
        ServiceRequestAssignment.objects.filter(
            pk__in=[a.pk for a in self.offers[5:]]
        ).update(status=ServiceRequestAssignment.STATUS_WITHDRAWN)
        target = self.offers[0]
        tasks = self.get_page(todo_page=2).context['todo']
        link = next(t[2] for t in tasks if target.service_request.reference in t[1])
        self.assertEqual(link, reverse('dashboard:job_requests') +
                         f'?request={target.service_request_id}#new-requests')

        def assert_current_page(number):
            response = self.client.get(link)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['new_pagination']['page'].number, number)
            self.assertIn(target, response.context['new'])

        assert_current_page(1)
        sr = ServiceRequest.objects.create(customer=self.customer, service_category='Newer offer')
        newer = ServiceRequestAssignment.objects.create(
            service_request=sr, handyman=self.handyman, status=ServiceRequestAssignment.STATUS_SENT)
        ServiceRequestAssignment.objects.filter(pk=newer.pk).update(sent_at=self.today + timedelta(seconds=1))
        assert_current_page(2)
        newer.status = ServiceRequestAssignment.STATUS_WITHDRAWN
        newer.save(update_fields=['status'])
        assert_current_page(1)

    def test_request_selection_ignores_invalid_other_and_non_pending_ids(self):
        other = ServiceRequestAssignment.objects.get(
            handyman=self.other, status=ServiceRequestAssignment.STATUS_SENT)
        non_pending = ServiceRequestAssignment.objects.filter(
            handyman=self.handyman, status=ServiceRequestAssignment.STATUS_ACCEPTED).first()
        for value in ('invalid', '-1', '9' * 40, '999999999', other.service_request_id,
                      non_pending.service_request_id):
            with self.subTest(value=value):
                response = self.client.get(reverse('dashboard:job_requests'), {
                    'request': value, 'new_page': 2, 'answered_page': 2})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context['new_pagination']['page'].number, 2)
                self.assertEqual(response.context['answered_pagination']['page'].number, 2)
                self.assertNotContains(response, 'Private other offer')

    def test_each_navigation_preserves_other_pages_and_period(self):
        params = {'period': 'month', 'todo_page': '2', 'materials_page': '2',
                  'upcoming_page': '2', 'recent_page': '2'}
        r = self.get_page(**params)
        self.assertEqual(r.context['performance']['period'], 'month')
        for name, anchor in self.sections.items():
            url = r.context[f'{name}_pagination']['next_url']
            parts = urlsplit(url)
            expected = dict(params, **{f'{name}_page': '3'})
            self.assertEqual(parse_qs(parts.query), {key: [value] for key, value in expected.items()})
            self.assertEqual(parts.fragment, anchor)
            moved = self.client.get(self.url + url)
            self.assertEqual(moved.status_code, 200)
            self.assertEqual(moved.context['performance']['period'], 'month')
            for section in self.sections:
                self.assertEqual(moved.context[f'{section}_pagination']['page'].number,
                                 3 if section == name else 2)

    def test_period_switch_keeps_list_positions_and_previous_periods(self):
        r = self.get_page(period='last_week', todo_page=3, materials_page=2, upcoming_page=2, recent_page=3)
        self.assertEqual(r.context['performance']['period'], 'last_week')
        self.assertEqual(set(link['key'] for link in r.context['performance_period_links']),
                         {'week', 'last_week', 'month', 'last_month'})
        link = next(link for link in r.context['performance_period_links'] if link['key'] == 'last_month')
        changed = self.client.get(self.url + link['url'])
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.context['performance']['period'], 'last_month')
        for name, position in [('todo', 3), ('materials', 2), ('upcoming', 2), ('recent', 3)]:
            self.assertEqual(changed.context[f'{name}_pagination']['page'].number, position)
        self.assertContains(r, 'aria-current="true">Last week')

    def test_invalid_and_out_of_range_pages_are_safe(self):
        r = self.get_page(period='invalid', todo_page='oops', materials_page=1000,
                          upcoming_page=-1, recent_page='bad')
        for name, position in [('todo', 1), ('materials', 3), ('upcoming', 3), ('recent', 1)]:
            self.assertEqual(r.context[f'{name}_pagination']['page'].number, position)
        self.assertEqual(r.context['performance']['period'], 'week')
        self.assertIn('period=week', r.context['todo_pagination']['next_url'])

    def test_last_page_disables_next_and_counts_range(self):
        r = self.get_page(todo_page=3, materials_page=3, upcoming_page=3, recent_page=3)
        for name, total in [('todo', 14), ('materials', 12), ('upcoming', 11), ('recent', 12)]:
            page = r.context[f'{name}_pagination']
            self.assertEqual((page['start'], page['end']), (11, total))
            self.assertIsNone(page['next_url'])
            self.assertIsNotNone(page['previous_url'])

    def test_empty_dashboard_no_controls_and_single_page(self):
        self.login(self.empty)
        r = self.get_page(todo_page=2, materials_page=9, upcoming_page='?', recent_page=-1)
        for name in self.sections:
            self.assertEqual(r.context[name], [])
            self.assertEqual(r.context[f'{name}_pagination']['total'], 0)
        self.assertNotContains(r, 'class="hc-pagination-nav"')
        for text in ('You are all caught up.', 'No material requests on open jobs.',
                     'No booked jobs coming up.', 'No notifications.'):
            self.assertContains(r, text)
        Notification.objects.create(recipient=self.empty, title='One notice', message='Test')
        r = self.get_page(recent_page=5)
        self.assertContains(r, 'One notice')
        self.assertNotContains(r, 'class="hc-pagination-nav"')
        self.assertEqual(r.context['recent_pagination']['total'], 1)

    def test_scope_and_exclusion_of_closed_jobs(self):
        Job.objects.filter(pk=self.jobs[-1].pk).update(status=Job.COMPLETED, completed_at=timezone.now())
        r = self.get_page(todo_page=3, materials_page=3, upcoming_page=3, recent_page=3)
        self.assertEqual(r.context['materials_pagination']['total'], 11)
        self.assertEqual(r.context['upcoming_pagination']['total'], 10)
        self.assertNotContains(r, 'Private other')
        self.assertTrue(all(p.obj.handyman_id == self.handyman.pk for _, p in r.context['materials']))
        self.assertTrue(all(w.job.handyman_id == self.handyman.pk for w in r.context['upcoming']))
        self.assertTrue(all(n.recipient_id == self.handyman.pk for n in r.context['recent']))

    def test_only_handyman_can_open_dashboard(self):
        for user in (self.customer, self.admin):
            self.login(user)
            self.assertEqual(self.client.get(self.url, {'todo_page': 2}).status_code, 403)


class DashboardTaskTests(TestCase):
    """Dashboard reminders reuse actual recorded work and finalisation rules."""

    @classmethod
    def setUpTestData(cls):
        create = get_user_model().objects.create_user
        cls.worker = create('task_worker', role='handyman')
        cls.other = create('task_other', role='handyman')
        cls.customer = create('task_customer', role='customer')
        cls.admin = create('task_admin', role='admin', is_staff=True)
        cls.url = reverse('dashboard:handyman_dashboard')

    def setUp(self):
        self.client.force_login(self.worker)
        session = self.client.session
        session[SESSION_KEY] = True
        session.save()
        self.now = timezone.make_aware(datetime.combine(timezone.localdate(), time(15)))
        clock = patch('django.utils.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def job(self, status=Job.IN_PROGRESS, handyman=None, **kwargs):
        return Job.objects.create(customer=self.customer, handyman=handyman or self.worker,
                                  service_name='Plumbing', status=status, **kwargs)

    def visit(self, job, days=1):
        start = self.now - timedelta(days=days, hours=2)
        return TimeLog.objects.create(job=job, arrived_at=start,
                                      clocked_out_at=start + timedelta(hours=1))

    def completed_job(self, days=1):
        job = self.job(Job.COMPLETED, completed_at=self.now)
        self.visit(job, days)
        completion = JobCompletion.objects.create(job=job, deadline=self.now + timedelta(days=2))
        return job, completion

    def tasks(self, **params):
        r = self.client.get(self.url, params)
        self.assertEqual(r.status_code, 200)
        return [t for t in r.context['todo'] if t[0].startswith('Submit missing daily report')]

    def test_today_and_future_bookings_while_overdue_stays_in_todo(self):
        yesterday = self.job(Job.ASSIGNED, scheduled_start=self.now - timedelta(days=1))
        today = self.job(Job.ASSIGNED, scheduled_start=self.now - timedelta(hours=4))
        future = self.job(Job.ASSIGNED, scheduled_start=self.now + timedelta(days=1))
        self.job(Job.ASSIGNED)  # no booked date
        r = self.client.get(self.url)
        self.assertEqual([w.job.pk for w in r.context['upcoming']], [today.pk, future.pk])
        self.assertEqual([t[0] for t in r.context['todo']], ['Start the job today', 'Overdue booked job'])
        self.assertIn(yesterday.reference, r.context['todo'][1][1])

    def test_pending_absence_hides_start_tasks_until_review(self):
        blocked_today = self.job(Job.ASSIGNED, scheduled_start=self.now - timedelta(hours=3))
        blocked_overdue = self.job(Job.ASSIGNED, scheduled_start=self.now - timedelta(days=2))
        normal_today = self.job(Job.ASSIGNED, scheduled_start=self.now - timedelta(hours=1))
        normal_overdue = self.job(Job.ASSIGNED, scheduled_start=self.now - timedelta(days=1))
        for job in (blocked_today, blocked_overdue):
            VisitAttempt.objects.create(job=job, status=VisitAttempt.ABSENT,
                                        reported_at=self.now, note='No access')
        VisitAttempt.objects.create(job=normal_today, status=VisitAttempt.TRAVELLING,
                                    departed_at=self.now)
        VisitAttempt.objects.create(job=normal_overdue, status=VisitAttempt.ABSENT,
                                    reviewed_at=self.now, reviewed_by=self.admin)

        def start_tasks():
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200)
            return {t[2]: t[0] for t in response.context['todo']
                    if t[0] in ('Start the job today', 'Overdue booked job')}

        def job_url(job):
            return reverse('dashboard:assigned_jobs') + f'?job=j{job.pk}'

        expected = {job_url(normal_today): 'Start the job today',
                    job_url(normal_overdue): 'Overdue booked job'}
        self.assertEqual(start_tasks(), expected)
        VisitAttempt.objects.filter(job__in=(blocked_today, blocked_overdue)).update(
            reviewed_at=self.now, reviewed_by=self.admin)
        expected[job_url(blocked_today)] = 'Start the job today'
        expected[job_url(blocked_overdue)] = 'Overdue booked job'
        self.assertEqual(start_tasks(), expected)

    def test_in_progress_text_does_not_claim_clocked_in(self):
        self.job(Job.IN_PROGRESS)
        self.job(Job.ON_HOLD)
        r = self.client.get(self.url)
        self.assertEqual(r.context['stats']['in_progress'], 2)
        self.assertContains(r, 'Started or on hold')
        self.assertNotContains(r, '<small>Clocked in</small>', html=True)

    def test_missing_report_link_and_reminder_clears_after_real_submission(self):
        job = self.job()
        self.visit(job, days=2)
        self.visit(job, days=1)
        reminders = self.tasks()
        self.assertEqual(len(reminders), 1)
        title, detail, url = reminders[0]
        self.assertEqual(title, 'Submit missing daily reports')
        self.assertIn('2 outstanding work dates', detail)
        self.assertEqual(url, reverse('dashboard:job_in_progress') +
                         f'?job=j{job.pk}#missing-report-heading-{job.pk}')
        self.assertContains(self.client.get(url), 'Submit a missing report')
        for days, remaining in ((2, 1), (1, 0)):
            date = (self.now - timedelta(days=days)).date()
            response = self.client.post(reverse('jobs:missing_report', args=[job.pk]), {
                'report_date': date.isoformat(), 'details': 'Completed work on this date.',
                'percent_complete': 20, 'next': url,
            })
            self.assertEqual(response.status_code, 302)
            self.assertTrue(job.reports.filter(report_date=date, author=self.worker).exists())
            reminders = self.tasks()
            self.assertEqual(len(reminders), 1 if remaining else 0)
            if remaining:
                self.assertIn('1 outstanding work date', reminders[0][1])

    def test_on_hold_and_completed_jobs_have_correct_links(self):
        held = self.job(Job.ON_HOLD)
        self.visit(held)
        completed, _ = self.completed_job(days=0)
        links = {t[2] for t in self.tasks()}
        self.assertEqual(links, {
            reverse('dashboard:job_in_progress') + f'?job=j{held.pk}#missing-report-heading-{held.pk}',
            reverse('dashboard:job_completed') + f'?job=j{completed.pk}#missing-report-heading-{completed.pk}',
        })
        for url in links:
            self.assertContains(self.client.get(url), 'Submit a missing report')

    def test_assigned_job_with_recorded_work_links_to_generic_report_form(self):
        job = self.job(Job.ASSIGNED)
        self.visit(job)
        url = self.tasks()[0][2]
        self.assertEqual(url, reverse('jobs:detail', args=[job.pk]) + f'#missing-report-heading-{job.pk}')
        self.assertContains(self.client.get(url), 'Submit a missing report')

    def test_reports_not_due_for_today_no_work_or_other_handyman(self):
        self.visit(self.job(), days=0)  # an ongoing job's report is not yet overdue
        self.job()
        self.visit(self.job(Job.CANCELLED))
        self.visit(self.job(handyman=self.other))
        recorded = self.job()
        self.visit(recorded)
        ProgressReport.objects.create(job=recorded, author=self.worker,
                                      report_date=(self.now - timedelta(days=1)).date(),
                                      details='Already done', percent_complete=30)
        self.assertEqual(self.tasks(), [])

    def test_finalised_reviewed_paid_and_archived_jobs_do_not_have_tasks(self):
        legacy = self.job(Job.COMPLETED, completed_at=self.now)
        self.visit(legacy)  # no completion record
        reviewed, completion = self.completed_job()
        completion.reviewed_at = self.now
        completion.reviewed_by = self.admin
        completion.save(update_fields=['reviewed_at', 'reviewed_by'])
        paid, _ = self.completed_job()
        invoice = Invoice.objects.create(number='INV-TASK-TEST', total_amount=10, due_date=self.now.date())
        HandymanPayout.objects.create(
            job=paid, handyman=self.worker, invoice=invoice, number='PAY-TASK-TEST',
            amount=1, date_paid=self.now.date(), method='bank_transfer', recorded_by=self.admin)
        archived, _ = self.completed_job()
        ArchiveEntry.objects.create(user=self.worker, kind=ArchiveEntry.JOBS,
                                    object_id=archived.pk, archived_at=self.now)
        # A completed job can also be hidden by its archived parent request.
        parent = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_COMPLETED)
        archived_parent = self.job(Job.COMPLETED, service_request=parent, completed_at=self.now)
        self.visit(archived_parent)
        JobCompletion.objects.create(job=archived_parent, deadline=self.now)
        ArchiveEntry.objects.create(user=self.worker, kind=ArchiveEntry.REQUESTS,
                                    object_id=parent.pk, archived_at=self.now)
        self.assertEqual(self.tasks(), [])

    def test_missing_report_tasks_paginate_before_non_job_actions(self):
        jobs = [self.job() for _ in range(7)]
        for job in jobs:
            self.visit(job)
        sr = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.worker)
        first = self.client.get(self.url)
        second = self.client.get(self.url, {'todo_page': 2})
        self.assertEqual(first.context['todo_pagination']['total'], 8)
        self.assertEqual(len(first.context['todo']), 5)
        self.assertTrue(all(t[0] == 'Submit missing daily report' for t in first.context['todo']))
        self.assertEqual([t[0] for t in second.context['todo']],
                         ['Submit missing daily report', 'Submit missing daily report', 'New request to answer'])
