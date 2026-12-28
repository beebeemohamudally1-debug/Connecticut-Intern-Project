from django.contrib.auth import get_user_model
from django.test import TestCase
from .models import Ticket, TicketMessage
from django.core.exceptions import PermissionDenied, ValidationError
from jobs.models import Job
from .services import create_ticket, reply_to_ticket, close_ticket
from notifications.models import Notification
from datetime import timedelta
from io import StringIO
from django.urls import reverse
from django.core.management import call_command
from django.core.management.base import CommandError
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from helpdesk.models import Ticket, TicketMessage
from helpdesk.services import archive_closed_tickets
User = get_user_model()
PASSWORD = 'Str0ngPass!word'


class TicketModelTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            username='tc1', email='tc1@example.com', password=PASSWORD, role='customer')
        self.handyman = User.objects.create_user(
            username='th1', email='th1@example.com', password=PASSWORD, role='handyman')

    def make(self, **kwargs):
        data = {'opened_by': self.customer, 'subject': 'My payment is missing'}
        data.update(kwargs)
        return Ticket.objects.create(**data)

    def test_reference_is_created_automatically(self):
        first, second = self.make(), self.make()
        self.assertRegex(first.reference, r'^HLP-\d+$')
        self.assertNotEqual(first.reference, second.reference)

    def test_a_new_ticket_is_open_and_needs_an_administrator(self):
        ticket = self.make()
        self.assertEqual(ticket.status, Ticket.OPEN)
        self.assertTrue(ticket.needs_admin)
        self.assertIn(ticket, Ticket.objects.needing_admin())

    def test_tickets_are_never_deleted(self):
        ticket = self.make()
        with self.assertRaises(RuntimeError):
            ticket.delete()
        with self.assertRaises(RuntimeError):
            Ticket.objects.all().delete()
        self.assertTrue(Ticket.objects.filter(pk=ticket.pk).exists())

    def test_messages_are_never_deleted(self):
        ticket = self.make()

        message = TicketMessage.objects.create(
            ticket=ticket,
            author=self.customer,
            body='Hello',
        )

        with self.assertRaises(RuntimeError):
            message.delete()

        with self.assertRaises(RuntimeError):
            TicketMessage.objects.filter(pk=message.pk).delete()

        with self.assertRaises(RuntimeError):
            ticket.messages.all().delete()

        self.assertTrue(
            TicketMessage.objects.filter(pk=message.pk).exists()
        )

    def test_messages_are_listed_oldest_first(self):
        ticket = self.make()
        TicketMessage.objects.create(ticket=ticket, author=self.customer, body='first')
        TicketMessage.objects.create(ticket=ticket, author=self.handyman, body='second', from_admin=True)
        self.assertEqual([m.body for m in ticket.messages.all()], ['first', 'second'])

    def test_a_closed_ticket_shows_its_outcome(self):
        ticket = self.make(status=Ticket.CLOSED, outcome=Ticket.DENIED)
        self.assertEqual(ticket.status_label, 'Denied')
        self.assertEqual(self.make(status=Ticket.CLOSED).status_label, 'Closed')

    def test_some_ticket_types_are_for_one_role_only(self):
        self.assertIn('payout', Ticket.CATEGORIES_BY_ROLE['handyman'])
        self.assertNotIn('payout', Ticket.CATEGORIES_BY_ROLE['customer'])
        self.assertIn('no_show', Ticket.CATEGORIES_BY_ROLE['customer'])
        self.assertNotIn('no_show', Ticket.CATEGORIES_BY_ROLE['handyman'])

    def test_reference_remains_unchanged_after_update(self):
        ticket = self.make()
        original_reference = ticket.reference

        ticket.subject = 'Updated subject'
        ticket.save()
        ticket.refresh_from_db()

        self.assertEqual(ticket.reference, original_reference)

    def test_waiting_admin_ticket_needs_administrator(self):
        ticket = self.make(status=Ticket.WAITING_ADMIN)

        self.assertTrue(ticket.needs_admin)
        self.assertIn(ticket, Ticket.objects.needing_admin())

    def test_answered_and_closed_tickets_do_not_need_admin(self):
        for status in (Ticket.ANSWERED, Ticket.CLOSED):
            with self.subTest(status=status):
                ticket = self.make(status=status)

                self.assertFalse(ticket.needs_admin)
                self.assertNotIn(
                    ticket,
                    Ticket.objects.needing_admin(),
                )

class TicketServiceTests(TestCase):

    def setUp(self):
        self.customer = User.objects.create_user(
            username='service_customer',
            email='service_customer@example.com',
            password=PASSWORD,
            role='customer',
        )

        self.handyman = User.objects.create_user(
            username='service_handyman',
            email='service_handyman@example.com',
            password=PASSWORD,
            role='handyman',
        )

        self.admin = User.objects.create_user(
            username='service_admin',
            email='service_admin@example.com',
            password=PASSWORD,
            role='admin',
            is_staff=True,
        )

        self.other_customer = User.objects.create_user(
            username='other_customer',
            email='other_customer@example.com',
            password=PASSWORD,
            role='customer',
        )

    def make_ticket(self, user=None, **kwargs):
        data = {
            'user': user or self.customer,
            'category': 'general',
            'subject': 'Help required',
            'body': 'Please help me with my account.',
        }

        data.update(kwargs)
        return create_ticket(**data)

    def test_customer_can_create_ticket(self):
        ticket = self.make_ticket()

        self.assertEqual(ticket.opened_by, self.customer)
        self.assertEqual(ticket.status, Ticket.OPEN)
        self.assertTrue(ticket.reference.startswith('HLP-'))
        self.assertEqual(ticket.messages.count(), 1)

        message = ticket.messages.first()

        self.assertEqual(message.author, self.customer)
        self.assertFalse(message.from_admin)

    def test_handyman_can_create_ticket(self):
        ticket = self.make_ticket(
            user=self.handyman,
            category='payout',
        )

        self.assertEqual(ticket.opened_by, self.handyman)
        self.assertEqual(ticket.category, 'payout')

    def test_admin_cannot_create_user_ticket(self):
        with self.assertRaises(PermissionDenied):
            self.make_ticket(user=self.admin)

    def test_invalid_role_category_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.make_ticket(category='payout')

        with self.assertRaises(ValidationError):
            self.make_ticket(
                user=self.handyman,
                category='no_show',
            )

        self.assertEqual(Ticket.objects.count(), 0)

    def test_empty_subject_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.make_ticket(subject='   ')

        self.assertEqual(Ticket.objects.count(), 0)

    def test_long_subject_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.make_ticket(subject='x' * 121)

    def test_empty_message_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.make_ticket(body='   ')

        self.assertEqual(Ticket.objects.count(), 0)

    def test_long_message_is_rejected(self):
        with self.assertRaises(ValidationError):
            self.make_ticket(body='x' * 5001)

    def test_admin_reply_changes_status_to_answered(self):
        ticket = self.make_ticket()

        message = reply_to_ticket(
            ticket=ticket,
            user=self.admin,
            body='We are investigating your request.',
        )

        ticket.refresh_from_db()

        self.assertEqual(ticket.status, Ticket.ANSWERED)
        self.assertTrue(message.from_admin)
        self.assertEqual(message.author, self.admin)
        self.assertEqual(ticket.messages.count(), 2)

    def test_user_reply_changes_status_to_waiting_admin(self):
        ticket = self.make_ticket()

        reply_to_ticket(
            ticket=ticket,
            user=self.admin,
            body='Can you provide more information?',
        )

        reply_to_ticket(
            ticket=ticket,
            user=self.customer,
            body='Here are the additional details.',
        )

        ticket.refresh_from_db()

        self.assertEqual(ticket.status, Ticket.WAITING_ADMIN)
        self.assertTrue(ticket.needs_admin)

    def test_user_reply_before_admin_keeps_ticket_open(self):
        ticket = self.make_ticket()

        reply_to_ticket(
            ticket=ticket,
            user=self.customer,
            body='Additional information.',
        )

        ticket.refresh_from_db()

        self.assertEqual(ticket.status, Ticket.OPEN)

    def test_other_customer_cannot_reply(self):
        ticket = self.make_ticket()

        with self.assertRaises(PermissionDenied):
            reply_to_ticket(
                ticket=ticket,
                user=self.other_customer,
                body='Unauthorised reply.',
            )

        self.assertEqual(ticket.messages.count(), 1)

    def test_handyman_cannot_reply_to_customer_ticket(self):
        ticket = self.make_ticket()

        with self.assertRaises(PermissionDenied):
            reply_to_ticket(
                ticket=ticket,
                user=self.handyman,
                body='Unauthorised reply.',
            )

    def test_owner_can_close_ticket(self):
        ticket = self.make_ticket()

        close_ticket(
            ticket=ticket,
            user=self.customer,
        )

        ticket.refresh_from_db()

        self.assertTrue(ticket.is_closed)
        self.assertEqual(ticket.closed_by, self.customer)
        self.assertIsNotNone(ticket.closed_at)
        self.assertEqual(ticket.messages.count(), 1)

    def test_admin_can_resolve_ticket(self):
        ticket = self.make_ticket()

        close_ticket(
            ticket=ticket,
            user=self.admin,
            outcome=Ticket.RESOLVED,
        )

        ticket.refresh_from_db()

        self.assertTrue(ticket.is_closed)
        self.assertEqual(ticket.outcome, Ticket.RESOLVED)
        self.assertEqual(ticket.closed_by, self.admin)

    def test_admin_can_deny_ticket(self):
        ticket = self.make_ticket()

        close_ticket(
            ticket=ticket,
            user=self.admin,
            outcome=Ticket.DENIED,
        )

        ticket.refresh_from_db()

        self.assertTrue(ticket.is_closed)
        self.assertEqual(ticket.outcome, Ticket.DENIED)

    def test_user_cannot_assign_admin_outcome(self):
        ticket = self.make_ticket()

        with self.assertRaises(PermissionDenied):
            close_ticket(
                ticket=ticket,
                user=self.customer,
                outcome=Ticket.RESOLVED,
            )

        ticket.refresh_from_db()
        self.assertFalse(ticket.is_closed)

    def test_other_user_cannot_close_ticket(self):
        ticket = self.make_ticket()

        with self.assertRaises(PermissionDenied):
            close_ticket(
                ticket=ticket,
                user=self.other_customer,
            )

    def test_closed_ticket_cannot_receive_replies(self):
        ticket = self.make_ticket()

        close_ticket(
            ticket=ticket,
            user=self.customer,
        )

        for user in (self.customer, self.admin):
            with self.subTest(user=user):
                with self.assertRaises(ValidationError):
                    reply_to_ticket(
                        ticket=ticket,
                        user=user,
                        body='Reply after closure.',
                    )

        self.assertEqual(ticket.messages.count(), 1)

    def test_closed_ticket_cannot_be_closed_again(self):
        ticket = self.make_ticket()

        close_ticket(
            ticket=ticket,
            user=self.customer,
        )

        with self.assertRaises(ValidationError):
            close_ticket(
                ticket=ticket,
                user=self.admin,
            )

    def test_report_customer_requires_related_job(self):
        with self.assertRaises(ValidationError):
            self.make_ticket(
                user=self.handyman,
                category='report_customer',
            )

        self.assertEqual(Ticket.objects.count(), 0)

    def test_customer_cannot_report_customer(self):
        with self.assertRaises(ValidationError):
            self.make_ticket(
                user=self.customer,
                category='report_customer',
            )

        self.assertEqual(Ticket.objects.count(), 0)

    def test_archived_ticket_cannot_receive_replies(self):
        from django.utils import timezone

        ticket = self.make_ticket()

        close_ticket(
            ticket=ticket,
            user=self.customer,
        )

        ticket.archived_at = timezone.now()
        ticket.save(update_fields=['archived_at'])

        with self.assertRaises(ValidationError):
            reply_to_ticket(
                ticket=ticket,
                user=self.admin,
                body='Reply to archived ticket.',
            )

        self.assertEqual(ticket.messages.count(), 1)

    def test_invalid_admin_outcome_is_rejected(self):
        ticket = self.make_ticket()

        with self.assertRaises(ValidationError):
            close_ticket(
                ticket=ticket,
                user=self.admin,
                outcome='invalid',
            )

        ticket.refresh_from_db()
        self.assertFalse(ticket.is_closed)

    def test_empty_reply_is_rejected(self):
        ticket = self.make_ticket()

        with self.assertRaises(ValidationError):
            reply_to_ticket(
                ticket=ticket,
                user=self.customer,
                body='   ',
            )

        self.assertEqual(ticket.messages.count(), 1)

    def test_long_reply_is_rejected(self):
        ticket = self.make_ticket()

        with self.assertRaises(ValidationError):
            reply_to_ticket(
                ticket=ticket,
                user=self.admin,
                body='x' * 5001,
            )

        self.assertEqual(ticket.messages.count(), 1)

    def test_admin_without_staff_cannot_reply(self):
        ticket = self.make_ticket()

        self.admin.is_staff = False
        self.admin.save(update_fields=['is_staff'])

        with self.assertRaises(PermissionDenied):
            reply_to_ticket(
                ticket=ticket,
                user=self.admin,
                body='Unauthorised administrator reply.',
            )

        self.assertEqual(ticket.messages.count(), 1)

    def test_handyman_can_close_own_ticket(self):
        ticket = self.make_ticket(user=self.handyman)

        close_ticket(
            ticket=ticket,
            user=self.handyman,
        )

        ticket.refresh_from_db()

        self.assertTrue(ticket.is_closed)
        self.assertEqual(ticket.closed_by, self.handyman)
        self.assertIsNotNone(ticket.closed_at)


    def test_customer_ticket_notifies_admin(self):
        ticket = self.make_ticket()

        notifications = Notification.objects.filter(
            notification_type='ticket'
        )

        self.assertEqual(notifications.count(), 1)

        notification = notifications.get()
        self.assertEqual(notification.recipient, self.admin)
        self.assertIn(ticket.reference, notification.message)
        self.assertFalse(notification.is_read)

    def test_handyman_ticket_notifies_admin(self):
        ticket = self.make_ticket(user=self.handyman)

        notifications = Notification.objects.filter(
            notification_type='ticket'
        )

        self.assertEqual(notifications.count(), 1)

        notification = notifications.get()
        self.assertEqual(notification.recipient, self.admin)
        self.assertIn(ticket.reference, notification.message)

    def test_admin_reply_notifies_customer(self):
        ticket = self.make_ticket()

        reply_to_ticket(
            ticket=ticket,
            user=self.admin,
            body='We are reviewing your request.',
        )

        notifications = Notification.objects.filter(
            notification_type='ticket',
            title='Help Centre Ticket Answered',
        )

        self.assertEqual(notifications.count(), 1)

        notification = notifications.get()
        self.assertEqual(notification.recipient, self.customer)
        self.assertIn(ticket.reference, notification.message)

    def test_admin_reply_notifies_handyman(self):
        ticket = self.make_ticket(user=self.handyman)

        reply_to_ticket(
            ticket=ticket,
            user=self.admin,
            body='We are reviewing your request.',
        )

        notifications = Notification.objects.filter(
            notification_type='ticket',
            title='Help Centre Ticket Answered',
        )

        self.assertEqual(notifications.count(), 1)
        self.assertEqual(
            notifications.get().recipient,
            self.handyman,
        )

    def test_customer_reply_notifies_admin(self):
        ticket = self.make_ticket()

        reply_to_ticket(
            ticket=ticket,
            user=self.customer,
            body='Here are more details.',
        )

        notifications = Notification.objects.filter(
            notification_type='ticket',
            title='New Help Centre Ticket Reply',
        )

        self.assertEqual(notifications.count(), 1)
        self.assertEqual(
            notifications.get().recipient,
            self.admin,
        )

    def test_unauthorised_reply_creates_no_notification(self):
        ticket = self.make_ticket()

        before = Notification.objects.filter(
            notification_type='ticket'
        ).count()

        with self.assertRaises(PermissionDenied):
            reply_to_ticket(
                ticket=ticket,
                user=self.other_customer,
                body='Unauthorised reply.',
            )

        self.assertEqual(
            Notification.objects.filter(
                notification_type='ticket'
            ).count(),
            before,
        )

    def test_new_ticket_notification_has_correct_url(self):
        from django.urls import reverse

        ticket = self.make_ticket()

        notification = Notification.objects.get(
            recipient=self.admin,
            notification_type='ticket',
            title='New Help Centre Ticket',
        )

        self.assertEqual(
            notification.url,
            reverse(
                'helpdesk:detail',
                kwargs={'pk': ticket.pk},
            ),
        )

    def test_admin_reply_notification_has_correct_url(self):
        from django.urls import reverse

        ticket = self.make_ticket(user=self.handyman)

        reply_to_ticket(
            ticket=ticket,
            user=self.admin,
            body='We are investigating your report.',
        )

        notification = Notification.objects.get(
            recipient=self.handyman,
            notification_type='ticket',
            title='Help Centre Ticket Answered',
        )

        self.assertEqual(
            notification.url,
            reverse(
                'helpdesk:detail',
                kwargs={'pk': ticket.pk},
            ),
        )

    def test_user_reply_notification_has_correct_url(self):
        from django.urls import reverse

        ticket = self.make_ticket(user=self.handyman)

        reply_to_ticket(
            ticket=ticket,
            user=self.handyman,
            body='Additional information about my report.',
        )

        notification = Notification.objects.get(
            recipient=self.admin,
            notification_type='ticket',
            title='New Help Centre Ticket Reply',
        )

        self.assertEqual(
            notification.url,
            reverse(
                'helpdesk:detail',
                kwargs={'pk': ticket.pk},
            ),
        )


class TicketJobOwnershipTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            username='job_customer',
            password=PASSWORD,
            role='customer',
        )

        cls.other_customer = User.objects.create_user(
            username='job_other_customer',
            password=PASSWORD,
            role='customer',
        )

        cls.handyman = User.objects.create_user(
            username='job_handyman',
            password=PASSWORD,
            role='handyman',
        )

        cls.other_handyman = User.objects.create_user(
            username='job_other_handyman',
            password=PASSWORD,
            role='handyman',
        )

        cls.job = Job.objects.create(
            customer=cls.customer,
            handyman=cls.handyman,
            service_name='Plumbing',
            description='Leaking tap',
            address='12 Royal Road',
        )

        cls.other_job = Job.objects.create(
            customer=cls.other_customer,
            handyman=cls.other_handyman,
            service_name='Painting',
            description='Paint walls',
            address='20 Royal Road',
        )

    def make_ticket(self, user, job=None):
        return create_ticket(
            user=user,
            category='job',
            subject='Question about my job',
            body='I need assistance with this job.',
            job=job,
        )

    def test_customer_can_link_own_job(self):
        ticket = self.make_ticket(
            self.customer,
            self.job,
        )

        self.assertEqual(ticket.job, self.job)
        self.assertEqual(ticket.opened_by, self.customer)
        self.assertEqual(ticket.messages.count(), 1)

    def test_customer_cannot_link_another_customers_job(self):
        with self.assertRaises(PermissionDenied):
            self.make_ticket(
                self.customer,
                self.other_job,
            )

        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(TicketMessage.objects.count(), 0)

    def test_handyman_can_link_assigned_job(self):
        ticket = self.make_ticket(
            self.handyman,
            self.job,
        )

        self.assertEqual(ticket.job, self.job)
        self.assertEqual(ticket.opened_by, self.handyman)
        self.assertEqual(ticket.messages.count(), 1)

    def test_handyman_cannot_link_another_handymans_job(self):
        with self.assertRaises(PermissionDenied):
            self.make_ticket(
                self.handyman,
                self.other_job,
            )

        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(TicketMessage.objects.count(), 0)

    def test_customer_can_create_ticket_without_job(self):
        ticket = create_ticket(
            user=self.customer,
            category='general',
            subject='Account assistance',
            body='I need help with my account.',
        )

        self.assertIsNone(ticket.job)
        self.assertEqual(ticket.messages.count(), 1)

    def test_handyman_can_create_ticket_without_job(self):
        ticket = create_ticket(
            user=self.handyman,
            category='general',
            subject='Account assistance',
            body='I need help with my account.',
        )

        self.assertIsNone(ticket.job)
        self.assertEqual(ticket.messages.count(), 1)

    def test_handyman_can_report_customer(self):
        ticket = create_ticket(
            user=self.handyman,
            category='report_customer',
            subject='Customer misconduct',
            body='I encountered an issue during the job.',
            job=self.job,
        )

        self.assertEqual(ticket.category, 'report_customer')
        self.assertEqual(ticket.opened_by, self.handyman)
        self.assertEqual(ticket.job, self.job)
        self.assertEqual(ticket.job.customer, self.customer)
        self.assertEqual(ticket.status, Ticket.OPEN)
        self.assertEqual(ticket.messages.count(), 1)

    def test_handyman_cannot_report_unrelated_customer(self):
        with self.assertRaises(PermissionDenied):
            create_ticket(
                user=self.handyman,
                category='report_customer',
                subject='Customer misconduct',
                body='Reporting an unrelated customer.',
                job=self.other_job,
            )

        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(TicketMessage.objects.count(), 0)

    def test_reported_customer_cannot_access_report(self):
        from django.urls import reverse

        ticket = create_ticket(
            user=self.handyman,
            category='report_customer',
            subject='Customer misconduct',
            body='Confidential report to admin.',
            job=self.job,
        )

        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('helpdesk:detail', args=[ticket.pk])
        )

        self.assertEqual(response.status_code, 404)

    def test_other_handyman_cannot_access_report(self):
        from django.urls import reverse

        ticket = create_ticket(
            user=self.handyman,
            category='report_customer',
            subject='Customer misconduct',
            body='Confidential report to admin.',
            job=self.job,
        )

        self.client.force_login(self.other_handyman)

        response = self.client.get(
            reverse('helpdesk:detail', args=[ticket.pk])
        )

        self.assertEqual(response.status_code, 404)

    def test_handyman_can_submit_customer_report_from_form(self):
        from django.urls import reverse

        self.client.force_login(self.handyman)

        response = self.client.post(
            reverse('helpdesk:new'),
            {
                'category': 'report_customer',
                'subject': 'Customer misconduct',
                'job': self.job.pk,
                'body': 'Reporting an issue during the job.',
            },
        )

        ticket = Ticket.objects.get(
            category='report_customer'
        )

        self.assertRedirects(
            response,
            reverse('helpdesk:detail', args=[ticket.pk]),
        )

        self.assertEqual(ticket.job, self.job)
        self.assertEqual(ticket.opened_by, self.handyman)

    def test_customer_report_without_job_is_rejected_by_form(self):
        from django.urls import reverse

        self.client.force_login(self.handyman)

        response = self.client.post(
            reverse('helpdesk:new'),
            {
                'category': 'report_customer',
                'subject': 'Customer misconduct',
                'body': 'Report without a related job.',
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('job', response.context['form'].errors)
        self.assertEqual(Ticket.objects.count(), 0)

class TicketArchiveTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.customer = get_user_model().objects.create_user(
            username='archive_customer',
            password='TestPassword123!',
            role='customer',
        )

    def make_ticket(self, status, age_days=None):
        closed_at = None

        if age_days is not None:
            closed_at = timezone.now() - timedelta(
                days=age_days
            )

        return Ticket.objects.create(
            opened_by=self.customer,
            category='general',
            subject='Archive test ticket',
            status=status,
            closed_at=closed_at,
        )

    def test_old_closed_ticket_is_archived(self):
        ticket = self.make_ticket(Ticket.CLOSED, 31)

        count = archive_closed_tickets(retention_days=30)

        ticket.refresh_from_db()

        self.assertEqual(count, 1)
        self.assertIsNotNone(ticket.archived_at)
        self.assertEqual(ticket.status, Ticket.CLOSED)

    def test_recent_closed_ticket_is_not_archived(self):
        ticket = self.make_ticket(Ticket.CLOSED, 10)

        archive_closed_tickets(retention_days=30)

        ticket.refresh_from_db()
        self.assertIsNone(ticket.archived_at)

    def test_active_tickets_are_not_archived(self):
        for status in (
            Ticket.OPEN,
            Ticket.ANSWERED,
            Ticket.WAITING_ADMIN,
        ):
            with self.subTest(status=status):
                ticket = self.make_ticket(status, 60)

                archive_closed_tickets(retention_days=30)

                ticket.refresh_from_db()
                self.assertIsNone(ticket.archived_at)

    def test_closed_ticket_without_date_is_not_archived(self):
        ticket = self.make_ticket(Ticket.CLOSED)

        archive_closed_tickets(retention_days=30)

        ticket.refresh_from_db()
        self.assertIsNone(ticket.archived_at)

    def test_archiving_preserves_ticket_messages(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)

        message = TicketMessage.objects.create(
            ticket=ticket,
            author=self.customer,
            body='Original ticket message.',
        )

        archive_closed_tickets(retention_days=30)

        self.assertTrue(
            Ticket.objects.filter(pk=ticket.pk).exists()
        )

        self.assertTrue(
            TicketMessage.objects.filter(
                pk=message.pk,
                body='Original ticket message.',
            ).exists()
        )

    def test_archiving_is_idempotent(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)

        first_count = archive_closed_tickets(
            retention_days=30
        )

        ticket.refresh_from_db()
        original_archive_date = ticket.archived_at

        second_count = archive_closed_tickets(
            retention_days=30
        )

        ticket.refresh_from_db()

        self.assertEqual(first_count, 1)
        self.assertEqual(second_count, 0)
        self.assertEqual(
            ticket.archived_at,
            original_archive_date,
        )

    def test_archive_management_command(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        output = StringIO()

        call_command(
            'archive_tickets',
            retention_days=30,
            stdout=output,
        )

        ticket.refresh_from_db()

        self.assertIsNotNone(ticket.archived_at)
        self.assertIn(
            'Successfully archived 1 ticket(s).',
            output.getvalue(),
        )

    def test_invalid_retention_period(self):
        with self.assertRaises(CommandError):
            call_command(
                'archive_tickets',
                retention_days=0,
            )

    def test_owner_can_view_archived_ticket(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        archive_closed_tickets(retention_days=30)

        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('helpdesk:detail', args=[ticket.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            'This ticket has been archived.'
        )

    def test_archived_ticket_excluded_from_closed_list(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        archive_closed_tickets(retention_days=30)

        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('helpdesk:list'),
            {'status': 'closed'},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            ticket,
            response.context['page_obj'].object_list,
        )

    def test_other_customer_cannot_view_archived_ticket(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        archive_closed_tickets(retention_days=30)

        other_customer = get_user_model().objects.create_user(
            username='other_archive_customer',
            password='TestPassword123!',
            role='customer',
        )

        self.client.force_login(other_customer)

        response = self.client.get(
            reverse('helpdesk:detail', args=[ticket.pk])
        )

        self.assertEqual(response.status_code, 404)

    def test_admin_can_view_archived_ticket(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        archive_closed_tickets(retention_days=30)

        admin = get_user_model().objects.create_user(
            username='archive_admin',
            password='TestPassword123!',
            role='admin',
            is_staff=True,
        )

        self.client.force_login(admin)

        response = self.client.get(
            reverse('helpdesk:detail', args=[ticket.pk])
        )

        self.assertEqual(response.status_code, 200)

    def test_archived_ticket_rejects_reply(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        archive_closed_tickets(retention_days=30)

        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('helpdesk:detail', args=[ticket.pk]),
            {
                'action': 'reply',
                'body': 'Attempted archived reply.',
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertTemplateUsed(response, 'helpdesk/detail.html')
        self.assertContains(
            response,
            'Archived tickets are read-only.',
            status_code=403,
        )
        self.assertFalse(
            ticket.messages.exists()
        )

    def test_archived_ticket_rejects_closure(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        archive_closed_tickets(retention_days=30)

        self.client.force_login(self.customer)

        response = self.client.post(
            reverse('helpdesk:detail', args=[ticket.pk]),
            {'action': 'close'},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTemplateUsed(response, 'helpdesk/detail.html')
        self.assertContains(
            response,
            'Archived tickets are read-only.',
            status_code=403,
        )

    def test_archived_ticket_has_no_action_forms(self):
        ticket = self.make_ticket(Ticket.CLOSED, 60)
        archive_closed_tickets(retention_days=30)

        self.client.force_login(self.customer)

        response = self.client.get(
            reverse('helpdesk:detail', args=[ticket.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Write a Reply')
        self.assertNotContains(response, 'Close Ticket')

class TicketQueryTests(TestCase):

    def test_admin_ticket_list_has_no_n_plus_one_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        admin = User.objects.create_user(
            username='query_admin',
            password=PASSWORD,
            role='admin',
            is_staff=True,
        )

        self.client.force_login(admin)

        def make_ticket(index):
            customer = User.objects.create_user(
                username=f'query_customer_{index}',
                password=PASSWORD,
                role='customer',
            )

            return Ticket.objects.create(
                opened_by=customer,
                category='general',
                subject=f'Query test ticket {index}',
            )

        make_ticket(0)

        url = reverse('helpdesk:list')

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        baseline = len(queries)

        for index in range(1, 6):
            make_ticket(index)

        with self.assertNumQueries(baseline):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(response.context['page_obj'].object_list),
            5,                      # the administrator's list shows 5 per page (6 tickets exist)
        )
        self.assertEqual(response.context['page_obj'].paginator.count, 6)

class TicketClosureNotificationTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user(
            username='closure_customer',
            password=PASSWORD,
            role='customer',
        )
        cls.handyman = User.objects.create_user(
            username='closure_handyman',
            password=PASSWORD,
            role='handyman',
        )
        cls.admin = User.objects.create_user(
            username='closure_admin',
            password=PASSWORD,
            role='admin',
            is_staff=True,
        )
        cls.other_customer = User.objects.create_user(
            username='closure_other',
            password=PASSWORD,
            role='customer',
        )

    def make_ticket(self, owner):
        return create_ticket(
            user=owner,
            category='general',
            subject='Closure notification test',
            body='Please assist with this issue.',
        )

    def closure_notifications(self, ticket):
        return Notification.objects.filter(
            notification_type='ticket',
            title='Help Centre Ticket Closed',
            url=reverse(
                'helpdesk:detail',
                kwargs={'pk': ticket.pk},
            ),
        )

    def assert_closure_notification(
        self, ticket, recipient, outcome=''
    ):
        notifications = self.closure_notifications(ticket)

        self.assertEqual(notifications.count(), 1)

        notification = notifications.get()

        self.assertEqual(notification.recipient, recipient)
        self.assertIn(ticket.reference, notification.message)
        self.assertFalse(notification.is_read)

        if outcome:
            self.assertIn(
                outcome,
                notification.message,
            )
        else:
            self.assertNotIn(
                'Outcome:',
                notification.message,
            )

    def test_admin_resolves_customer_ticket(self):
        ticket = self.make_ticket(self.customer)

        close_ticket(
            ticket=ticket,
            user=self.admin,
            outcome=Ticket.RESOLVED,
        )

        self.assert_closure_notification(
            ticket, self.customer, 'Resolved'
        )

    def test_admin_denies_handyman_ticket(self):
        ticket = self.make_ticket(self.handyman)

        close_ticket(
            ticket=ticket,
            user=self.admin,
            outcome=Ticket.DENIED,
        )

        self.assert_closure_notification(
            ticket, self.handyman, 'Denied'
        )

    def test_admin_closes_without_outcome(self):
        ticket = self.make_ticket(self.customer)

        close_ticket(
            ticket=ticket,
            user=self.admin,
        )

        self.assert_closure_notification(
            ticket, self.customer
        )

    def test_customer_closure_notifies_admin(self):
        ticket = self.make_ticket(self.customer)

        close_ticket(
            ticket=ticket,
            user=self.customer,
        )

        self.assert_closure_notification(
            ticket, self.admin
        )

    def test_handyman_closure_notifies_admin(self):
        ticket = self.make_ticket(self.handyman)

        close_ticket(
            ticket=ticket,
            user=self.handyman,
        )

        self.assert_closure_notification(
            ticket, self.admin
        )

    def test_admin_reply_and_closure_notify_separately(self):
        ticket = self.make_ticket(self.customer)

        reply_to_ticket(
            ticket=ticket,
            user=self.admin,
            body='Your issue has been investigated.',
        )

        close_ticket(
            ticket=ticket,
            user=self.admin,
            outcome=Ticket.RESOLVED,
        )

        self.assert_closure_notification(
            ticket, self.customer, 'Resolved'
        )

        self.assertEqual(
            Notification.objects.filter(
                recipient=self.customer,
                notification_type='ticket',
                title='Help Centre Ticket Answered',
                url=reverse(
                    'helpdesk:detail',
                    kwargs={'pk': ticket.pk},
                ),
            ).count(),
            1,
        )

    def test_repeated_closure_creates_no_duplicate(self):
        ticket = self.make_ticket(self.customer)

        close_ticket(
            ticket=ticket,
            user=self.admin,
            outcome=Ticket.RESOLVED,
        )

        with self.assertRaises(ValidationError):
            close_ticket(
                ticket=ticket,
                user=self.admin,
                outcome=Ticket.RESOLVED,
            )

        self.assert_closure_notification(
            ticket, self.customer, 'Resolved'
        )

    def test_unauthorised_closure_creates_no_notification(self):
        ticket = self.make_ticket(self.customer)

        with self.assertRaises(PermissionDenied):
            close_ticket(
                ticket=ticket,
                user=self.other_customer,
            )

        self.assertFalse(
            self.closure_notifications(ticket).exists()
        )

        ticket.refresh_from_db()
        self.assertFalse(ticket.is_closed)

    def test_invalid_outcome_creates_no_notification(self):
        ticket = self.make_ticket(self.customer)

        with self.assertRaises(ValidationError):
            close_ticket(
                ticket=ticket,
                user=self.admin,
                outcome='invalid',
            )

        self.assertFalse(
            self.closure_notifications(ticket).exists()
        )

        ticket.refresh_from_db()
        self.assertFalse(ticket.is_closed)

class DemoTicketResetTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.demo_customer = User.objects.create_user(
            username='demo_test_customer',
            password=PASSWORD,
            role='customer',
        )
        cls.demo_handyman = User.objects.create_user(
            username='demo_test_handyman',
            password=PASSWORD,
            role='handyman',
        )
        cls.demo_admin = User.objects.create_user(
            username='demo_test_admin',
            password=PASSWORD,
            role='admin',
            is_staff=True,
        )
        cls.real_customer = User.objects.create_user(
            username='regular_test_customer',
            password=PASSWORD,
            role='customer',
        )

    def make_ticket(self, owner, **kwargs):
        ticket = Ticket.objects.create(
            opened_by=owner,
            subject='Demo reset test',
            **kwargs,
        )

        TicketMessage.objects.create(
            ticket=ticket,
            author=owner,
            body='Original ticket message.',
        )

        return ticket

    def reset_demo(self):
        from payments.management.commands.seed_demo import Command

        command = Command(stdout=StringIO())
        command.reset()

    def test_reset_removes_demo_tickets_and_messages(self):
        for owner in (self.demo_customer, self.demo_handyman):
            for status in (Ticket.OPEN, Ticket.CLOSED):
                ticket = self.make_ticket(
                    owner,
                    status=status,
                )

                TicketMessage.objects.create(
                    ticket=ticket,
                    author=self.demo_admin,
                    body='Administrator response.',
                    from_admin=True,
                )

        self.make_ticket(
            self.demo_customer,
            status=Ticket.CLOSED,
            closed_at=timezone.now() - timedelta(days=60),
            archived_at=timezone.now(),
        )

        self.reset_demo()

        self.assertFalse(Ticket.objects.exists())
        self.assertFalse(TicketMessage.objects.exists())

        self.assertFalse(
            User.objects.filter(
                username__startswith='demo_'
            ).exists()
        )

    def test_reset_preserves_non_demo_ticket_history(self):
        real_ticket = self.make_ticket(self.real_customer)
        demo_ticket = self.make_ticket(self.demo_customer)

        message_id = real_ticket.messages.get().pk

        self.reset_demo()

        self.assertTrue(
            Ticket.objects.filter(pk=real_ticket.pk).exists()
        )
        self.assertTrue(
            TicketMessage.objects.filter(
                pk=message_id,
                body='Original ticket message.',
            ).exists()
        )
        self.assertTrue(
            User.objects.filter(pk=self.real_customer.pk).exists()
        )
        self.assertFalse(
            Ticket.objects.filter(pk=demo_ticket.pk).exists()
        )

    def test_reset_rejects_demo_author_in_non_demo_ticket(self):
        real_ticket = self.make_ticket(self.real_customer)
        demo_ticket = self.make_ticket(self.demo_customer)

        reply = TicketMessage.objects.create(
            ticket=real_ticket,
            author=self.demo_admin,
            body='Administrator response to genuine ticket.',
            from_admin=True,
        )

        with self.assertRaises(CommandError):
            self.reset_demo()

        self.assertTrue(
            Ticket.objects.filter(pk=real_ticket.pk).exists()
        )
        self.assertTrue(
            Ticket.objects.filter(pk=demo_ticket.pk).exists()
        )
        self.assertTrue(
            TicketMessage.objects.filter(pk=reply.pk).exists()
        )
        self.assertTrue(
            User.objects.filter(pk=self.demo_admin.pk).exists()
        )

    def test_normal_deletion_remains_prohibited(self):
        ticket = self.make_ticket(self.demo_customer)
        message = ticket.messages.get()

        with self.assertRaises(RuntimeError):
            ticket.delete()

        with self.assertRaises(RuntimeError):
            Ticket.objects.filter(pk=ticket.pk).delete()

        with self.assertRaises(RuntimeError):
            message.delete()

        with self.assertRaises(RuntimeError):
            TicketMessage.objects.filter(pk=message.pk).delete()

        self.assertTrue(
            Ticket.objects.filter(pk=ticket.pk).exists()
        )
        self.assertTrue(
            TicketMessage.objects.filter(pk=message.pk).exists()
        )

    def test_reset_can_be_repeated_safely(self):
        self.make_ticket(self.demo_customer)

        self.reset_demo()
        self.reset_demo()

        self.assertFalse(Ticket.objects.exists())
        self.assertFalse(TicketMessage.objects.exists())
        self.assertFalse(
            User.objects.filter(
                username__startswith='demo_'
            ).exists()
        )

class AdminHelpCentreListTests(TestCase):
    """Spec 6.7: counts, search, filters and paging on the administrator's Help Centre list."""

    def setUp(self):
        self.admin = User.objects.create_user(
            username='hcadmin', email='hca@example.com', password=PASSWORD, role='admin', is_staff=True)
        self.customer = User.objects.create_user(
            username='hccust', email='hcc@example.com', password=PASSWORD, role='customer',
            first_name='Dana', last_name='Brown')
        self.handyman = User.objects.create_user(
            username='hchandy', email='hch@example.com', password=PASSWORD, role='handyman',
            first_name='Hugo', last_name='Marsh')
        self.url = reverse('helpdesk:list')

    def login_admin(self):
        self.client.force_login(self.admin)

    def make(self, user=None, **kwargs):
        data = {'opened_by': user or self.customer, 'subject': 'A question', 'category': 'general'}
        data.update(kwargs)
        return Ticket.objects.create(**data)

    def get(self, **params):
        self.login_admin()
        return self.client.get(self.url, params)

    def test_counts_for_every_status(self):
        self.make()
        self.make(status=Ticket.WAITING_ADMIN)
        self.make(status=Ticket.ANSWERED)
        self.make(status=Ticket.ANSWERED)
        self.make(status=Ticket.CLOSED)
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['counts_total'], 5)
        self.assertEqual({k: n for k, _, n in response.context['count_tabs']},
                         {'open': 1, 'waiting_admin': 1, 'answered': 2, 'resolved': 0, 'denied': 0, 'closed': 1})

    def test_default_list_shows_all_statuses(self):
        open_ticket, closed = self.make(), self.make(status=Ticket.CLOSED)
        response = self.get()
        self.assertContains(response, open_ticket.reference)
        self.assertContains(response, closed.reference)

    def test_filter_by_status(self):
        open_ticket, answered = self.make(), self.make(status=Ticket.ANSWERED)
        response = self.get(status='answered')
        self.assertContains(response, answered.reference)
        self.assertNotContains(response, open_ticket.reference)

    def test_unknown_status_is_ignored(self):
        self.make()
        self.assertEqual(self.get(status='bogus').context['page_obj'].paginator.count, 1)

    def test_filter_by_who_opened_it(self):
        mine, theirs = self.make(), self.make(self.handyman)
        response = self.get(who='handyman')
        self.assertContains(response, theirs.reference)
        self.assertNotContains(response, mine.reference)
        self.assertContains(response, 'Handyman')

    def test_search_by_reference_and_number(self):
        first, second = self.make(), self.make()
        for term in (first.reference, first.reference.lower(), first.reference.split('-')[1]):
            with self.subTest(term=term):
                response = self.get(q=term)
                self.assertContains(response, first.reference)
                self.assertNotContains(response, second.reference)

    def test_search_by_name_or_username(self):
        dana, hugo = self.make(), self.make(self.handyman)
        for term in ('Dana', 'dana brown', 'hccust'):
            with self.subTest(term=term):
                response = self.get(q=term)
                self.assertContains(response, dana.reference)
                self.assertNotContains(response, hugo.reference)

    def test_filter_by_date(self):
        old, new = self.make(), self.make()
        Ticket.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=30))
        today = timezone.localdate().isoformat()
        response = self.get(**{'from': today})
        self.assertContains(response, new.reference)
        self.assertNotContains(response, old.reference)
        response = self.get(to=(timezone.localdate() - timedelta(days=10)).isoformat())
        self.assertContains(response, old.reference)
        self.assertNotContains(response, new.reference)

    def test_bad_dates_are_ignored(self):
        self.make()
        self.assertEqual(self.get(**{'from': 'nope', 'to': '2026-99-99'}).context['page_obj'].paginator.count, 1)

    def test_filters_combine(self):
        wanted = self.make(self.handyman, status=Ticket.ANSWERED)
        self.make(self.handyman)
        self.make(status=Ticket.ANSWERED)
        response = self.get(status='answered', who='handyman', q='Hugo')
        self.assertEqual([t.pk for t in response.context['page_obj']], [wanted.pk])

    def test_five_per_page_and_links_keep_filters(self):
        for _ in range(7):
            self.make(status=Ticket.ANSWERED)
        response = self.get(status='answered')
        self.assertEqual(len(response.context['page_obj']), 5)
        self.assertContains(response, 'status=answered&amp;page=2')
        self.assertEqual(len(self.client.get(self.url, {'status': 'answered', 'page': 2}).context['page_obj']), 2)

    def test_resolved_and_denied_have_their_own_counts_and_filters(self):
        resolved = self.make(status=Ticket.CLOSED, outcome=Ticket.RESOLVED)
        denied = self.make(status=Ticket.CLOSED, outcome=Ticket.DENIED)
        plain = self.make(status=Ticket.CLOSED)
        response = self.get()
        self.assertEqual({k: n for k, _, n in response.context['count_tabs']},
                         {'open': 0, 'waiting_admin': 0, 'answered': 0, 'resolved': 1, 'denied': 1, 'closed': 1})
        self.assertEqual(response.context['counts_total'], 3)
        for key, wanted, others in (('resolved', resolved, (denied, plain)), ('denied', denied, (resolved, plain)),
                                    ('closed', plain, (resolved, denied))):
            with self.subTest(status=key):
                page = self.get(status=key)
                self.assertContains(page, wanted.reference)
                for other in others:
                    self.assertNotContains(page, other.reference)

    def test_filters_use_the_shared_admin_filter_script(self):
        response = self.get()
        self.assertContains(response, 'data-filters')
        self.assertContains(response, 'js/admin_filters.js')
        self.assertContains(response, 'Clear Filters')
        self.assertNotContains(response, '>Search</button>')
        self.client.force_login(self.customer)
        page = self.client.get(self.url)
        self.assertNotContains(page, 'admin_filters.js')
        self.assertNotContains(page, 'data-filters')

    def test_no_match_message(self):
        self.make()
        self.assertContains(self.get(q='zzzz'), 'No tickets match')

    def test_archived_tickets_are_not_listed_or_counted(self):
        shown = self.make()
        archived = self.make(status=Ticket.CLOSED)
        Ticket.objects.filter(pk=archived.pk).update(archived_at=timezone.now())
        response = self.get()
        self.assertContains(response, shown.reference)
        self.assertNotContains(response, archived.reference)
        self.assertEqual(response.context['counts_total'], 1)

    def test_customer_and_handyman_lists_are_unchanged(self):
        mine, other = self.make(), self.make(self.handyman)
        self.client.force_login(self.customer)
        response = self.client.get(self.url, {'q': other.reference, 'who': 'handyman'})
        self.assertContains(response, mine.reference)
        self.assertNotContains(response, other.reference)
        self.assertNotIn('counts_total', response.context)
        self.assertNotContains(response, 'role="search"')
