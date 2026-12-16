from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse

from notifications.models import Notification
from payments.test_service_quotation import ServiceFlowBase

from .models import InspectionRequest, ServiceRequest, ServiceRequestAssignment
from .services import INSPECTION_REASON_MAX, request_inspection

User = get_user_model()


class InspectionBase(ServiceFlowBase):
    """The base gives admin, customer, handyman and a request the handyman accepted."""

    def setUp(self):
        super().setUp()
        self.req.status = ServiceRequest.STATUS_ASSIGNED
        self.req.save(update_fields=['status'])
        self.assignment = ServiceRequestAssignment.objects.get(service_request=self.req, handyman=self.handyman)
        self.url = reverse('bookings:handyman_request_inspection', args=[self.assignment.pk])


class ServiceTests(InspectionBase):
    def test_creates_request_and_tells_admin_and_customer(self):
        inspection = request_inspection(self.req, self.handyman, '  Pipe is behind the wall ')
        self.assertEqual((inspection.reason, inspection.status), ('Pipe is behind the wall', 'requested'))
        admin_note = Notification.objects.get(recipient=self.admin, title='Inspection requested')
        self.assertEqual(admin_note.url, reverse('bookings:admin_request_detail', args=[self.req.pk]))
        self.assertTrue(Notification.objects.filter(recipient=self.customer,
                                                    title='The handyman needs to inspect your job').exists())

    def test_blank_reason_rejected(self):
        for reason in ('', '   ', None):
            with self.assertRaises(ValidationError):
                request_inspection(self.req, self.handyman, reason)
        self.assertFalse(InspectionRequest.objects.exists())

    def test_too_long_reason_rejected_not_cut(self):
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'x' * (INSPECTION_REASON_MAX + 1))
        request_inspection(self.req, self.handyman, 'x' * INSPECTION_REASON_MAX)
        self.assertEqual(len(InspectionRequest.objects.get().reason), INSPECTION_REASON_MAX)

    def test_handyman_who_did_not_accept_rejected(self):
        other = User.objects.create_user('h2', password='x', role='handyman')
        ServiceRequestAssignment.objects.create(service_request=self.req, handyman=other, status='rejected')
        for who in (other, User.objects.create_user('h3', password='x', role='handyman')):
            with self.assertRaises(ValidationError):
                request_inspection(self.req, who, 'Need to see it')
        self.assignment.status = 'sent'
        self.assignment.save()
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Need to see it')
        self.assertFalse(InspectionRequest.objects.exists())

    def test_duplicate_rejected(self):
        request_inspection(self.req, self.handyman, 'First')
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Second')
        self.assertEqual(InspectionRequest.objects.count(), 1)

    def test_request_with_a_quotation_rejected(self):
        self.submit()
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Need to see it')

    def test_request_not_assigned_rejected(self):
        self.req.status = ServiceRequest.STATUS_BOOKED
        self.req.save(update_fields=['status'])
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Need to see it')


class ViewTests(InspectionBase):
    def test_handyman_posts_and_goes_back_to_the_same_page(self):
        self.client.force_login(self.handyman)
        r = self.client.post(self.url, {'reason': 'Pipe is behind the wall',
                                        'next': reverse('dashboard:job_requests') + '?answered_page=2'})
        self.assertRedirects(r, reverse('dashboard:job_requests') + '?answered_page=2')
        self.assertEqual(InspectionRequest.objects.get().handyman, self.handyman)

    def test_outside_next_is_ignored(self):
        self.client.force_login(self.handyman)
        r = self.client.post(self.url, {'reason': 'Pipe', 'next': 'https://evil.example/'})
        self.assertRedirects(r, reverse('dashboard:job_requests'))

    def test_blank_reason_shows_error_and_saves_nothing(self):
        self.client.force_login(self.handyman)
        r = self.client.post(self.url, {'reason': ' '}, follow=True)
        self.assertContains(r, 'Say why you need to inspect the job.')
        self.assertFalse(InspectionRequest.objects.exists())

    def test_another_handymans_assignment_is_404(self):
        other = User.objects.create_user('h2', password='x', role='handyman')
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.url, {'reason': 'Pipe'}).status_code, 404)
        self.assertFalse(InspectionRequest.objects.exists())

    def test_non_handyman_cannot_post(self):
        for user in (self.customer, self.admin):
            self.client.force_login(user)
            self.client.post(self.url, {'reason': 'Pipe'})
            self.assertFalse(InspectionRequest.objects.exists())

    def test_get_not_allowed(self):
        self.client.force_login(self.handyman)
        self.assertEqual(self.client.get(self.url).status_code, 405)


class PageTests(InspectionBase):
    def test_job_requests_shows_only_my_inspection(self):
        page = reverse('dashboard:job_requests')
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(page), 'Request inspection')
        # another handyman's request on the same job must not show as mine
        other = User.objects.create_user('h2', password='x', role='handyman')
        InspectionRequest.objects.create(service_request=self.req, handyman=other, reason='Theirs')
        self.assertContains(self.client.get(page), 'Request inspection')
        self.client.post(self.url, {'reason': 'Mine'})
        self.assertContains(self.client.get(page), 'Inspection: Requested')

    def test_no_button_once_a_quotation_exists(self):
        self.submit()
        self.client.force_login(self.handyman)
        self.assertNotContains(self.client.get(reverse('dashboard:job_requests')), 'Request inspection')

    def test_admin_request_page_lists_the_inspection(self):
        request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        self.client.force_login(self.admin)
        r = self.client.get(reverse('bookings:admin_request_detail', args=[self.req.pk]))
        self.assertContains(r, '<h2>Inspection Request</h2>', count=1)
        self.assertContains(r, 'Pipe is behind the wall', count=1)
        self.assertContains(r, '<dd>Requested</dd>', count=1)