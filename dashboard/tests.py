from django.test import TestCase, RequestFactory
from django.contrib.auth import get_user_model
from django.http import JsonResponse
from jobs.models import Job
from complaints.models import Complaint
from bookings.models import ServiceRequest
from datetime import timedelta
from django.utils import timezone
from bookings.models import Appointment
from payments.models import Quotation, Payment
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from django.urls import reverse
from bookings.models import ServiceRequestAssignment
from .permissions import role_required
from .services import (
    get_admin_dashboard_stats,
    get_recent_activities,
    get_admin_pending_tasks,
    get_admin_payment_details,
)


User = get_user_model()


class DashboardTests(TestCase):

    def setUp(self):
        self.factory = RequestFactory()

        self.customer = User.objects.create_user(
            username='test_customer',
            password='TestPass123!',
            role='customer'
        )

        self.handyman = User.objects.create_user(
            username='test_handyman',
            password='TestPass123!',
            role='handyman'
        )

        self.admin_user = User.objects.create_user(
            username='test_admin',
            password='TestPass123!',
            role='admin',
            is_staff=True
        )

    def test_customer_access(self):
        @role_required('customer')
        def test_view(request):
            return JsonResponse({'success': True})

        request = self.factory.get('/')
        request.user = self.customer

        self.assertEqual(test_view(request).status_code, 200)

    def test_handyman_access(self):
        @role_required('handyman')
        def test_view(request):
            return JsonResponse({'success': True})

        request = self.factory.get('/')
        request.user = self.handyman

        self.assertEqual(test_view(request).status_code, 200)

    def test_admin_access(self):
        @role_required('admin')
        def test_view(request):
            return JsonResponse({'success': True})

        request = self.factory.get('/')
        request.user = self.admin_user

        self.assertEqual(test_view(request).status_code, 200)

    def test_customer_cannot_access_admin(self):
        @role_required('admin')
        def test_view(request):
            return JsonResponse({'success': True})

        request = self.factory.get('/')
        request.user = self.customer

        self.assertEqual(test_view(request).status_code, 403)

    def test_dashboard_counts(self):
        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_customers'], 1)
        self.assertEqual(stats['total_handymen'], 1)
        self.assertEqual(stats['total_admins'], 1)

    def test_inactive_users_not_counted(self):
        User.objects.create_user(
            username='inactive_customer',
            password='TestPass123!',
            role='customer',
            is_active=False
        )

        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_customers'], 1)

    def test_non_staff_admin_role_denied(self):
        user = User.objects.create_user(
            username='fake_admin',
            password='TestPass123!',
            role='admin',
            is_staff=False
        )

        @role_required('admin')
        def test_view(request):
            return JsonResponse({'success': True})

        request = self.factory.get('/')
        request.user = user

        response = test_view(request)

        self.assertEqual(response.status_code, 403)


    def test_job_statistics(self):
        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_jobs'], 0)
        self.assertEqual(stats['assigned_jobs'], 0)
        self.assertEqual(stats['in_progress_jobs'], 0)
        self.assertEqual(stats['completed_jobs'], 0)
        self.assertEqual(stats['cancelled_jobs'], 0)


    def test_complaint_statistics(self):
        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_complaints'], 0)
        self.assertEqual(stats['pending_complaints'], 0)
        self.assertEqual(stats['in_progress_complaints'], 0)
        self.assertEqual(stats['resolved_complaints'], 0)

    
    def test_job_statistics_with_records(self):
        Job.objects.create(
            customer=self.customer,
            handyman=self.handyman,
            service_name='Plumbing',
            description='Fix leaking pipe',
            address='Test Address',
            status=Job.ASSIGNED
        )

        Job.objects.create(
            customer=self.customer,
            handyman=self.handyman,
            service_name='Electrical',
            description='Repair light',
            address='Test Address',
            status=Job.COMPLETED
        )

        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_jobs'], 2)
        self.assertEqual(stats['assigned_jobs'], 1)
        self.assertEqual(stats['completed_jobs'], 1)
        self.assertEqual(stats['in_progress_jobs'], 0)
        self.assertEqual(stats['cancelled_jobs'], 0)


    def test_complaint_statistics_with_records(self):
        job = Job.objects.create(
            customer=self.customer,
            handyman=self.handyman,
            service_name='Plumbing',
            description='Fix leaking pipe',
            address='Test Address',
            status=Job.COMPLETED
        )

        Complaint.objects.create(
            submitted_by=self.customer,
            against=self.handyman,
            job=job,
            subject='Poor workmanship',
            description='The pipe is still leaking.',
            status=Complaint.PENDING
        )

        Complaint.objects.create(
            submitted_by=self.customer,
            against=self.handyman,
            job=job,
            subject='Delayed service',
            description='The repair was delayed.',
            status=Complaint.IN_PROGRESS
        )

        Complaint.objects.create(
            submitted_by=self.customer,
            against=self.handyman,
            job=job,
            subject='Service issue',
            description='The issue has been addressed.',
            status=Complaint.RESOLVED,
            outcome='Complaint investigated and resolved.'
        )

        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_complaints'], 3)
        self.assertEqual(stats['pending_complaints'], 1)
        self.assertEqual(stats['in_progress_complaints'], 1)
        self.assertEqual(stats['resolved_complaints'], 1)


    def test_booking_statistics_with_records(self):
        ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Leaking pipe',
            status='requested'
        )

        ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Electrical',
            problem_description='Broken light',
            status=ServiceRequest.STATUS_REVIEWING
        )

        ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Painting',
            problem_description='Paint bedroom',
            status=ServiceRequest.STATUS_BOOKED
        )

        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_service_requests'], 3)
        self.assertEqual(stats['new_service_requests'], 1)
        self.assertEqual(stats['reviewing_requests'], 1)
        self.assertEqual(stats['booked_requests'], 1)


    def test_appointment_statistics_with_records(self):
        service_request = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Leaking pipe'
        )

        Appointment.objects.create(
            service_request=service_request,
            handyman=self.handyman,
            appointment_type=Appointment.TYPE_INSPECTION,
            appointment_date=timezone.localdate() + timedelta(days=2),
            time_slot='morning',
            status=Appointment.STATUS_CONFIRMED
        )

        Appointment.objects.create(
            service_request=service_request,
            handyman=self.handyman,
            appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=timezone.localdate() + timedelta(days=3),
            time_slot='afternoon',
            status=Appointment.STATUS_PENDING
        )

        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_appointments'], 2)
        self.assertEqual(stats['pending_appointments'], 1)
        self.assertEqual(stats['confirmed_appointments'], 1)
        self.assertEqual(stats['upcoming_appointments'], 1)


    def test_quotation_statistics_with_records(self):
        statuses = [
            Quotation.DRAFT,
            Quotation.SENT,
            Quotation.ACCEPTED,
            Quotation.DECLINED,
        ]

        for index, status in enumerate(statuses):
            service_request = ServiceRequest.objects.create(
                customer=self.customer,
                service_category='Plumbing',
                problem_description=f'Test problem {index}'
            )

            Quotation.objects.create(
                request=service_request,
                work_description='Plumbing repair',
                total_amount=Decimal('1500.00'),
                status=status,
                created_by=self.admin_user
            )

        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['total_quotations'], 4)
        self.assertEqual(stats['draft_quotations'], 1)
        self.assertEqual(stats['sent_quotations'], 1)
        self.assertEqual(stats['accepted_quotations'], 1)
        self.assertEqual(stats['declined_quotations'], 1)
        self.assertEqual(stats['awaiting_payment'], 1)
        self.assertEqual(stats['total_payments'], 0)


    def test_payment_statistics_with_records(self):
        service_request = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Fix leaking pipe'
        )

        quotation = Quotation.objects.create(
            request=service_request,
            work_description='Plumbing repair',
            total_amount=Decimal('2500.00'),
            status=Quotation.ACCEPTED,
            created_by=self.admin_user
        )

        # Before payment
        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['awaiting_payment'], 1)
        self.assertEqual(stats['total_payments'], 0)
        self.assertEqual(stats['total_amount_received'], 0)

        # Administrator records full offline payment
        Payment.objects.create(
            quotation=quotation,
            amount=Decimal('2500.00'),
            date_received=timezone.localdate(),
            method='bank_transfer',
            recorded_by=self.admin_user
        )

        # After payment
        stats = get_admin_dashboard_stats()

        self.assertEqual(stats['awaiting_payment'], 0)
        self.assertEqual(stats['total_payments'], 1)
        self.assertEqual(
            stats['total_amount_received'],
            Decimal('2500.00')
        )

    def test_cancelled_request_excluded_from_awaiting_payment(self):
        service_request = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Fix leaking pipe'
        )

        Quotation.objects.create(
            request=service_request,
            work_description='Plumbing repair',
            total_amount=Decimal('2500.00'),
            status=Quotation.ACCEPTED,
            created_by=self.admin_user
        )

        # Initially, the accepted quotation is awaiting payment.
        stats = get_admin_dashboard_stats()
        self.assertEqual(stats['awaiting_payment'], 1)

        # Cancel the service request.
        service_request.status = ServiceRequest.STATUS_CANCELLED
        service_request.save()

        # Cancelled requests must not count as awaiting payment.
        stats = get_admin_dashboard_stats()
        self.assertEqual(stats['awaiting_payment'], 0)
        
    def test_recent_activities_empty(self):
            activities = get_recent_activities()
            self.assertEqual(activities, [])

    def test_recent_service_request_activity(self):
        service_request = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Leaking pipe'
        )

        activities = get_recent_activities()

        self.assertEqual(len(activities), 1)
        self.assertEqual(activities[0]['kind'], 'request')
        self.assertIn(service_request.reference, activities[0]['text'])

    def test_recent_activities_multiple_types(self):
        service_request = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Leaking pipe'
        )

        Quotation.objects.create(
            request=service_request,
            work_description='Repair leaking pipe',
            total_amount=Decimal('1500.00'),
            status=Quotation.SENT,
            created_by=self.admin_user
        )

        job = Job.objects.create(
            customer=self.customer,
            handyman=self.handyman,
            service_name='Plumbing',
            description='Repair leaking pipe',
            address='Test Address',
            status=Job.ASSIGNED
        )

        Complaint.objects.create(
            submitted_by=self.customer,
            against=self.handyman,
            job=job,
            subject='Service issue',
            description='Customer complaint',
            status=Complaint.PENDING
        )

        Appointment.objects.create(
            service_request=service_request,
            handyman=self.handyman,
            appointment_date=timezone.localdate() + timedelta(days=2),
            time_slot='morning',
            status=Appointment.STATUS_PENDING
        )

        activities = get_recent_activities()
        kinds = [activity['kind'] for activity in activities]

        self.assertEqual(len(activities), 4)
        self.assertCountEqual(
            kinds,
            ['request', 'quotation', 'complaint', 'appointment']
        )

    def test_recent_activities_newest_first(self):
        first = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='First request'
        )

        second = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Electrical',
            problem_description='Second request'
        )

        activities = get_recent_activities()

        self.assertEqual(len(activities), 2)
        self.assertIn(second.reference, activities[0]['text'])
        self.assertIn(first.reference, activities[1]['text'])

    def test_recent_activities_limit(self):
        for index in range(12):
            ServiceRequest.objects.create(
                customer=self.customer,
                service_category='Plumbing',
                problem_description=f'Test request {index}'
            )

        activities = get_recent_activities(limit=10)

        self.assertEqual(len(activities), 10)


    def test_recent_payment_activity(self):
        service_request = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Fix leaking pipe'
        )

        quotation = Quotation.objects.create(
            request=service_request,
            work_description='Plumbing repair',
            total_amount=Decimal('2500.00'),
            status=Quotation.ACCEPTED,
            created_by=self.admin_user
        )

        Payment.objects.create(
            quotation=quotation,
            amount=Decimal('2500.00'),
            date_received=timezone.localdate(),
            method='bank_transfer',
            recorded_by=self.admin_user
        )

        activities = get_recent_activities()

        payment_activities = [
            activity for activity in activities
            if activity['kind'] == 'payment'
        ]

        self.assertEqual(len(payment_activities), 1)
        self.assertIn(
            'MUR 2500.00',
            payment_activities[0]['text']
        )


    def test_pending_tasks_empty(self):
        result = get_admin_pending_tasks()

        self.assertEqual(result['tasks'], [])
        self.assertEqual(result['tasks_total'], 0)
        self.assertEqual(result['categories'], [])

    def test_pending_service_request(self):
        ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Leaking pipe',
            status='requested'
        )

        result = get_admin_pending_tasks()

        self.assertEqual(result['tasks_total'], 1)
        self.assertEqual(len(result['tasks']), 1)
        self.assertEqual(
            result['tasks'][0]['title'],
            'New Service Requests'
        )
        self.assertEqual(result['tasks'][0]['count'], 1)

    def test_pending_multiple_categories(self):
        ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Leaking pipe',
            status='requested'
        )

        job = Job.objects.create(
            customer=self.customer,
            handyman=self.handyman,
            service_name='Plumbing',
            description='Fix leaking pipe',
            address='Test Address',
            status=Job.ASSIGNED
        )

        Complaint.objects.create(
            submitted_by=self.customer,
            against=self.handyman,
            job=job,
            subject='Service issue',
            description='Customer complaint',
            status=Complaint.PENDING
        )

        result = get_admin_pending_tasks()

        self.assertEqual(result['tasks_total'], 2)
        self.assertEqual(len(result['tasks']), 2)

        categories = [
            task['cat'] for task in result['tasks']
        ]

        self.assertCountEqual(
            categories,
            ['requests', 'complaints']
        )


    def test_payment_details_empty(self):
        result = get_admin_payment_details()

        self.assertEqual(result['payment_actions'], [])
        self.assertEqual(
            result['payment_summary'][0]['value'],
            0
        )
        self.assertEqual(
            result['payment_summary'][1]['value'],
            0
        )

    def test_payment_details_with_unpaid_quotation(self):
        service_request = ServiceRequest.objects.create(
            customer=self.customer,
            service_category='Plumbing',
            problem_description='Fix leaking pipe'
        )

        quotation = Quotation.objects.create(
            request=service_request,
            work_description='Plumbing repair',
            total_amount=Decimal('2500.00'),
            status=Quotation.ACCEPTED,
            created_by=self.admin_user
        )

        result = get_admin_payment_details()

        self.assertEqual(
            result['payment_summary'][0]['value'],
            1
        )
        self.assertEqual(
            result['payment_summary'][1]['value'],
            Decimal('2500.00')
        )
        self.assertEqual(len(result['payment_actions']), 1)
        self.assertEqual(
            result['payment_actions'][0]['ref'],
            f'Q-{quotation.pk}'
        )

        Payment.objects.create(
            quotation=quotation,
            amount=Decimal('2500.00'),
            date_received=timezone.localdate(),
            method='bank_transfer',
            recorded_by=self.admin_user
        )

        updated = get_admin_payment_details()

        self.assertEqual(updated['payment_actions'], [])
        self.assertEqual(
            updated['payment_summary'][0]['value'],
            0
        )


class HandymanJobRequestsPaginationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            username='pagination_customer',
            password='TestPass123!',
            role='customer',
        )

        cls.handyman = User.objects.create_user(
            username='pagination_handyman',
            password='TestPass123!',
            role='handyman',
        )

        cls.other_handyman = User.objects.create_user(
            username='pagination_other_handyman',
            password='TestPass123!',
            role='handyman',
        )

        cls.url = reverse('dashboard:job_requests')

    def setUp(self):
        self.client.force_login(self.handyman)

    def create_assignments(self, count, status, handyman=None):
        assignments = []

        for index in range(count):
            service_request = ServiceRequest.objects.create(
                customer=self.customer,
                service_category='Plumbing',
                problem_description=f'Pagination request {index}',
            )

            assignment = ServiceRequestAssignment.objects.create(
                service_request=service_request,
                handyman=handyman or self.handyman,
                status=status,
            )

            assignments.append(assignment)

        return assignments

    def test_pending_requests_paginated(self):
        assignments = self.create_assignments(
            12, ServiceRequestAssignment.STATUS_SENT
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['new']), 5)
        self.assertEqual(
            response.context['new_pagination']['total'], 12
        )
        self.assertEqual(
            [a.pk for a in response.context['new']],
            [a.pk for a in reversed(assignments[-5:])],
        )
        self.assertContains(
            response, 'Waiting for your answer (12)'
        )

    def test_pending_requests_second_page(self):
        self.create_assignments(
            12, ServiceRequestAssignment.STATUS_SENT
        )

        response = self.client.get(
            self.url, {'new_page': 2}
        )

        pagination = response.context['new_pagination']

        self.assertEqual(pagination['page'].number, 2)
        self.assertEqual(pagination['start'], 6)
        self.assertEqual(pagination['end'], 10)
        self.assertEqual(len(response.context['new']), 5)

    def test_answered_requests_beyond_previous_limit(self):
        self.create_assignments(
            23, ServiceRequestAssignment.STATUS_ACCEPTED
        )

        response = self.client.get(
            self.url, {'answered_page': 5}
        )

        pagination = response.context['answered_pagination']

        self.assertEqual(pagination['total'], 23)
        self.assertEqual(pagination['page'].number, 5)
        self.assertEqual(len(response.context['answered']), 3)
        self.assertEqual(pagination['start'], 21)
        self.assertEqual(pagination['end'], 23)

    def test_independent_pagination(self):
        self.create_assignments(
            12, ServiceRequestAssignment.STATUS_SENT
        )
        self.create_assignments(
            16, ServiceRequestAssignment.STATUS_ACCEPTED
        )

        response = self.client.get(
            self.url,
            {'new_page': 2, 'answered_page': 3},
        )

        new = response.context['new_pagination']
        answered = response.context['answered_pagination']

        self.assertEqual(new['page'].number, 2)
        self.assertEqual(answered['page'].number, 3)

        new_params = parse_qs(
            urlsplit(new['next_url']).query
        )
        answered_params = parse_qs(
            urlsplit(answered['next_url']).query
        )

        self.assertEqual(new_params['new_page'], ['3'])
        self.assertEqual(new_params['answered_page'], ['3'])

        self.assertEqual(answered_params['new_page'], ['2'])
        self.assertEqual(answered_params['answered_page'], ['4'])
        self.assertContains(response, 'id="new-requests"', count=1)
        self.assertContains(response, 'id="answered-requests"', count=1)

        for pagination, anchor in [
            (new, 'new-requests'),
            (answered, 'answered-requests'),
        ]:
            self.assertEqual(
                urlsplit(pagination['next_url']).fragment, anchor
            )
            self.assertEqual(
                urlsplit(pagination['previous_url']).fragment, anchor
            )

            for link in pagination['links']:
                if not link.get('ellipsis'):
                    self.assertEqual(
                        urlsplit(link['url']).fragment, anchor
                    )

    def test_invalid_page_number(self):
        self.create_assignments(
            12, ServiceRequestAssignment.STATUS_SENT
        )

        response = self.client.get(
            self.url, {'new_page': 'invalid'}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['new_pagination']['page'].number,
            1,
        )

    def test_out_of_range_page_number(self):
        self.create_assignments(
            12, ServiceRequestAssignment.STATUS_SENT
        )

        response = self.client.get(
            self.url, {'new_page': 999}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['new_pagination']['page'].number,
            3,
        )
        self.assertEqual(len(response.context['new']), 2)

    def test_other_handyman_requests_excluded(self):
        self.create_assignments(
            6, ServiceRequestAssignment.STATUS_SENT
        )

        other_assignments = self.create_assignments(
            10,
            ServiceRequestAssignment.STATUS_SENT,
            handyman=self.other_handyman,
        )

        response = self.client.get(self.url)

        self.assertEqual(
            response.context['new_pagination']['total'], 6
        )

        visible_ids = {
            a.pk for a in response.context['new']
        }

        other_ids = {
            a.pk for a in other_assignments
        }

        self.assertTrue(
            visible_ids.isdisjoint(other_ids)
        )

    def test_empty_lists(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['new_pagination']['total'], 0
        )
        self.assertEqual(
            response.context['answered_pagination']['total'], 0
        )
        self.assertContains(response, 'No new requests.')
        self.assertContains(response, 'Nothing answered yet.')
        self.assertNotContains(
            response, 'class="hc-pagination-nav"'
        )

    def test_single_page_hides_navigation(self):
        self.create_assignments(
            3, ServiceRequestAssignment.STATUS_SENT
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['new']), 3)
        self.assertContains(response, 'Showing 1')
        self.assertNotContains(
            response, 'class="hc-pagination-nav"'
        )

    def test_customer_cannot_access_handyman_requests(self):
        self.client.force_login(self.customer)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 403)


class HandymanAssignedJobsPaginationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            username='assigned_customer',
            password='TestPass123!',
            role='customer',
        )

        cls.handyman = User.objects.create_user(
            username='assigned_handyman',
            password='TestPass123!',
            role='handyman',
        )

        cls.other_handyman = User.objects.create_user(
            username='assigned_other_handyman',
            password='TestPass123!',
            role='handyman',
        )

        cls.url = reverse('dashboard:assigned_jobs')

    def setUp(self):
        self.client.force_login(self.handyman)

    def create_jobs(self, count, handyman=None, status=Job.ASSIGNED):
        return [
            Job.objects.create(
                customer=self.customer,
                handyman=handyman or self.handyman,
                service_name=f'Pagination job {index}',
                description='Test job description',
                address='Test Address',
                status=status,
            )
            for index in range(count)
        ]

    def test_assigned_jobs_paginated(self):
        self.create_jobs(12)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['works']), 5)
        self.assertEqual(
            response.context['pagination']['total'], 12
        )
        self.assertEqual(
            response.context['current'],
            response.context['works'][0],
        )

    def test_second_page_selects_first_visible_job(self):
        self.create_jobs(12)

        response = self.client.get(self.url, {'page': 2})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['page'].number, 2
        )
        self.assertEqual(len(response.context['works']), 5)
        self.assertEqual(
            response.context['current'],
            response.context['works'][0],
        )

    def test_direct_job_link_opens_correct_page(self):
        self.create_jobs(12)

        from dashboard.handyman_work import work_for

        works = work_for(
            self.handyman,
            statuses={'none', 'assigned'},
        )

        target = works[7]

        response = self.client.get(
            self.url, {'job': target.key}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['page'].number, 2
        )
        self.assertEqual(
            response.context['current'].key, target.key
        )
        self.assertIn(
            target.key,
            [w.key for w in response.context['works']],
        )

    def test_pagination_links_remove_selected_job(self):
        jobs = self.create_jobs(12)

        response = self.client.get(
            self.url,
            {'job': f'j{jobs[0].pk}'},
        )

        pagination = response.context['pagination']

        self.assertContains(response, 'id="assigned-jobs"', count=1)

        for link in pagination['links']:
            if not link.get('ellipsis'):
                parsed = urlsplit(link['url'])
                params = parse_qs(parsed.query)

                self.assertNotIn('job', params)
                self.assertIn('page', params)
                self.assertEqual(parsed.fragment, 'assigned-jobs')

    def test_other_handyman_jobs_excluded(self):
        self.create_jobs(6)

        other_jobs = self.create_jobs(
            10, handyman=self.other_handyman
        )

        response = self.client.get(
            self.url,
            {'job': f'j{other_jobs[0].pk}'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['total'], 6
        )
        self.assertEqual(
            response.context['current'].job.handyman_id,
            self.handyman.pk,
        )

    def test_other_job_statuses_excluded(self):
        self.create_jobs(6)
        self.create_jobs(3, status=Job.IN_PROGRESS)
        self.create_jobs(3, status=Job.COMPLETED)
        self.create_jobs(3, status=Job.CANCELLED)

        response = self.client.get(self.url)

        self.assertEqual(
            response.context['pagination']['total'], 6
        )

    def test_empty_assigned_jobs(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['total'], 0
        )
        self.assertIsNone(response.context['current'])
        self.assertContains(response, 'No assigned jobs.')

    def test_accepted_requests_without_jobs_included(self):
        for index in range(7):
            service_request = ServiceRequest.objects.create(
                customer=self.customer,
                service_category='Plumbing',
                problem_description=f'Accepted request {index}',
            )

            ServiceRequestAssignment.objects.create(
                service_request=service_request,
                handyman=self.handyman,
                status=ServiceRequestAssignment.STATUS_ACCEPTED,
            )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['total'], 7
        )
        self.assertEqual(len(response.context['works']), 5)
        self.assertIsNone(response.context['current'].job)


class HandymanWorkPagesPaginationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            username='workpages_customer',
            password='TestPass123!',
            role='customer',
        )

        cls.handyman = User.objects.create_user(
            username='workpages_handyman',
            password='TestPass123!',
            role='handyman',
        )

        cls.other_handyman = User.objects.create_user(
            username='workpages_other_handyman',
            password='TestPass123!',
            role='handyman',
        )

    def setUp(self):
        self.client.force_login(self.handyman)

    def create_jobs(self, count, status, handyman=None):
        return [
            Job.objects.create(
                customer=self.customer,
                handyman=handyman or self.handyman,
                service_name=f'Work pagination job {index}',
                description='Test job description',
                address='Test Address',
                status=status,
            )
            for index in range(count)
        ]

    def test_in_progress_pagination(self):
        self.create_jobs(12, Job.IN_PROGRESS)

        response = self.client.get(
            reverse('dashboard:job_in_progress'),
            {'page': 2},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['works']), 5)
        self.assertEqual(
            response.context['pagination']['total'], 12
        )
        self.assertEqual(
            response.context['pagination']['page'].number, 2
        )
        self.assertEqual(
            response.context['current'],
            response.context['works'][0],
        )

    def test_in_progress_direct_job_selection(self):
        self.create_jobs(12, Job.IN_PROGRESS)

        from dashboard.handyman_work import work_for

        works = work_for(
            self.handyman,
            statuses={'in_progress'},
        )

        target = works[8]

        response = self.client.get(
            reverse('dashboard:job_in_progress'),
            {'job': target.key},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['page'].number, 2
        )
        self.assertEqual(
            response.context['current'].key, target.key
        )
        self.assertIn('report_form', response.context)
        self.assertIn('evidence_form', response.context)
        self.assertIn('complete_form', response.context)
        self.assertIn('logs', response.context)

    def test_in_progress_status_and_ownership(self):
        self.create_jobs(7, Job.IN_PROGRESS)
        self.create_jobs(3, Job.ASSIGNED)
        self.create_jobs(3, Job.COMPLETED)
        self.create_jobs(3, Job.CANCELLED)

        other_jobs = self.create_jobs(
            5, Job.IN_PROGRESS, self.other_handyman
        )

        response = self.client.get(
            reverse('dashboard:job_in_progress'),
            {'job': f'j{other_jobs[0].pk}'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['total'], 7
        )

        for work in response.context['works']:
            self.assertEqual(
                work.job.handyman_id, self.handyman.pk
            )
            self.assertEqual(
                work.job.status, Job.IN_PROGRESS
            )

    def test_empty_in_progress(self):
        response = self.client.get(
            reverse('dashboard:job_in_progress')
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['current'])
        self.assertEqual(
            response.context['pagination']['total'], 0
        )
        self.assertContains(response, 'No job in progress.')

    def test_completed_jobs_pagination(self):
        self.create_jobs(13, Job.COMPLETED)

        response = self.client.get(
            reverse('dashboard:job_completed'),
            {'page': 3},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['works']), 3)
        self.assertEqual(
            response.context['pagination']['total'], 13
        )
        self.assertEqual(
            response.context['pagination']['start'], 11
        )
        self.assertEqual(
            response.context['pagination']['end'], 13
        )

    def test_completed_direct_job_selection(self):
        self.create_jobs(12, Job.COMPLETED)

        first_response = self.client.get(
            reverse('dashboard:job_completed'),
            {'page': 2},
        )

        target = first_response.context['works'][2]

        response = self.client.get(
            reverse('dashboard:job_completed'),
            {'job': target.key},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['page'].number, 2
        )
        self.assertEqual(
            response.context['current'].key, target.key
        )
        self.assertIn('review', response.context)
        self.assertIn('reports', response.context)
        self.assertIn('photos', response.context)
        self.assertIn('hours', response.context)

    def test_completed_status_and_ownership(self):
        self.create_jobs(7, Job.COMPLETED)
        self.create_jobs(3, Job.IN_PROGRESS)
        self.create_jobs(3, Job.ASSIGNED)
        self.create_jobs(3, Job.CANCELLED)

        other_jobs = self.create_jobs(
            5, Job.COMPLETED, self.other_handyman
        )

        response = self.client.get(
            reverse('dashboard:job_completed'),
            {'job': f'j{other_jobs[0].pk}'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['pagination']['total'], 7
        )

        for work in response.context['works']:
            self.assertEqual(
                work.job.handyman_id, self.handyman.pk
            )
            self.assertEqual(
                work.job.status, Job.COMPLETED
            )

    def test_empty_completed_jobs(self):
        response = self.client.get(
            reverse('dashboard:job_completed')
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context['current'])
        self.assertEqual(
            response.context['pagination']['total'], 0
        )
        self.assertContains(response, 'No completed jobs yet.')

    def test_work_pages_pagination_links(self):
        pages = [
            (
                'dashboard:job_in_progress',
                Job.IN_PROGRESS,
                'in-progress-jobs',
            ),
            (
                'dashboard:job_completed',
                Job.COMPLETED,
                'completed-jobs',
            ),
        ]

        for route, status, anchor in pages:
            with self.subTest(route=route):
                jobs = self.create_jobs(12, status)

                response = self.client.get(
                    reverse(route),
                    {'job': f'j{jobs[0].pk}'},
                )

                pagination = response.context['pagination']

                self.assertContains(
                    response, f'id="{anchor}"', count=1
                )

                for link in pagination['links']:
                    if not link.get('ellipsis'):
                        parsed = urlsplit(link['url'])
                        params = parse_qs(parsed.query)

                        self.assertNotIn('job', params)
                        self.assertIn('page', params)
                        self.assertEqual(parsed.fragment, anchor)

    def test_customer_cannot_access_work_pages(self):
        self.client.force_login(self.customer)

        for route in [
            'dashboard:job_in_progress',
            'dashboard:job_completed',
        ]:
            with self.subTest(route=route):
                response = self.client.get(reverse(route))
                self.assertEqual(response.status_code, 403)
