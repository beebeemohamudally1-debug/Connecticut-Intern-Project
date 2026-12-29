"""Row actions on the admin lists (section 6.12, Action buttons): Manage Users, Manage Skills, Skill Requests,
Request History, Service Quotations, Appointments, Private Feedback and Notifications. Every check is on the
rendered page or on the saved records, with the same rules as the detail pages."""
import re
from datetime import timedelta
from decimal import Decimal
from html import unescape
from urllib.parse import parse_qsl

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from archive.models import ArchiveEntry
from bookings.models import (Appointment, HandymanProfileRequest as REQ, ServiceRequest,
                             ServiceRequestAssignment)
from complaints.models import Complaint
from helpdesk.models import Ticket
from jobs.models import Job
from notifications.models import Notification
from payments.completion import JobCompletion
from payments.models import Invoice, InvoicePayment, Penalty
from payments.payouts import HandymanPayout
from payments.subscriptions import HandymanSubscription
from reviews.models import Review
from services.models import Service, ServiceCategory, Skill

from .models import HandymanProfile
from .row_actions import open_notes, open_work

User = get_user_model()


class Base(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('adm', email='adm@x.mu', password='x', role='admin', is_staff=True,
                                              first_name='Ada', last_name='Admin')
        self.customer = User.objects.create_user('cus', email='cus@x.mu', password='x', role='customer',
                                                 first_name='Cara', last_name='Cust')
        self.handyman = User.objects.create_user('han', email='han@x.mu', password='x', role='handyman',
                                                 first_name='Hal', last_name='Hand')
        self.profile = HandymanProfile.objects.create(user=self.handyman)
        HandymanProfile.objects.filter(pk=self.profile.pk).update(status=HandymanProfile.STATUS_ACTIVE)
        self.client.force_login(self.admin)

    def post(self, url, data=None, next_url=None, follow=True):
        return self.client.post(url, {**(data or {}), **({'next': next_url} if next_url else {})}, follow=follow)


# ---------------------------------------------------------------- Manage Users
class ManageUsersTests(Base):
    list_url = reverse('accounts_admin:users')

    def test_active_customer_row_has_suspend_and_delete(self):
        page = self.client.get(self.list_url).content.decode()
        self.assertIn('data-ra-title="Suspend Cara Cust?"', page)
        self.assertIn('data-ra-title="Delete Cara Cust?"', page)
        self.assertIn('id="ra-dialog"', page)
        self.assertIn('+ Add Admin', page)

    def test_pending_handyman_must_be_reviewed_first(self):
        HandymanProfile.objects.filter(pk=self.profile.pk).update(status=HandymanProfile.STATUS_PENDING)
        page = self.client.get(self.list_url).content.decode()
        self.assertIn('Verify', page)
        self.assertIn('data-ra-blocked="The registration has not been reviewed yet.', page)
        self.assertEqual(page.count('data-ra-blocked="The registration has not been reviewed yet.'), 2)  # Suspend, Delete
        self.assertNotIn(reverse('accounts_admin:suspend_user', args=[self.handyman.pk]), page)
        for action in ('delete', 'suspend'):
            r = self.post(reverse(f'accounts_admin:{action}_user', args=[self.handyman.pk]), next_url=self.list_url)
            self.assertContains(r, 'has not been reviewed yet')
        self.handyman.refresh_from_db()
        self.assertTrue(self.handyman.is_active)
        self.assertFalse(self.handyman.is_suspended)

    def test_open_work_blocks_delete_but_only_warns_on_suspend(self):
        Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap', status=Job.ASSIGNED)
        page = self.client.get(self.list_url).content.decode()
        self.assertIn('Hal Hand still has 1 open job', page)
        self.assertIn('Still open: 1 open job (assigned, in progress or on hold).', page)
        r = self.post(reverse('accounts_admin:delete_user', args=[self.handyman.pk]), next_url=self.list_url)
        self.assertRedirects(r, self.list_url)
        self.assertContains(r, 'Finish, reassign or cancel them first.')
        self.handyman.refresh_from_db()
        self.assertTrue(self.handyman.is_active)
        r = self.post(reverse('accounts_admin:suspend_user', args=[self.handyman.pk]), next_url=self.list_url)
        self.assertContains(r, 'Hal Hand was suspended and signed out.')
        self.handyman.refresh_from_db()
        self.assertTrue(self.handyman.is_suspended)

    def test_offers_and_appointments_count_as_open_work(self):
        sr = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, status='sent')
        Appointment.objects.create(service_request=sr, handyman=self.handyman, appointment_type='inspection',
                                   appointment_date=timezone.localdate() + timedelta(days=2), time_slot='morning')
        work = open_work(self.handyman)
        self.assertIn('1 request offer waiting for an answer', work)
        self.assertIn('1 appointment not done or cancelled yet', work)
        self.assertIn('1 open service request', open_work(self.customer))

    def test_customer_delete_then_reactivate_from_the_list(self):
        r = self.post(reverse('accounts_admin:delete_user', args=[self.customer.pk]), next_url=self.list_url)
        self.assertRedirects(r, self.list_url)
        self.assertContains(r, 'Cara Cust was deleted.')
        self.assertContains(self.client.get(self.list_url + '?status=deleted'), 'Reactivate Cara Cust?')
        self.assertNotContains(self.client.get(self.list_url + '?status=suspended'), 'Reactivate Cara Cust?')
        self.assertContains(r, 'data-ra-title="Reactivate Cara Cust?"')
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.is_active)
        r = self.post(reverse('accounts_admin:reactivate_user', args=[self.customer.pk]), next_url=self.list_url)
        self.assertContains(r, 'Cara Cust was reactivated.')
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)

    def test_customer_with_open_request_cannot_be_deleted(self):
        ServiceRequest.objects.create(customer=self.customer)
        r = self.post(reverse('accounts_admin:delete_user', args=[self.customer.pk]), next_url=self.list_url)
        self.assertContains(r, '1 open service request')
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)

    def test_suspended_row_offers_reactivate_and_twice_is_harmless(self):
        User.objects.filter(pk=self.customer.pk).update(is_suspended=True)
        page = self.client.get(self.list_url).content.decode()
        self.assertIn('data-ra-title="Reactivate Cara Cust?"', page)
        self.assertNotIn('data-ra-title="Suspend Cara Cust?"', page)
        r = self.post(reverse('accounts_admin:suspend_user', args=[self.customer.pk]), next_url=self.list_url)
        self.assertContains(r, 'already suspended')

    def test_next_to_another_site_is_ignored(self):
        r = self.post(reverse('accounts_admin:suspend_user', args=[self.customer.pk]), next_url='https://evil.example/',
                      follow=False)
        self.assertEqual(r.url, reverse('accounts_admin:customer_detail', args=[self.customer.pk]))

    def test_detail_page_shows_the_refusal(self):
        ServiceRequest.objects.create(customer=self.customer)
        r = self.post(reverse('accounts_admin:delete_user', args=[self.customer.pk]))
        self.assertContains(r, 'Finish, reassign or cancel them first.')

    def test_never_an_administrator(self):
        other = User.objects.create_user('adm2', password='x', role='admin', is_staff=True)
        r = self.client.post(reverse('accounts_admin:delete_user', args=[other.pk]))
        self.assertEqual(r.status_code, 404)


class OpenWorkTests(Base):
    """What stops Delete: work, money or a dispute that is still open."""
    list_url = reverse('accounts_admin:users')

    def refused(self, user, text):
        self.assertIn(text, '; '.join(open_work(user)))
        r = self.post(reverse('accounts_admin:delete_user', args=[user.pk]), next_url=self.list_url)
        self.assertContains(r, text)
        user.refresh_from_db()
        self.assertTrue(user.is_active)

    def deleted(self, user):
        self.assertEqual(open_work(user), [])
        self.post(reverse('accounts_admin:delete_user', args=[user.pk]), next_url=self.list_url)
        user.refresh_from_db()
        self.assertFalse(user.is_active)

    def finished_job(self, invoice_status=Invoice.PAID):
        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_COMPLETED)
        self.invoice = Invoice.objects.create(number='INV-T1', request=sr, labour_amount=2000, total_amount=2000,
                                              due_date=timezone.localdate(), status=invoice_status)
        self.payment = InvoicePayment.objects.create(
            invoice=self.invoice, amount=2000 if invoice_status == Invoice.PAID else 500,
            date_received=timezone.localdate(), status=InvoicePayment.CLEARED, reference='B1')
        return Job.objects.create(service_request=sr, customer=self.customer, handyman=self.handyman,
                                  service_name='Tap', status=Job.COMPLETED, completed_at=timezone.now())

    def visit(self, request, kind=Appointment.TYPE_INSPECTION):
        return Appointment.objects.create(
            service_request=request, handyman=self.handyman, appointment_type=kind, time_slot='morning',
            appointment_date=timezone.localdate() + timedelta(days=2), status=Appointment.STATUS_CONFIRMED)

    def test_visit_left_open_after_its_request_was_declined_blocks_both(self):
        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_CANCELLED)
        visit = self.visit(sr)
        for user in (self.customer, self.handyman):
            self.refused(user, '1 appointment not done or cancelled yet')
        self.post(reverse('accounts_admin:appointment_cancel', args=[visit.pk]), {'reason': 'Declined'})
        for user in (self.customer, self.handyman):
            self.deleted(user)

    def test_visit_of_a_completed_job_does_not_block_for_ever(self):
        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_COMPLETED)
        Job.objects.create(service_request=sr, customer=self.customer, handyman=self.handyman, service_name='Tap',
                           status=Job.COMPLETED)
        visit = self.visit(sr, Appointment.TYPE_SERVICE)
        self.post(reverse('accounts_admin:appointment_cancel', args=[visit.pk]), {'reason': 'Over'})
        visit.refresh_from_db()
        self.assertEqual(visit.status, Appointment.STATUS_CONFIRMED)       # it can no longer be cancelled
        self.deleted(self.customer)
        self.assertNotIn('appointment', '; '.join(open_work(self.handyman)))

    def test_chosen_handyman_who_never_got_the_request(self):
        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_SUBMITTED,
                                           chosen_handyman=self.handyman)
        self.refused(self.handyman, '1 request for them not sent yet')
        self.post(reverse('bookings:admin_decline_request', args=[sr.pk]), {'reason': 'Duplicate'})
        self.deleted(self.handyman)

    def test_chosen_handyman_who_declined_is_free(self):
        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_SUBMITTED,
                                           chosen_handyman=self.handyman)
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman,
                                                status=ServiceRequestAssignment.STATUS_REJECTED)
        self.deleted(self.handyman)

    def test_complaint_without_a_named_person_blocks_both_sides_of_the_job(self):
        job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap',
                                 status=Job.COMPLETED)
        complaint = Complaint.objects.create(job=job, submitted_by=self.customer, subject='Late', description='x')
        for user in (self.customer, self.handyman):
            self.refused(user, '1 open complaint')
        Complaint.objects.filter(pk=complaint.pk).update(status=Complaint.RESOLVED)
        self.deleted(self.customer)

    def test_help_centre_ticket_is_mentioned_and_does_not_block(self):
        Ticket.objects.create(opened_by=self.customer, subject='Close my account')
        self.assertEqual(open_notes(self.customer), ['1 Help Centre ticket not closed yet.'])
        self.assertContains(self.client.get(self.list_url), '1 Help Centre ticket not closed yet.')
        self.deleted(self.customer)

    def test_money_kept_on_a_cancelled_request_is_mentioned(self):
        self.finished_job()
        ServiceRequest.objects.update(status=ServiceRequest.STATUS_CANCELLED)
        self.assertIn('Invoice INV-T1 is paid but its request was cancelled.', ' '.join(open_notes(self.customer)))
        self.invoice.record_refund(self.admin, amount=Decimal('2000'), kind='refund',
                                   reason='other').complete(self.admin, 'R1')
        self.assertEqual(open_notes(self.customer), [])

    def test_transfer_reported_on_a_refunded_invoice_is_mentioned(self):
        self.finished_job(Invoice.ISSUED)
        InvoicePayment.objects.create(invoice=self.invoice, amount=300, date_received=timezone.localdate(),
                                      status=InvoicePayment.PENDING, reference='B2')
        self.assertEqual(open_notes(self.customer), [])                    # the unpaid invoice blocks already
        self.invoice.record_refund(self.admin, amount=Decimal('500'), kind='refund',
                                   reason='other').complete(self.admin, 'R1')
        self.assertIn('A transfer was reported on invoice INV-T1', ' '.join(open_notes(self.customer)))
        self.deleted(self.customer)

    def test_finished_job_not_paid_out_then_not_confirmed_then_done(self):
        job = self.finished_job()
        self.refused(self.handyman, '1 finished job not paid out yet')
        payout = HandymanPayout.objects.create(
            number='PAY-T1', job=job, handyman=self.handyman, invoice=self.invoice, labour_amount=1000,
            materials_amount=0, amount=1000, date_paid=timezone.localdate(), method='bank_transfer',
            recorded_by=self.admin)
        self.refused(self.handyman, '1 payout the handyman has not confirmed yet')
        payout.confirm(self.handyman)
        self.deleted(self.handyman)

    def test_finished_job_the_customer_has_not_paid_in_full(self):
        self.finished_job(Invoice.ISSUED)
        self.refused(self.handyman, '1 finished job not paid out yet')
        self.refused(self.customer, '1 unpaid invoice')

    def test_nothing_left_to_pay_does_not_block_for_ever(self):
        self.finished_job()
        self.invoice.record_refund(self.admin, amount=Decimal('2000'), kind='refund', reason='other')
        self.deleted(self.handyman)
        self.refused(self.customer, '1 refund still being processed')

    def test_the_handymans_own_payout_buttons_are_not_trusted(self):
        job = self.finished_job()
        me = Client()
        me.force_login(self.handyman)
        for stage in ('waiting', 'finished'):                        # "I was paid", with no payout recorded
            me.post(reverse('jobs:payout', args=[job.pk, stage]))
        job.refresh_from_db()
        self.assertEqual(job.payout_stage, Job.PAYOUT_FINISHED)
        self.refused(self.handyman, '1 finished job not paid out yet')

    def test_waiting_for_payout_after_a_full_refund_does_not_block(self):
        job = self.finished_job()
        Job.objects.filter(pk=job.pk).update(payout_stage=Job.PAYOUT_WAITING)
        refund = self.invoice.record_refund(self.admin, amount=Decimal('2000'), kind='refund', reason='other')
        refund.complete(self.admin, 'BANK-1')
        self.deleted(self.handyman)

    def test_an_old_job_without_an_invoice_still_waits_for_its_payout(self):
        Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap', status=Job.COMPLETED,
                           payout_stage=Job.PAYOUT_WAITING)
        self.refused(self.handyman, '1 finished job not paid out yet')

    def test_a_refund_closes_an_invoice_that_was_not_paid_in_full(self):
        self.finished_job(Invoice.ISSUED)                            # 500 of 2000 paid
        refund = self.invoice.record_refund(self.admin, amount=Decimal('100'), kind='refund', reason='other')
        self.refused(self.customer, '1 refund still being processed')
        refund.complete(self.admin, 'BANK-1')
        self.deleted(self.customer)
        self.deleted(self.handyman)

    def test_open_job_blocks_the_customer_with_or_without_a_request(self):
        """A job can have no service request, or outlive it: the job itself must stop Delete."""
        closed = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_COMPLETED)
        for request in (None, closed):
            for status in Job.OPEN_STATUSES:
                with self.subTest(status=status, request=request):
                    job = Job.objects.create(service_request=request, customer=self.customer, handyman=self.handyman,
                                             service_name='Tap', status=status)
                    self.refused(self.customer, '1 open job (assigned, in progress or on hold)')
                    self.refused(self.handyman, '1 open job (assigned, in progress or on hold)')
                    # Suspend is still allowed, but its pop-up lists the job
                    self.assertContains(self.client.get(self.list_url), 'Still open: 1 open job (assigned, in progress or on hold).')
                    Job.objects.filter(pk=job.pk).update(status=Job.CANCELLED)
        self.deleted(self.customer)

    def test_finished_job_without_an_invoice_does_not_block(self):
        Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap', status=Job.COMPLETED)
        self.deleted(self.handyman)

    def test_customer_confirmation_and_reported_problem(self):
        completion = JobCompletion.start(self.finished_job())
        self.refused(self.customer, '1 finished job the customer has not confirmed yet')
        completion.report_problem(self.customer, 'It still leaks')
        self.refused(self.customer, '1 reported problem not settled yet')

    def test_accepted_request_with_a_cancelled_job(self):
        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_BOOKED)
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, status='accepted')
        visit = Appointment.objects.create(
            service_request=sr, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=timezone.localdate() + timedelta(days=2), time_slot='morning',
            status=Appointment.STATUS_CONFIRMED)
        Job.objects.create(service_request=sr, customer=self.customer, handyman=self.handyman, status=Job.ASSIGNED)
        self.assertNotIn('1 accepted request not finished yet', open_work(self.handyman))    # counted as a job
        self.post(reverse('accounts_admin:appointment_cancel', args=[visit.pk]), {'reason': 'Away'})
        self.refused(self.handyman, '1 accepted request not finished yet')

    def test_open_complaint_and_penalty(self):
        job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap',
                                 status=Job.COMPLETED)
        complaint = Complaint.objects.create(job=job, submitted_by=self.customer, against=self.handyman,
                                             subject='Leak', description='Leaks')
        self.refused(self.customer, '1 open complaint')
        self.refused(self.handyman, '1 open complaint')
        Complaint.objects.filter(pk=complaint.pk).update(status=Complaint.RESOLVED)
        penalty = Penalty.objects.create(user=self.customer, reason=Penalty.MISSED_APPOINTMENT, amount=500,
                                         issued_by=self.admin)
        self.refused(self.customer, '1 unpaid penalty')
        penalty.mark_paid()
        self.deleted(self.customer)

    def test_subscription_invoice_is_mentioned_and_a_reported_transfer_blocks(self):
        user = User.objects.get(pk=self.handyman.pk)
        invoice = HandymanSubscription.objects.create(handyman=user).issue_invoice(by=self.admin)
        self.assertEqual(open_work(user), [])
        self.assertContains(self.client.get(self.list_url), f'Subscription invoice {invoice.number} is not paid.')
        InvoicePayment.objects.create(invoice=invoice, amount=invoice.total_amount, reference='S1',
                                      date_received=timezone.localdate(), status=InvoicePayment.PENDING)
        self.refused(user, '1 subscription transfer to check')


class AccessTests(Base):
    def test_customers_handymen_and_visitors_cannot_use_the_actions(self):
        skill = Skill.objects.create(name='Tiling')
        note = Notification.objects.create(recipient=self.customer, notification_type='job', title='T', message='m')
        sr = ServiceRequest.objects.create(customer=self.customer)
        urls = [reverse(f'accounts_admin:{name}_user', args=[self.customer.pk])
                for name in ('suspend', 'reactivate', 'delete')]
        urls += [reverse('accounts_admin:add_admin'), reverse('accounts_admin:skill_availability', args=[skill.pk]),
                 reverse('notifications:delete_notification', args=[note.pk]),
                 reverse('bookings:admin_decline_request', args=[sr.pk])]
        for user in (None, self.customer, self.handyman):
            client = Client()
            if user:
                client.force_login(user)
            for url in urls:
                r = client.post(url, {'is_active': 'false', 'next': '/'})
                self.assertIn(r.status_code, (302, 403), url)
                if user is None:
                    self.assertIn('login', r.url)
                else:
                    self.assertEqual(r.status_code, 403, url)
        self.customer.refresh_from_db(); skill.refresh_from_db(); sr.refresh_from_db()
        self.assertTrue(self.customer.is_active and not self.customer.is_suspended and skill.is_active)
        self.assertNotEqual(sr.status, ServiceRequest.STATUS_CANCELLED)
        self.assertTrue(Notification.objects.filter(pk=note.pk).exists())


class AddAdminTests(Base):
    url = reverse('accounts_admin:add_admin')

    def test_creates_an_admin_without_a_password_and_emails_them(self):
        r = self.post(self.url, {'first_name': 'Nina', 'last_name': 'New', 'email': 'Nina@X.mu'})
        self.assertRedirects(r, reverse('accounts_admin:users'))
        self.assertContains(r, 'Administrator account created for Nina New.')
        user = User.objects.get(email='nina@x.mu')
        self.assertEqual((user.role, user.is_staff, user.must_change_password), ('admin', True, True))
        self.assertFalse(user.has_usable_password())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Forgot password?', mail.outbox[0].body)

    def test_checks_the_details(self):
        r = self.client.post(self.url, {'first_name': 'N1na', 'last_name': '', 'email': 'cus@x.mu'})
        self.assertContains(r, 'Use letters only for the first name.')
        self.assertContains(r, 'This field is required.')
        self.assertContains(r, 'An account with this email already exists.')
        self.assertEqual(User.objects.filter(role='admin').count(), 1)

    def test_email_must_work_with_forgot_password(self):
        r = self.client.post(self.url, {'first_name': 'A', 'last_name': 'B', 'email': 'test@localhost'})
        self.assertContains(r, 'Enter a full email address, like name@example.com.')
        self.assertFalse(User.objects.filter(email='test@localhost').exists())

    def test_new_admin_sets_a_password_and_signs_in(self):
        self.client.post(self.url, {'first_name': 'Nina', 'last_name': 'New', 'email': 'nina@x.mu'})
        new = Client()
        new.post(reverse('accounts:forgot_password'), {'email': 'nina@x.mu'})
        code = re.search(r'\b(\d{6})\b', mail.outbox[-1].body)[1]
        new.post(reverse('accounts:reset_verify'), {'code': code})
        new.post(reverse('accounts:reset_new'), {'password': 'Str0ng!pass9', 'confirm': 'Str0ng!pass9'})
        r = new.post(reverse('accounts:admin_login'), {'email': 'nina@x.mu', 'password': 'Str0ng!pass9'})
        self.assertRedirects(r, reverse('dashboard:admin_dashboard'))

    def test_only_administrators(self):
        self.client.force_login(self.customer)
        self.assertNotEqual(self.client.get(self.url).status_code, 200)


# ---------------------------------------------------------------- Manage Skills and Skill Requests
class SkillTests(Base):
    def setUp(self):
        super().setUp()
        self.skill = Skill.objects.create(name='Tiling')
        self.profile.skills.add(self.skill)

    def test_deactivate_from_the_list_with_warnings(self):
        REQ.objects.create(handyman=self.handyman, request_type=REQ.TYPE_SKILL, action=REQ.ACTION_ADD,
                           requested_value='Tiling')
        url = reverse('accounts_admin:skills')
        page = self.client.get(url).content.decode()
        self.assertIn('data-ra-title="Deactivate Tiling?"', page)
        self.assertIn('1 handyman already has it and keeps it', page)
        self.assertIn('1 pending skill request names this skill', page)
        r = self.post(reverse('accounts_admin:skill_availability', args=[self.skill.pk]), {'is_active': 'false'}, url)
        self.assertRedirects(r, url)
        self.assertContains(r, 'Tiling deactivated.')
        self.assertContains(r, 'data-ra-title="Reactivate Tiling?"')
        self.skill.refresh_from_db()
        self.assertFalse(self.skill.is_active)
        self.assertTrue(self.profile.skills.filter(pk=self.skill.pk).exists())     # handymen keep it

    def test_skill_request_approve_and_reject_from_the_list(self):
        Skill.objects.create(name='Painting')
        add = REQ.objects.create(handyman=self.handyman, request_type=REQ.TYPE_SKILL, action=REQ.ACTION_ADD,
                                 requested_value='Painting')
        url = reverse('accounts_admin:skill_requests')
        detail = reverse('accounts_admin:skill_request_detail', args=[add.pk])
        page = self.client.get(url).content.decode()
        self.assertIn('Painting is added to Hal Hand&#x27;s profile.', page)
        r = self.post(detail, {'decision': 'reject', 'admin_note': ''}, url)
        self.assertRedirects(r, url)
        self.assertContains(r, 'Give a reason before rejecting.')
        r = self.post(detail, {'decision': 'approve'}, url)
        self.assertContains(r, 'approved. Hal Hand was told.')
        self.assertTrue(self.profile.skills.filter(name='Painting').exists())
        self.assertNotIn(f'data-ra-url="{detail}"', r.content.decode())          # answered: no more buttons

    def test_unknown_or_inactive_skill_cannot_be_approved_from_the_row(self):
        REQ.objects.create(handyman=self.handyman, request_type=REQ.TYPE_SKILL, action=REQ.ACTION_ADD,
                           requested_value='Roofing')
        Skill.objects.create(name='Glazing', is_active=False)
        REQ.objects.create(handyman=self.handyman, request_type=REQ.TYPE_SKILL, action=REQ.ACTION_ADD,
                           requested_value='Glazing')
        page = self.client.get(reverse('accounts_admin:skill_requests')).content.decode()
        self.assertIn('Roofing is not in the skill catalogue yet. Open the request to choose its category', page)
        self.assertIn('Glazing is deactivated in the skill catalogue', page)

    def test_approve_is_blocked_by_what_is_on_the_profile(self):
        for action, now, new in ((REQ.ACTION_ADD, '', 'Tiling'), (REQ.ACTION_REMOVE, 'Welding', ''),
                                 (REQ.ACTION_MODIFY, 'Plastering', 'Tiling')):
            REQ.objects.create(handyman=self.handyman, request_type=REQ.TYPE_SKILL, action=action,
                               current_value=now, requested_value=new)
        url = reverse('accounts_admin:skill_requests')
        page = self.client.get(url).content.decode()
        self.assertIn('data-ra-blocked="Tiling is already on Hal Hand', page)
        self.assertIn('there is nothing to remove', page)
        self.assertIn('there is nothing to change', page)
        self.profile.delete()
        self.assertContains(self.client.get(url), 'has no handyman profile', count=6)      # blocked and its tooltip


# ---------------------------------------------------------------- Request History
class DeclineTests(Base):
    url = reverse('bookings:admin_requests')

    def test_decline_before_a_handyman_accepts(self):
        sr = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, status='sent')
        decline = reverse('bookings:admin_decline_request', args=[sr.pk])
        page = self.client.get(self.url).content.decode()
        self.assertIn(f'data-ra-url="{decline}"', page)
        self.assertIn('The offer waiting for the handyman is withdrawn', page)
        r = self.post(decline, {'reason': 'Duplicate'}, self.url)
        self.assertRedirects(r, self.url)
        sr.refresh_from_db()
        self.assertEqual(sr.status, ServiceRequest.STATUS_CANCELLED)
        self.assertNotIn(f'data-ra-url="{decline}"', self.client.get(self.url).content.decode())

    def test_no_decline_once_accepted(self):
        sr = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, status='accepted')
        decline = reverse('bookings:admin_decline_request', args=[sr.pk])
        self.assertNotIn(f'data-ra-url="{decline}"', self.client.get(self.url).content.decode())
        self.post(decline, {}, self.url)
        sr.refresh_from_db()
        self.assertNotEqual(sr.status, ServiceRequest.STATUS_CANCELLED)


    def test_the_pop_up_says_what_happens_to_the_invoice(self):
        for status, text, after in ((None, 'Unpaid invoice INS-T is cancelled.', Invoice.CANCELLED),
                                    (InvoicePayment.PENDING, 'The customer reported a transfer on invoice INS-T', Invoice.ISSUED),
                                    (InvoicePayment.CLEARED, 'Invoice INS-T is partly paid', Invoice.ISSUED)):
            sr = ServiceRequest.objects.create(customer=self.customer)
            invoice = Invoice.objects.create(number='INS-T', request=sr, invoice_type=Invoice.INSPECTION,
                                             total_amount=500, due_date=timezone.localdate())
            if status:
                InvoicePayment.objects.create(invoice=invoice, amount=200, date_received=timezone.localdate(),
                                              status=status, reference='R')
            self.assertContains(self.client.get(self.url), text)
            self.post(reverse('bookings:admin_decline_request', args=[sr.pk]), {}, self.url)
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, after)
            Invoice.objects.filter(pk=invoice.pk).update(number=f'INS-T{invoice.pk}', status=Invoice.CANCELLED)


# ---------------------------------------------------------------- Appointments
class AppointmentTests(Base):
    url = reverse('accounts_admin:appointments')

    def setUp(self):
        super().setUp()
        self.sr = ServiceRequest.objects.create(customer=self.customer)
        self.visit = Appointment.objects.create(
            service_request=self.sr, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=timezone.localdate() + timedelta(days=2), time_slot='morning',
            status=Appointment.STATUS_CONFIRMED)

    def test_reschedule_link_and_cancel_with_reason(self):
        cancel = reverse('accounts_admin:appointment_cancel', args=[self.visit.pk])
        page = self.client.get(self.url).content.decode()
        self.assertIn(reverse('accounts_admin:appointment_reschedule', args=[self.visit.pk]), page)
        self.assertIn(f'data-ra-url="{cancel}"', page)
        r = self.post(cancel, {'reason': ''}, self.url)
        self.assertContains(r, 'Give a reason for cancelling this appointment.')
        r = self.post(cancel, {'reason': 'Customer away'}, self.url)
        self.assertRedirects(r, self.url)
        self.assertContains(r, 'Appointment cancelled.')
        self.visit.refresh_from_db()
        self.assertEqual(self.visit.status, Appointment.STATUS_CANCELLED)

    def test_started_work_blocks_cancel(self):
        Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman,
                           status=Job.IN_PROGRESS)
        page = self.client.get(self.url).content.decode()
        self.assertIn('Work on this job has already started, so the appointment cannot be cancelled.', page)
        self.assertIn('Work on this job has already started, so the appointment cannot be rescheduled.', page)
        self.assertNotIn(reverse('accounts_admin:appointment_reschedule', args=[self.visit.pk]), page)

    def test_cancelling_an_inspection_says_what_happens_to_the_fee(self):
        Appointment.objects.filter(pk=self.visit.pk).update(appointment_type=Appointment.TYPE_INSPECTION)
        self.assertNotIn('data-ra-notes', self.client.get(self.url).content.decode())      # no fee: nothing to say
        fee = Invoice.objects.create(number='INS-T', request=self.sr, invoice_type=Invoice.INSPECTION,
                                     total_amount=500, due_date=timezone.localdate())
        self.assertContains(self.client.get(self.url), 'Unpaid invoice INS-T is cancelled.')
        InvoicePayment.objects.create(invoice=fee, amount=500, date_received=timezone.localdate(),
                                      status=InvoicePayment.PENDING, reference='R')
        self.assertContains(self.client.get(self.url), 'check the transfer, then schedule a new visit or record a refund.')
        self.post(reverse('accounts_admin:appointment_cancel', args=[self.visit.pk]), {'reason': 'Away'}, self.url)
        fee.refresh_from_db()
        self.assertEqual(fee.status, Invoice.ISSUED)


# ---------------------------------------------------------------- Private Feedback
class FeedbackTests(Base):
    url = reverse('reviews:admin_reviews')

    def setUp(self):
        super().setUp()
        job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap',
                                 status=Job.COMPLETED, completed_at=timezone.now())
        self.review = Review.objects.create(job=job, customer=self.customer, rating=4, comment='Good work')

    def test_reject_needs_a_reason_then_approve(self):
        reject = reverse('reviews:reject_review', args=[self.review.pk])
        approve = reverse('reviews:approve_review', args=[self.review.pk])
        page = self.client.get(self.url).content.decode()
        self.assertIn(f'data-ra-url="{reject}"', page)
        r = self.post(reject, {'assessment_note': ''}, self.url)
        self.assertRedirects(r, self.url)
        self.assertContains(r, 'Please provide a reason for rejecting this feedback.')
        r = self.post(approve, {}, self.url)
        self.assertContains(r, 'approved.')
        self.review.refresh_from_db()
        self.assertEqual(self.review.status, Review.APPROVED)
        r = self.post(reject, {'assessment_note': 'late'}, self.url)
        self.assertContains(r, 'This feedback was already assessed.')


# ---------------------------------------------------------------- Notifications
class NotificationTests(Base):
    url = reverse('accounts_admin:notifications')

    def test_mark_one_as_read(self):
        note = Notification.objects.create(recipient=self.admin, notification_type='job', title='Job done', message='m')
        url = reverse('notifications:mark_as_read', args=[note.pk])
        self.assertContains(self.client.get(self.url), f'data-read-url="{url}"')
        self.assertTrue(self.client.post(url).json()['success'])
        note.refresh_from_db()
        self.assertTrue(note.is_read)
        self.assertNotIn('data-mark-one', self.client.get(self.url).content.decode())

    def test_mark_one_and_delete_own_only(self):
        mine = Notification.objects.create(recipient=self.admin, notification_type='job', title='Job done', message='m')
        other_admin = User.objects.create_user('adm2', password='x', role='admin', is_staff=True)
        theirs = Notification.objects.create(recipient=other_admin, notification_type='job', title='T', message='m')
        page = self.client.get(self.url).content.decode()
        self.assertIn('data-mark-one', page)
        self.assertIn(reverse('notifications:delete_notification', args=[mine.pk]), page)
        r = self.post(reverse('notifications:delete_notification', args=[theirs.pk]), next_url=self.url)
        self.assertContains(r, 'already deleted')
        self.assertTrue(Notification.objects.filter(pk=theirs.pk).exists())
        r = self.post(reverse('notifications:delete_notification', args=[mine.pk]), next_url=self.url)
        self.assertRedirects(r, self.url)
        self.assertContains(r, 'Notification deleted.')
        self.assertFalse(Notification.objects.filter(pk=mine.pk).exists())


# ---------------------------------------------------------------- Service Quotations (held)
class HeldQuotationTests(TestCase):
    def setUp(self):
        from payments.test_service_quotation import ServiceFlowBase
        ServiceFlowBase.setUp(self)
        group = ServiceCategory.objects.create(name='Test plumbing')
        tap = Service.objects.create(category=group, name='Tap fitting', price_min=Decimal('500'),
                                     price_max=Decimal('3000'))
        self.req.service_category = 'Test plumbing'
        self.req.save()
        self.quote = ServiceFlowBase.submit(self, service=tap, work_to_do='Replace tap')     # too short: held
        self.client.force_login(self.admin)
        self.url = reverse('payments:quotation_list')
        self.check = reverse('payments:quotation_check', args=[self.quote.pk])

    def test_return_needs_a_note_then_approve(self):
        self.assertEqual(self.quote.status, 'held')
        page = self.client.get(self.url).content.decode()
        self.assertIn(f'data-ra-url="{self.check}"', page)
        self.assertIn('Held because:', page)
        r = self.client.post(self.check, {'action': 'return', 'note': '', 'next': self.url}, follow=True)
        self.assertRedirects(r, self.url)
        self.assertContains(r, 'Say what the handyman should change.')
        r = self.client.post(self.check, {'action': 'approve', 'next': self.url}, follow=True)
        self.assertContains(r, 'Quotation approved and sent to the customer.')
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.status, 'sent')
        self.assertNotIn(f'data-ra-url="{self.check}"', r.content.decode())

    def test_held_quotation_on_material_quotations(self):
        type(self.quote).objects.filter(pk=self.quote.pk).update(materials_amount=300)
        url = reverse('payments:material_quotation_list') + '?status=held'
        r = self.client.get(url)
        self.assertContains(r, '>Held</span>')                       # it used to say Cancelled
        self.assertContains(r, f'data-ra-url="{self.check}"', count=2)
        r = self.client.post(self.check, {'action': 'approve', 'next': url}, follow=True)
        self.assertRedirects(r, url)
        self.assertContains(self.client.get(reverse('payments:material_quotation_list')), 'You can archive it once the quotation')

    def test_return_with_a_note(self):
        r = self.client.post(self.check, {'action': 'return', 'note': 'Describe the work', 'next': self.url}, follow=True)
        self.assertRedirects(r, self.url)
        self.assertContains(r, 'Quotation returned to the handyman.')
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.status, 'returned')


# ---------------------------------------------------------------- Manage Services and Handyman Service Requests
class ServiceTests(Base):
    url = reverse('accounts_admin:manage_services')
    requests_url = reverse('accounts_admin:handyman_requests')

    def setUp(self):
        super().setUp()
        self.group = ServiceCategory.objects.create(name='Row plumbing')
        self.tap = Service.objects.create(category=self.group, name='Tap fitting')
        self.pipe = Service.objects.create(category=self.group, name='Pipe repair')
        self.profile.services.add(self.tap)

    def ask(self, action, now='', new=''):
        return REQ.objects.create(handyman=self.handyman, request_type=REQ.TYPE_SERVICE, action=action,
                                  current_value=now, requested_value=new)

    def test_deactivate_and_reactivate_from_the_list(self):
        self.ask(REQ.ACTION_ADD, new='Tap fitting')
        url = self.url + '?q=tap'
        page = self.client.get(url).content.decode()
        self.assertIn('data-ra-title="Deactivate Tap fitting?"', page)
        self.assertIn('1 handyman already offers it and keeps it', page)
        self.assertIn('1 pending request to add it cannot be approved', page)
        r = self.post(reverse('accounts_admin:deactivate_service', args=[self.tap.pk]), next_url=url)
        self.assertRedirects(r, url)
        self.assertContains(r, 'data-ra-title="Reactivate Tap fitting?"')
        self.tap.refresh_from_db()
        self.assertFalse(self.tap.is_active)
        self.assertTrue(self.profile.services.filter(pk=self.tap.pk).exists())          # the handyman keeps it
        reactivate = reverse('accounts_admin:reactivate_service', args=[self.tap.pk])
        self.assertContains(self.post(reactivate, next_url=url), 'has been reactivated')
        self.tap.refresh_from_db()
        self.assertTrue(self.tap.is_active)
        self.assertContains(self.post(reactivate, next_url=url), 'is already active')
        self.assertEqual(self.client.get(reactivate).status_code, 405)

    def test_reactivate_warns_about_an_inactive_category(self):
        ServiceCategory.objects.filter(pk=self.group.pk).update(is_active=False)
        Service.objects.filter(pk=self.tap.pk).update(is_active=False)
        self.assertContains(self.client.get(self.url + '?q=tap'), 'Its category, Row plumbing, is inactive')

    def test_the_service_page_still_returns_to_itself(self):
        r = self.post(reverse('accounts_admin:deactivate_service', args=[self.tap.pk]))
        self.assertRedirects(r, reverse('accounts_admin:view_service', args=[self.tap.pk]))

    def test_approve_and_reject_a_request_from_the_list(self):
        add = self.ask(REQ.ACTION_ADD, new='Pipe repair')
        review = reverse('accounts_admin:review_service_request', args=[add.pk])
        back = self.requests_url + '?status=pending'
        self.assertContains(self.client.get(self.requests_url), 'Pipe repair is added to Hal Hand')
        r = self.post(review, {'decision': 'reject', 'admin_note': ' '}, back)
        self.assertRedirects(r, back)
        self.assertContains(r, 'Please provide a reason for rejection.')
        r = self.post(review, {'decision': 'approve'}, back)
        self.assertContains(r, 'Request approved successfully.')
        self.assertNotIn(f'data-ra-url="{review}"', r.content.decode())
        self.assertTrue(self.profile.services.filter(pk=self.pipe.pk).exists())
        self.assertContains(self.post(review, {'decision': 'reject', 'admin_note': 'x'}, back), 'already been reviewed')

    def test_requests_that_cannot_be_approved_say_why(self):
        self.ask(REQ.ACTION_ADD, new='Tap fitting')
        self.ask(REQ.ACTION_REMOVE, now='Pipe repair')
        self.ask(REQ.ACTION_ADD, new='Nothing like this')
        page = self.client.get(self.requests_url).content.decode()
        self.assertIn('data-ra-blocked="This service is already assigned to the handyman."', page)
        self.assertIn('data-ra-blocked="Service &quot;Pipe repair&quot; could not be found."', page)
        self.assertIn('data-ra-blocked="Service &quot;Nothing like this&quot; could not be found."', page)


# ---------------------------------------------------------------- Work Progress and Archive
class WorkProgressTests(Base):
    url = reverse('accounts_admin:work_progress')

    def test_flag_and_remove_the_flag_from_the_list(self):
        job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap', status=Job.IN_PROGRESS)
        flag = reverse('jobs:flag', args=[job.pk])
        self.assertContains(self.client.get(self.url), f'data-ra-title="Flag {job.reference}?"')
        self.assertContains(self.post(flag, {'want': 'flag', 'reason': ''}, self.url), 'Give a reason to flag this job.')
        r = self.post(flag, {'want': 'flag', 'reason': 'Photos do not match'}, self.url)
        self.assertRedirects(r, self.url)
        self.assertContains(r, 'Flagged because: Photos do not match')
        # an old page that still shows Flag must not remove the flag
        r = self.post(flag, {'want': 'flag', 'reason': 'Again'}, self.url)
        self.assertContains(r, 'is already flagged')
        job.refresh_from_db()
        self.assertEqual((job.is_flagged, job.flag_reason), (True, 'Photos do not match'))
        def button():
            page = self.client.get(self.url).content.decode()
            return dict(parse_qsl(unescape(re.search(r'data-ra-fields="(want=clear[^"]*)"', page)[1]), keep_blank_values=True))
        old = button()
        self.assertContains(self.post(flag, old, self.url), 'Flag removed.')
        self.assertContains(self.post(flag, old, self.url), 'has no flag any more')
        # flagged again for another reason: the old page must not remove the new flag
        self.post(flag, {'want': 'flag', 'reason': 'Another reason'}, self.url)
        self.assertContains(self.post(flag, old, self.url), 'was flagged again after you opened this page')
        job.refresh_from_db()
        self.assertEqual((job.is_flagged, job.flag_reason), (True, 'Another reason'))
        self.assertContains(self.post(flag, button(), self.url), 'Flag removed.')
        job.refresh_from_db()
        self.assertFalse(job.is_flagged)
        self.client.force_login(self.handyman)
        self.assertEqual(self.client.post(flag, {'want': 'flag', 'reason': 'x'}).status_code, 403)


class ArchiveTests(Base):
    url = reverse('archive:list')

    def setUp(self):
        super().setUp()
        self.sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_CANCELLED)
        self.unarchive = reverse('archive:unarchive', args=['requests', self.sr.pk])

    def test_unarchive_from_the_list(self):
        self.client.post(reverse('archive:archive', args=['requests', self.sr.pk]))
        url = self.url + '?type=requests'
        page = self.client.get(url).content.decode()
        self.assertIn(f'data-ra-url="{self.unarchive}"', page)
        r = self.post(self.unarchive, {'stay': '1'}, url)
        self.assertRedirects(r, url)
        self.assertContains(r, 'is back in your lists.')
        self.assertNotIn(f'data-ra-url="{self.unarchive}"', r.content.decode())
        # without stay (the record's own page) it still opens the record
        self.client.post(reverse('archive:archive', args=['requests', self.sr.pk]))
        self.assertRedirects(self.client.post(self.unarchive), reverse('bookings:admin_request_detail', args=[self.sr.pk]))

    def test_customers_keep_their_own_archive_page(self):
        self.client.force_login(self.customer)
        self.client.post(reverse('archive:archive', args=['requests', self.sr.pk]))
        page = self.client.get(self.url).content.decode()
        self.assertIn('View', page)
        self.assertNotIn('data-ra', page)

    def test_archive_is_greyed_out_until_the_record_is_finished(self):
        archive = reverse('archive:archive', args=['requests', self.sr.pk])
        url = reverse('bookings:admin_requests')
        self.assertContains(self.client.get(url), f'action="{archive}"')                     # cancelled: it can be archived
        ServiceRequest.objects.filter(pk=self.sr.pk).update(status=ServiceRequest.STATUS_ASSIGNED)
        Appointment.objects.create(service_request=self.sr, handyman=self.handyman, appointment_type='inspection',
                                   appointment_date=timezone.localdate() + timedelta(days=2), time_slot='morning')
        Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman, status=Job.ASSIGNED)
        for page, when in ((url, 'the request is completed or cancelled'),
                           (reverse('accounts_admin:work_progress'), 'the job is completed or cancelled')):
            r = self.client.get(page)
            self.assertContains(r, f'data-ra-blocked="It cannot be archived yet. You can archive it once {when}."')
            self.assertNotContains(r, 'action="/archive/')
        # an open appointment already has Reschedule and Cancel: no fourth button that does nothing
        self.assertNotContains(self.client.get(reverse('accounts_admin:appointments')), '>Archive<')
        self.client.post(archive)                                                            # the server refuses it too
        self.assertFalse(ArchiveEntry.objects.filter(kind='requests', archived_at__isnull=False).exists())

    def test_a_finished_record_with_something_open_says_what(self):
        job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Tap', status=Job.COMPLETED)
        Complaint.objects.create(job=job, submitted_by=self.customer, against=self.handyman, subject='L', description='L')
        page = self.client.get(reverse('accounts_admin:work_progress')).content.decode()
        self.assertIn(f'data-ra-blocked="{job.reference} cannot be archived yet: ', page)
        self.assertContains(self.client.get(reverse('accounts_admin:complaints')), 'You can archive it once the complaint is resolved.')
        Ticket.objects.create(opened_by=self.customer, subject='Help')
        self.assertContains(self.client.get(reverse('helpdesk:list')), 'You can archive it once the ticket is closed.')
        sr = ServiceRequest.objects.create(customer=self.customer)
        Invoice.objects.create(number='INV-T', request=sr, total_amount=500, due_date=timezone.localdate())
        self.assertContains(self.client.get(reverse('payments:invoice_list')), 'You can archive it once the invoice is paid.')
        self.client.force_login(self.customer)                         # the other portals keep their own button
        self.assertNotIn('data-ra', self.client.get(reverse('helpdesk:list')).content.decode())
        self.assertNotIn('data-ra', self.client.get(reverse('jobs:list')).content.decode())


class SidebarTests(Base):
    def test_every_sidebar_page_is_highlighted(self):
        """The style sheets name each page: a link whose own page is not in it would not light up (it happened to Archive)."""
        css = ''.join((settings.BASE_DIR / 'static/css' / name).read_text(encoding='utf-8')
                      for name in ('admin.css', 'style.css'))
        page = self.client.get(reverse('accounts_admin:users')).content.decode()
        links = re.findall(r'<a href="([^"]+)" data-nav="([^"]+)"', page)
        self.assertGreater(len(links), 15)
        for url, nav in links:
            body = self.client.get(url).content.decode()
            key = re.search(r'<body[^>]*data-page="([^"]*)"', body)[1].strip()
            rule = f'body[data-page="{key}"] .sb [data-nav="{nav}"]'
            self.assertTrue(rule in css or rule in body, f'{url}: {rule}')
