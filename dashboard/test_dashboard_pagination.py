"""Regression tests for the four independently paginated dashboard lists."""
from datetime import datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequest, ServiceRequestAssignment
from jobs.models import Job
from notifications.models import Notification
from payments.middleware import SESSION_KEY
from payments.models import MaterialPurchaseRequest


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
        for name, expected in [('todo', 14), ('materials', 12), ('upcoming', 12), ('recent', 12)]:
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
        self.assertEqual([task[0] for task in tasks[:2]], ['Start the job today'] * 2)
        self.assertTrue(tasks[0][2].endswith(f'?job=j{self.jobs[0].pk}'))
        self.assertTrue(tasks[1][2].endswith(f'?job=j{self.jobs[1].pk}'))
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
        self.assertEqual(jobs, [job.pk for job in self.jobs])
        self.assertEqual(notices, [n.pk for n in reversed(self.notices)])

    def test_older_offer_links_to_its_inbox_page(self):
        r = self.get_page(todo_page=3)
        task = next(t for t in r.context['todo'] if self.offers[0].service_request.reference in t[1])
        self.assertTrue(task[2].endswith('?new_page=3#new-requests'))
        inbox = self.client.get(task[2])
        self.assertEqual(inbox.status_code, 200)
        self.assertIn(self.offers[0], inbox.context['new'])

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
        for name, total in [('todo', 14), ('materials', 12), ('upcoming', 12), ('recent', 12)]:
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
        self.assertEqual(r.context['upcoming_pagination']['total'], 11)
        self.assertNotContains(r, 'Private other')
        self.assertTrue(all(p.obj.handyman_id == self.handyman.pk for _, p in r.context['materials']))
        self.assertTrue(all(w.job.handyman_id == self.handyman.pk for w in r.context['upcoming']))
        self.assertTrue(all(n.recipient_id == self.handyman.pk for n in r.context['recent']))

    def test_only_handyman_can_open_dashboard(self):
        for user in (self.customer, self.admin):
            self.login(user)
            self.assertEqual(self.client.get(self.url, {'todo_page': 2}).status_code, 403)
