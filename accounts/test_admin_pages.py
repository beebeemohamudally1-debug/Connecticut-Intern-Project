"""Admin portal lists: every list is cut into pages by the server (accounts/paging.py), and the search and
filters work on the server, so they look through every row, not only the page on screen."""
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile, ProviderDocument, User
from accounts.paging import PAGE_SIZE
from bookings.models import Appointment, ServiceRequest
from complaints.models import Complaint
from jobs.models import Job, ProgressReport, WorkEvidence
from notifications.models import Notification
from payments.models import Penalty
from reviews.models import Review
from services.models import Service, ServiceCategory, Skill

MORE = PAGE_SIZE + 2          # enough rows for two pages


class AdminPagesBase(TestCase):
    def setUp(self):
        mk = User.objects.create_user
        self.admin = mk('adm', password='x', role='admin', is_staff=True)
        self.ann = mk('ann', password='x', role='customer', first_name='Ann', last_name='Lee')
        self.bob = mk('bob', password='x', role='handyman', first_name='Bob', last_name='Ray')
        self.client.force_login(self.admin)

    def get(self, name, *args, **params):
        return self.client.get(reverse(name, args=args), params)

    def job(self, n=0, **over):
        data = dict(customer=self.ann, handyman=self.bob, service_name='Plumbing', description='Tap',
                    address='Road')
        data.update(over)
        return Job.objects.create(**data)


class PagerSharedTests(AdminPagesBase):
    def test_summary_and_links(self):
        for i in range(MORE):
            mk = User.objects.create_user
            mk(f'c{i}', password='x', role='customer')
        response = self.get('accounts_admin:users')
        pager = response.context['pager']
        self.assertEqual(len(response.context['page']['users']), PAGE_SIZE)
        self.assertEqual(pager.total, MORE + 2)                     # + ann and bob
        self.assertContains(response, f'Showing 1–{PAGE_SIZE} of {MORE + 2} accounts')
        self.assertContains(response, 'href="?page=2"')

    def test_plural_and_custom_nouns(self):
        from accounts.paging import _plural
        self.assertEqual((_plural('activity'), _plural('day'), _plural('quotation')),
                         ('activities', 'days', 'quotations'))


class UsersAndSearchTests(AdminPagesBase):
    def test_users_filters(self):
        response = self.get('accounts_admin:users', role='handyman')
        self.assertEqual([u['name'] for u in response.context['page']['users']], ['Bob Ray'])
        response = self.get('accounts_admin:users', q='ann lee')
        self.assertEqual([u['name'] for u in response.context['page']['users']], ['Ann Lee'])
        self.assertContains(self.get('accounts_admin:users', status='suspended'), 'No accounts match your search.')

    def test_search_groups_have_their_own_pages(self):
        for i in range(MORE):
            User.objects.create_user(f'smith{i}', password='x', role='customer', last_name='Smith')
        response = self.get('accounts_admin:search', q='smith')
        users = response.context['page']['groups'][0]
        self.assertEqual((users['count'], len(users['rows'])), (MORE, PAGE_SIZE))
        page2 = self.get('accounts_admin:search', q='smith', users_page=2)
        self.assertEqual(len(page2.context['page']['groups'][0]['rows']), MORE - PAGE_SIZE)
        self.assertContains(response, 'href="?q=smith&amp;users_page=2#users"')

    def test_customer_requests_are_paged(self):
        for _ in range(MORE):
            ServiceRequest.objects.create(customer=self.ann)
        response = self.get('accounts_admin:customer_detail', self.ann.pk)
        self.assertEqual(len(response.context['customer']['requests']), PAGE_SIZE)
        self.assertEqual(response.context['customer']['counts']['submitted'], MORE)   # totals still count all
        page2 = self.get('accounts_admin:customer_detail', self.ann.pk, requests_page=2)
        self.assertEqual(len(page2.context['customer']['requests']), MORE - PAGE_SIZE)

    def test_handyman_job_history_shows_every_job(self):
        HandymanProfile.objects.create(user=self.bob)
        for _ in range(MORE):
            self.job()
        response = self.get('accounts_admin:handyman_profile', self.bob.pk)
        self.assertEqual(response.context['history_pager'].total, MORE)       # no longer only the 6 newest
        page2 = self.get('accounts_admin:handyman_profile', self.bob.pk, history_page=2)
        self.assertEqual(len(page2.context['handyman']['history']), MORE - PAGE_SIZE)

    def test_verification_documents_are_paged(self):
        profile = HandymanProfile.objects.create(user=self.bob)
        for i in range(MORE):
            ProviderDocument.objects.create(profile=profile, kind='certificate', file=f'd{i}.pdf',
                                            original_name=f'd{i}.pdf')
        response = self.get('accounts_admin:handyman_verify', self.bob.pk)
        self.assertEqual(len(response.context['applicant']['documents']), PAGE_SIZE)
        self.assertEqual(response.context['docs_pager'].total, MORE)


class RequestsAndAppointmentsTests(AdminPagesBase):
    def test_service_requests_search_and_date(self):
        old = ServiceRequest.objects.create(customer=self.ann, service_category='Painting')
        ServiceRequest.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=60))
        ServiceRequest.objects.create(customer=self.ann, service_category='Plumbing')
        response = self.get('bookings:admin_requests', date='old')
        self.assertEqual([r['service'] for r in response.context['page']['rows']], ['Painting'])
        response = self.get('bookings:admin_requests', service='Plumbing')
        self.assertEqual([r['service'] for r in response.context['page']['rows']], ['Plumbing'])
        self.assertEqual(response.context['page']['stats']['all'], 2)

    def test_appointments_type_and_date(self):
        today = timezone.localdate()
        for days, kind in ((-3, 'service'), (2, 'inspection'), (2, 'service')):
            Appointment.objects.create(service_request=ServiceRequest.objects.create(customer=self.ann),
                                       handyman=self.bob, appointment_type=kind,
                                       appointment_date=today + timedelta(days=days), time_slot='morning')
        rows = self.get('accounts_admin:appointments', type='service', date='upcoming').context['page']['rows']
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(self.get('accounts_admin:appointments', date='past').context['page']['rows']), 1)
        self.assertContains(self.get('accounts_admin:appointments', type='service'),
                            '<input type="hidden" name="type" value="service">', html=True)


class WorkAndComplaintTests(AdminPagesBase):
    def test_work_progress_filters(self):
        self.job(service_name='Painting')
        self.job(service_name='Plumbing')
        response = self.get('accounts_admin:work_progress', service='Painting')
        self.assertEqual([j['service'] for j in response.context['page']['jobs']], ['Painting'])

    def test_daily_reports_and_photos_are_paged(self):
        job = self.job()
        for i in range(MORE):
            report = ProgressReport.objects.create(job=job, author=self.bob, details='Work',
                                                   report_date=timezone.localdate() - timedelta(days=i))
            WorkEvidence.objects.create(job=job, report=report, uploaded_by=self.bob, image=f'p{i}.jpg')
        response = self.get('accounts_admin:work_progress_reports', job.pk)
        self.assertEqual((len(response.context['page']['reports']), response.context['pager'].total),
                         (PAGE_SIZE, MORE))
        response = self.get('accounts_admin:work_progress_evidence', job.pk)
        self.assertEqual(len(response.context['page']['photos']), PAGE_SIZE)
        self.assertContains(response, f'{MORE} photos uploaded')

    def test_complaints_tabs_and_dates(self):
        job = self.job()
        for status in ('pending', 'resolved'):
            Complaint.objects.create(submitted_by=self.ann, against=self.bob, job=job, subject='Late',
                                     description='x', status=status)
        response = self.get('accounts_admin:complaints', status='resolved')
        self.assertEqual([c['status'] for c in response.context['page']['complaints']], ['resolved'])
        self.assertEqual(response.context['page']['stats']['total'], 2)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.assertEqual(len(self.get('accounts_admin:complaints', **{'from': tomorrow}).context['page']['complaints']), 0)


class NotificationsAndReviewsTests(AdminPagesBase):
    def test_notifications_filter_counts_and_pages(self):
        for i in range(MORE):
            Notification.objects.create(recipient=self.admin, title=f'N{i}', message='m', is_read=i % 2 == 0,
                                        notification_type='job')
        response = self.get('accounts_admin:notifications', show='unread')
        self.assertEqual(response.context['counts']['all'], MORE)
        self.assertTrue(all(not n.is_read for n in response.context['notifications']))
        self.assertEqual(response.context['counts']['job'], MORE)
        self.assertEqual(len(self.get('accounts_admin:notifications').context['notifications']), PAGE_SIZE)

    def test_reviews_search(self):
        job = self.job(status=Job.COMPLETED)
        review = Review.objects.create(job=job, customer=self.ann, rating=5, comment='Good')
        response = self.get('reviews:admin_reviews', q=f'fb-{review.pk}')
        self.assertEqual([r.pk for r in response.context['reviews']], [review.pk])
        self.assertContains(self.get('reviews:admin_reviews', q='nobody'), 'Nothing matches that search')

    def test_helpdesk_notification_filter_and_counts(self):
        for i in range(7):
            Notification.objects.create(
                recipient=self.admin,
                title=f'Help Centre Ticket {i}',
                message='Ticket update',
                notification_type='ticket',
                is_read=False,
            )

        for i in range(3):
            Notification.objects.create(
                recipient=self.admin,
                title=f'Job Notification {i}',
                message='Job update',
                notification_type='job',
                is_read=True,
            )

        response = self.get(
            'accounts_admin:notifications',
            show='ticket',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['show'], 'ticket')
        self.assertEqual(response.context['counts']['ticket'], 7)
        self.assertEqual(response.context['counts']['job'], 3)
        self.assertEqual(response.context['counts']['all'], 10)
        self.assertEqual(response.context['unread_count'], 7)

        self.assertEqual(
            len(response.context['notifications']),
            PAGE_SIZE,
        )

        self.assertTrue(
            all(
                n.notification_type == 'ticket'
                for n in response.context['notifications']
            )
        )

        self.assertContains(
            response,
            'class="nt-filter" href="?show=ticket"',
            count=1,
        )

    def test_helpdesk_notification_pagination(self):
        for i in range(PAGE_SIZE + 2):
            Notification.objects.create(
                recipient=self.admin,
                title=f'Ticket {i}',
                message='Help Centre update',
                notification_type='ticket',
            )

        Notification.objects.create(
            recipient=self.admin,
            title='Unrelated job',
            message='Job update',
            notification_type='job',
        )

        first_page = self.get(
            'accounts_admin:notifications',
            show='ticket',
        )

        self.assertEqual(
            first_page.context['pager'].total,
            PAGE_SIZE + 2,
        )

        self.assertIn(
            'show=ticket',
            first_page.context['pager'].next_url,
        )

        second_page = self.get(
            'accounts_admin:notifications',
            show='ticket',
            page=2,
        )

        self.assertEqual(second_page.status_code, 200)
        self.assertEqual(
            len(second_page.context['notifications']),
            2,
        )

        self.assertTrue(
            all(
                n.notification_type == 'ticket'
                for n in second_page.context['notifications']
            )
        )

        self.assertEqual(
            second_page.context['counts']['ticket'],
            PAGE_SIZE + 2,
        )

    def test_helpdesk_notification_filter_excludes_other_users(self):
        from django.contrib.auth import get_user_model

        other_admin = get_user_model().objects.create_user(
            username='other_helpdesk_admin',
            password='TestPass123!',
            role='admin',
            is_staff=True,
        )

        own_notification = Notification.objects.create(
            recipient=self.admin,
            title='My Help Centre ticket',
            message='My ticket update',
            notification_type='ticket',
        )

        Notification.objects.create(
            recipient=other_admin,
            title='Private Help Centre ticket',
            message='Another administrator notification',
            notification_type='ticket',
        )

        response = self.get(
            'accounts_admin:notifications',
            show='ticket',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['counts']['ticket'], 1)

        self.assertEqual(
            [n.pk for n in response.context['notifications']],
            [own_notification.pk],
        )

        self.assertNotContains(
            response,
            'Private Help Centre ticket',
        )

class SkillsServicesReportsTests(AdminPagesBase):
    def test_skills_filters(self):
        cat = ServiceCategory.objects.create(name='Wood')
        Skill.objects.create(name='Carving', category=cat)
        Skill.objects.create(name='Loose', is_active=False)
        self.assertEqual([r['name'] for r in self.get('accounts_admin:skills', category='-').context['page']['rows']],
                         ['Loose'])
        self.assertEqual([r['name'] for r in self.get('accounts_admin:skills', status='active').context['page']['rows']],
                         ['Carving'])

    def test_manage_services_filters_and_pages(self):
        cat = ServiceCategory.objects.create(name='Garden zone')
        for i in range(MORE):
            Service.objects.create(category=cat, name=f'Hedge {i}')
        response = self.get('accounts_admin:manage_services', category=str(cat.pk))
        self.assertEqual((len(response.context['services']), response.context['pager'].total), (PAGE_SIZE, MORE))
        self.assertEqual(self.get('accounts_admin:manage_services', q='hedge 3').context['pager'].total, 1)
        self.assertEqual(self.get('accounts_admin:manage_services', status='inactive').context['pager'].total, 0)

    def test_report_prints_every_job(self):
        for _ in range(MORE):
            self.job()
        response = self.get('reports:job_summary')
        jobs = response.context['jobs']
        self.assertEqual(len(jobs), MORE)                               # every row is sent, for printing
        self.assertEqual(sum(1 for j in jobs if not j.off_page), PAGE_SIZE)   # one page shown on screen
        self.assertContains(response, 'class="is-off"')

    def test_dashboard_activities_are_paged(self):
        for _ in range(12):
            ServiceRequest.objects.create(customer=self.ann)
        response = self.get('dashboard:admin_dashboard')
        self.assertEqual(response.context['activities_pager'].total, 12)      # no longer stops at 10
        self.assertEqual(len(response.context['activities']), PAGE_SIZE)

    def test_pending_tasks_and_payments_are_paged(self):
        tasks = [{'key': 'requests', 'cat': f'c{i}', 'title': f'T{i}', 'text': 'x', 'count': 1, 'url': '#'}
                 for i in range(MORE)]
        pending = {'tasks': tasks, 'tasks_total': MORE,
                   'categories': [{'key': t['cat'], 'name': t['title'], 'count': 1} for t in tasks]}
        payments = {'payment_summary': [], 'payments_url': '#',
                    'payment_actions': [{'ref': f'Q-{i}', 'customer': 'Ann', 'amount': 1, 'issue': 'x',
                                         'status': 'Awaiting payment', 'tone': 'warning', 'action': 'Review'}
                                        for i in range(MORE)]}
        from unittest import mock
        with mock.patch('dashboard.views.get_admin_pending_tasks', return_value=pending), \
             mock.patch('dashboard.views.get_admin_payment_details', return_value=payments):
            response = self.get('dashboard:admin_dashboard')
            self.assertEqual((len(response.context['tasks']), response.context['tasks_pager'].total), (PAGE_SIZE, MORE))
            self.assertContains(response, 'href="?tasks_page=2#panel-pending"')
            one = self.get('dashboard:admin_dashboard', tasks='c3')
            self.assertEqual([t['cat'] for t in one.context['tasks']], ['c3'])
            self.assertEqual(len(self.get('dashboard:admin_dashboard', pay_page=2).context['payment_actions']),
                             MORE - PAGE_SIZE)
            self.assertEqual(self.get('dashboard:admin_dashboard', tasks='nope').context['chosen_tasks'], 'all')

    def test_finance_lists_are_paged(self):
        for _ in range(MORE):
            Penalty.objects.create(user=self.bob, reason=Penalty.MISSED_APPOINTMENT, amount=500, issued_by=self.admin)
        response = self.get('payments:penalty_list')
        self.assertEqual((len(response.context['penalties']), response.context['pager'].total), (PAGE_SIZE, MORE))
        for name in ('payments:invoice_list', 'payments:refund_list', 'payments:subscription_list',
                     'payments:payout_list'):
            self.assertEqual(self.get(name).status_code, 200)

    def test_payout_job_lists_have_their_own_pages(self):
        for n in range(MORE):
            self.job(n, status='completed')
        response = self.get('payments:payout_list')
        self.assertEqual((len(response.context['waiting']), response.context['waiting_pager'].total), (PAGE_SIZE, MORE))
        self.assertContains(response, 'href="?waiting_page=2#waiting"')
        second = self.get('payments:payout_list', waiting_page=2, status='paid')
        self.assertEqual(len(second.context['waiting']), MORE - PAGE_SIZE)
        self.assertEqual(second.context['status'], 'paid')
