
from django.test import TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model
from .services import notify_admins, notify_user
from bookings.models import ServiceRequest
from django.db import transaction
from .models import Notification
from complaints.models import Complaint
from complaints.signals import complaint_submitted
from notifications.models import Notification


User = get_user_model()


class NotificationTests(TestCase):

    def setUp(self):
        self.admin_user = User.objects.create_user(
            username='admin_test',
            password='TestPass123!',
            role='admin',
            is_staff=True
        )

        self.customer = User.objects.create_user(
            username='customer_test',
            password='TestPass123!',
            role='customer'
        )

        self.other_admin = User.objects.create_user(
            username='other_admin',
            password='TestPass123!',
            role='admin',
            is_staff=True
        )

        self.notification = Notification.objects.create(
            recipient=self.admin_user,
            notification_type='service_request',
            title='New Service Request',
            message='A customer submitted a request.'
        )

    def test_notification_created(self):
        self.assertEqual(
            Notification.objects.count(), 1
        )
        self.assertFalse(self.notification.is_read)

    def test_admin_can_view_notifications(self):
        self.client.force_login(self.admin_user)

        response = self.client.get(
            reverse('notifications:notification_list')
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(response.json()['notifications']), 1
        )

    def test_unread_count(self):
        self.client.force_login(self.admin_user)

        response = self.client.get(
            reverse('notifications:unread_count')
        )

        self.assertEqual(
            response.json()['unread_count'], 1
        )

    def test_mark_as_read(self):
        self.client.force_login(self.admin_user)

        response = self.client.post(
            reverse(
                'notifications:mark_as_read',
                args=[self.notification.id]
            )
        )

        self.notification.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.notification.is_read)

    def test_mark_all_as_read(self):
        self.client.force_login(self.admin_user)

        Notification.objects.create(
            recipient=self.admin_user,
            title='Second Notification',
            message='Another event.'
        )

        response = self.client.post(
            reverse('notifications:mark_all_as_read')
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Notification.objects.filter(
                recipient=self.admin_user,
                is_read=False
            ).count(),
            0
        )

    def test_customer_can_view_own_notifications(self):
        notification = notify_user(
            recipient=self.customer,
            notification_type='quotation',
            title='New Quotation',
            message='Your quotation is ready.'
        )

        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('notifications:my_notification_list')
        )

        self.assertEqual(response.status_code, 200)

        notifications = response.json()['notifications']

        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]['id'], notification.id)

    def test_other_admin_cannot_read_notification(self):
        self.client.force_login(self.other_admin)

        response = self.client.post(
            reverse(
                'notifications:mark_as_read',
                args=[self.notification.id]
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_anonymous_user_cannot_access(self):
        response = self.client.get(
            reverse('notifications:notification_list')
        )

        self.assertEqual(response.status_code, 302)

    def test_get_cannot_mark_notification_read(self):
        self.client.force_login(self.admin_user)

        response = self.client.get(
            reverse(
                'notifications:mark_as_read',
                args=[self.notification.id]
            )
        )

        self.assertEqual(response.status_code, 405)

        self.notification.refresh_from_db()
        self.assertFalse(self.notification.is_read)


    def test_notify_all_admins(self):
        notifications = notify_admins(
            notification_type='service_request',
            title='New Service Request',
            message='A new request has been submitted.'
        )

        self.assertEqual(len(notifications), 2)

        self.assertTrue(
            Notification.objects.filter(
                recipient=self.admin_user,
                title='New Service Request'
            ).exists()
        )

        self.assertTrue(
            Notification.objects.filter(
                recipient=self.other_admin,
                title='New Service Request'
            ).exists()
        )

    def test_customer_does_not_receive_admin_notification(self):
        notify_admins(
            notification_type='complaint',
            title='New Complaint',
            message='A complaint was submitted.'
        )

        self.assertFalse(
            Notification.objects.filter(
                recipient=self.customer
            ).exists()
        )

    def test_inactive_admin_does_not_receive_notification(self):
        self.other_admin.is_active = False
        self.other_admin.save(update_fields=['is_active'])

        notifications = notify_admins(
            notification_type='job',
            title='Job Completed',
            message='A handyman completed a job.'
        )

        self.assertEqual(len(notifications), 1)
        self.assertEqual(
            notifications[0].recipient_id,
            self.admin_user.id
        )

    def test_superuser_can_access_notifications(self):
        superuser = User.objects.create_superuser(
            username='superuser_test',
            password='TestPass123!'
        )

        self.client.force_login(superuser)

        response = self.client.get(
            reverse('notifications:notification_list')
        )

        self.assertEqual(response.status_code, 200)

    def test_handyman_can_view_own_notifications(self):
        handyman = User.objects.create_user(
            username='handyman_test',
            password='TestPass123!',
            role='handyman'
        )

        notification = notify_user(
            recipient=handyman,
            notification_type='job',
            title='New Job Assigned',
            message='You have been assigned a new job.'
        )

        self.client.force_login(handyman)

        response = self.client.get(
            reverse('notifications:my_notification_list')
        )

        self.assertEqual(response.status_code, 200)
        notifications = response.json()['notifications']

        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0]['id'], notification.id)

    def test_customer_cannot_read_admin_notification(self):
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse(
                'notifications:mark_my_notification_read',
                args=[self.notification.id]
            )
        )

        self.assertEqual(response.status_code, 404)

        self.notification.refresh_from_db()
        self.assertFalse(self.notification.is_read)

    def test_customer_mark_all_only_affects_own_notifications(self):
        notification = notify_user(
            recipient=self.customer,
            notification_type='quotation',
            title='New Quotation',
            message='Your quotation is ready.'
        )

        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('notifications:mark_my_notifications_read')
        )

        self.assertEqual(response.status_code, 200)

        notification.refresh_from_db()
        self.notification.refresh_from_db()

        self.assertTrue(notification.is_read)
        self.assertFalse(self.notification.is_read)

    def test_inactive_user_does_not_receive_notification(self):
        self.customer.is_active = False
        self.customer.save(update_fields=['is_active'])

        notification = notify_user(
            recipient=self.customer,
            notification_type='job',
            title='Job Update',
            message='Your job has been updated.'
        )

        self.assertIsNone(notification)


class ComplaintNotificationSignalTests(TestCase):

    def setUp(self):
        self.admin_user = User.objects.create_user(
            username='complaint_admin_test',
            password='TestPass123!',
            role='admin',
            is_staff=True
        )

        self.other_admin = User.objects.create_user(
            username='complaint_other_admin',
            password='TestPass123!',
            role='admin',
            is_staff=True
        )

        self.customer = User.objects.create_user(
            username='complaint_customer_test',
            password='TestPass123!',
            role='customer'
        )

    def test_complaint_submission_notifies_admins(self):
        complaint = Complaint(
            pk=123,
            reference='CMP-123'
        )

        with self.captureOnCommitCallbacks(execute=True):
            complaint_submitted.send(
                sender=Complaint,
                complaint=complaint
            )

        notifications = Notification.objects.filter(
            title='New Complaint Submitted'
        )

        self.assertEqual(notifications.count(), 2)

        expected_url = reverse(
            'complaints:detail',
            kwargs={'pk': 123}
        )

        for notification in notifications:
            self.assertEqual(notification.url, expected_url)
            self.assertFalse(notification.is_read)

        self.assertEqual(
            set(notifications.values_list('recipient_id', flat=True)),
            {self.admin_user.pk, self.other_admin.pk}
        )

        self.assertFalse(
            Notification.objects.filter(
                recipient=self.customer
            ).exists()
        )


class ServiceRequestNotificationSignalTests(TestCase):

    def setUp(self):
        self.admin = User.objects.create_user(
            username='service_admin_test',
            password='TestPass123!',
            role='admin',
            is_staff=True
        )

        self.customer = User.objects.create_user(
            username='service_customer_test',
            password='TestPass123!',
            role='customer'
        )

    def test_new_service_request_notifies_admin(self):
        with self.captureOnCommitCallbacks(execute=True):
            service_request = ServiceRequest.objects.create(
                customer=self.customer,
                service_category='Plumbing',
                problem_description='Leaking kitchen tap',
                status='requested'
            )

        notifications = Notification.objects.filter(
            notification_type='service_request'
        )

        self.assertEqual(notifications.count(), 1)

        notification = notifications.first()

        self.assertEqual(notification.recipient, self.admin)
        self.assertEqual(notification.title, 'New Service Request')
        self.assertIn(service_request.reference, notification.message)
        self.assertIn('Plumbing', notification.message)
        self.assertFalse(notification.is_read)

        self.assertFalse(
            Notification.objects.filter(
                recipient=self.customer
            ).exists()
        )

    def test_updating_service_request_does_not_notify_again(self):
        with self.captureOnCommitCallbacks(execute=True):
            service_request = ServiceRequest.objects.create(
                customer=self.customer,
                service_category='Electrical',
                status='requested'
            )

        self.assertEqual(
            Notification.objects.filter(
                notification_type='service_request'
            ).count(),
            1
        )

        with self.captureOnCommitCallbacks(execute=True):
            service_request.status = ServiceRequest.STATUS_REVIEWING
            service_request.save()

        self.assertEqual(
            Notification.objects.filter(
                notification_type='service_request'
            ).count(),
            1
        )

    def test_cancelled_request_does_not_notify_admin(self):
        with self.captureOnCommitCallbacks(execute=True):
            ServiceRequest.objects.create(
                customer=self.customer,
                service_category='Cleaning',
                status=ServiceRequest.STATUS_CANCELLED
            )

        self.assertFalse(
            Notification.objects.filter(
                notification_type='service_request'
            ).exists()
        )

    def test_rolled_back_request_does_not_notify_admin(self):
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    ServiceRequest.objects.create(
                        customer=self.customer,
                        service_category='Painting',
                        status='requested'
                    )
                    raise ValueError('Simulated rollback')
            except ValueError:
                pass

        self.assertFalse(
            Notification.objects.filter(
                notification_type='service_request'
            ).exists()
        )

class HandymanNotificationsPaginationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.handyman = User.objects.create_user(
            username='pagination_handyman',
            password='TestPass123!',
            role='handyman'
        )

        cls.other_handyman = User.objects.create_user(
            username='pagination_other',
            password='TestPass123!',
            role='handyman'
        )

        cls.customer = User.objects.create_user(
            username='pagination_customer',
            password='TestPass123!',
            role='customer'
        )

    def setUp(self):
        self.client.force_login(self.handyman)
        self.url = reverse('dashboard:notifications')

    def create_notifications(
        self, count, kind='job', is_read=False,
        recipient=None, title=None
    ):
        return [
            Notification.objects.create(
                recipient=recipient or self.handyman,
                notification_type=kind,
                title=title or f'Notification {i}',
                message=f'Test message {i}',
                is_read=is_read
            )
            for i in range(count)
        ]

    def test_first_page(self):
        items = self.create_notifications(12)

        res = self.client.get(self.url)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            [n['id'] for n in res.context['notifications']],
            [n.pk for n in reversed(items[-5:])]
        )
        self.assertEqual(res.context['pagination']['total'], 12)
        self.assertEqual(res.context['unread_count'], 12)

    def test_second_page(self):
        items = self.create_notifications(12)

        res = self.client.get(self.url, {'page': 2})

        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            [n['id'] for n in res.context['notifications']],
            [n.pk for n in list(reversed(items))[5:10]]
        )

    def test_last_page(self):
        self.create_notifications(12)

        res = self.client.get(self.url, {'page': 3})

        self.assertEqual(len(res.context['notifications']), 2)
        self.assertEqual(res.context['pagination']['start'], 11)
        self.assertEqual(res.context['pagination']['end'], 12)

    def test_unread_filter_across_pages(self):
        self.create_notifications(12)
        self.create_notifications(8, is_read=True)

        res = self.client.get(
            self.url, {'filter': 'unread', 'page': 2}
        )

        self.assertEqual(res.context['pagination']['total'], 12)
        self.assertEqual(res.context['unread_count'], 12)
        self.assertEqual(len(res.context['notifications']), 5)

        self.assertTrue(
            all(not n['is_read']
                for n in res.context['notifications'])
        )

    def test_appointment_filter(self):
        self.create_notifications(
            7, kind='job', title='Appointment confirmed'
        )
        self.create_notifications(8, kind='job')

        res = self.client.get(
            self.url, {'filter': 'appointment'}
        )

        self.assertEqual(res.context['pagination']['total'], 7)
        self.assertEqual(res.context['unread_count'], 15)

        self.assertTrue(
            all(n['kind'] == 'appointment'
                for n in res.context['notifications'])
        )

    def test_job_filter_excludes_appointments(self):
        self.create_notifications(8, kind='job')
        self.create_notifications(
            4, kind='job', title='Appointment confirmed'
        )

        res = self.client.get(
            self.url, {'filter': 'job'}
        )

        self.assertEqual(res.context['pagination']['total'], 8)

        self.assertTrue(
            all(n['kind'] == 'job'
                for n in res.context['notifications'])
        )

    def test_complaint_filter(self):
        self.create_notifications(7, kind='complaint')
        self.create_notifications(8, kind='job')

        res = self.client.get(
            self.url, {'filter': 'complaint', 'page': 2}
        )

        self.assertEqual(res.context['pagination']['total'], 7)
        self.assertEqual(len(res.context['notifications']), 2)
        self.assertEqual(res.context['unread_count'], 15)

    def test_pagination_links_preserve_filter(self):
        self.create_notifications(12, kind='complaint')

        res = self.client.get(
            self.url, {'filter': 'complaint'}
        )

        pagination = res.context['pagination']

        self.assertIn(
            'filter=complaint', pagination['next_url']
        )
        self.assertIn('page=2', pagination['next_url'])
        self.assertTrue(
            pagination['next_url'].endswith('#notification-list')
        )
        self.assertContains(res, 'id="notification-list"', count=1)

        for link in pagination['links']:
            if 'url' in link:
                self.assertTrue(
                    link['url'].endswith('#notification-list')
                )

    def test_invalid_page_and_filter(self):
        self.create_notifications(12)

        res = self.client.get(
            self.url,
            {'filter': 'invalid', 'page': 'invalid'}
        )

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context['active_filter'], 'all')
        self.assertEqual(
            res.context['pagination']['page'].number, 1
        )

        res = self.client.get(self.url, {'page': 999})

        self.assertEqual(
            res.context['pagination']['page'].number, 3
        )

    def test_mark_read_updates_global_count(self):
        items = self.create_notifications(12)

        res = self.client.post(
            reverse(
                'notifications:mark_my_notification_read',
                args=[items[0].pk]
            )
        )

        self.assertEqual(res.status_code, 200)

        res = self.client.get(
            self.url, {'filter': 'unread'}
        )

        self.assertEqual(res.context['unread_count'], 11)
        self.assertEqual(res.context['pagination']['total'], 11)

    def test_mark_all_updates_every_page(self):
        self.create_notifications(12)
        self.create_notifications(
            3, recipient=self.other_handyman
        )

        res = self.client.post(
            reverse(
                'notifications:mark_my_notifications_read'
            )
        )

        self.assertEqual(res.status_code, 200)

        res = self.client.get(
            self.url, {'filter': 'unread'}
        )

        self.assertEqual(res.context['unread_count'], 0)
        self.assertEqual(res.context['pagination']['total'], 0)

        self.assertEqual(
            Notification.objects.filter(
                recipient=self.other_handyman,
                is_read=False
            ).count(), 3
        )

    def test_other_users_notifications_excluded(self):
        self.create_notifications(7)

        other_items = self.create_notifications(
            10, recipient=self.other_handyman
        )

        res = self.client.get(self.url)

        self.assertEqual(res.context['pagination']['total'], 7)
        self.assertEqual(res.context['unread_count'], 7)

        res = self.client.post(
            reverse(
                'notifications:mark_my_notification_read',
                args=[other_items[0].pk]
            )
        )

        self.assertEqual(res.status_code, 404)

    def test_empty_notifications(self):
        res = self.client.get(self.url)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.context['pagination']['total'], 0)
        self.assertEqual(res.context['unread_count'], 0)
        self.assertContains(res, 'Nothing to show here.')

    def test_single_page_hides_pagination_navigation(self):
        self.create_notifications(3)

        res = self.client.get(self.url)

        self.assertNotContains(
            res, 'aria-label="Notifications pagination"'
        )

    def test_customer_cannot_access_handyman_notifications(self):
        self.client.force_login(self.customer)

        res = self.client.get(self.url)

        self.assertEqual(res.status_code, 403)
