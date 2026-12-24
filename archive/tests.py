from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment
from complaints.models import Complaint, ComplaintMessage
from helpdesk.models import Ticket
from jobs.models import Job
from payments.completion import JobCompletion
from payments.models import DocumentCounter, Invoice, InvoicePayment, LabourEstimate, MaterialPurchaseRequest, MaterialReceipt, Quotation, Refund
from payments.payouts import HandymanPayout

from . import services
from .models import ArchiveEntry, ArchiveSchedule
from .services import run_archive, run_if_due
from .templatetags.archive_tags import archive_button

User = get_user_model()
LIST = '/archive/'


class Base(TestCase):
    def setUp(self):
        def user(name, role, first):
            return User.objects.create_user(username=name, email=f'{name}@example.com', password='x', role=role,
                                            first_name=first, last_name='Test', is_staff=role == 'admin')
        self.admin = user('boss', 'admin', 'Boss')
        self.customer, self.other_customer = user('cora', 'customer', 'Cora'), user('otto', 'customer', 'Otto')
        self.handyman, self.other_handyman = user('hugo', 'handyman', 'Hugo'), user('ivan', 'handyman', 'Ivan')

    def finished(self, days=60, status='completed', customer=None, confirmed=True, service='Tap repair'):
        """A request finished `days` ago, with its visit, job, paid invoice and payout."""
        when, customer = timezone.now() - timedelta(days=days), customer or self.customer
        sr = ServiceRequest.objects.create(customer=customer, service_category=service, problem_description=service,
                                           service_address='y', status=status)
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, status='accepted', sent_by=self.admin)
        Appointment.objects.create(service_request=sr, handyman=self.handyman, appointment_date=when.date(),
                                   time_slot='morning', status='cancelled' if status == 'cancelled' else 'completed')
        if status == 'completed':
            job = Job.objects.create(customer=customer, handyman=self.handyman, service_request=sr, service_name=service,
                                     status=Job.COMPLETED, completed_at=when)
            invoice = self.invoice(sr, when)
            HandymanPayout.objects.create(
                number=DocumentCounter.next_number('PAY'), job=job, handyman=self.handyman, invoice=invoice,
                labour_amount=900, amount=900, date_paid=when.date(), method='bank_transfer', recorded_by=self.admin,
                status='confirmed' if confirmed else 'paid', confirmed_at=when if confirmed else None)
        ServiceRequest.objects.filter(pk=sr.pk).update(updated_at=when, created_at=when)
        sr.refresh_from_db()
        return sr

    def invoice(self, sr, when, status=Invoice.PAID, kind=Invoice.JOB):
        invoice = Invoice.objects.create(number=DocumentCounter.next_number('INV'), request=sr, invoice_type=kind, status=status,
                                         total_amount=Decimal('1000'), due_date=when.date(), issued_by=self.admin)
        if status == Invoice.PAID:
            InvoicePayment.objects.create(invoice=invoice, amount=1000, date_received=when.date(), method='bank_transfer',
                                          status=InvoicePayment.CLEARED, cleared_at=when, recorded_by=self.admin)
        return invoice

    def quotation(self, sr, status='declined', days=1, kind=Quotation.SERVICE):
        estimate = LabourEstimate.objects.create(request=sr, handyman=self.handyman, amount=900, work_to_do='x')
        when = timezone.now() - timedelta(days=days)
        quotation = Quotation.objects.create(request=sr, quotation_type=kind, labour_estimate=estimate, status=status, total_amount=900,
                                             work_description='x', created_by=self.handyman, sent_at=when,
                                             responded_at=when if status in ('accepted', 'declined') else None)
        Quotation.objects.filter(pk=quotation.pk).update(created_at=when)
        return quotation

    def complaint(self, sr, status=Complaint.RESOLVED, days=60, **extra):
        return Complaint.objects.create(
            submitted_by=sr.customer, against=self.handyman, job=sr.jobs.first(), subject='Late', description='He was late',
            status=status, outcome='Done' if status == Complaint.RESOLVED else '',
            resolved_at=timezone.now() - timedelta(days=days) if status == Complaint.RESOLVED else None, **extra)

    def refund(self, sr, status=Refund.PENDING):
        return Refund.objects.create(invoice=sr.invoices.first(), amount=100, reason='other', status=status,
                                     created_by=self.admin)

    def subscription_invoice(self):
        from accounts.models import HandymanProfile
        from payments.subscriptions import HandymanSubscription
        HandymanProfile.objects.get_or_create(user=self.handyman, defaults={'status': HandymanProfile.STATUS_ACTIVE})
        invoice = HandymanSubscription.for_handyman(self.handyman).subscribe('monthly', by=self.handyman)
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=timezone.localdate(),
                               method='bank_transfer', clear=True)
        return invoice

    def is_archived(self, record, user=None, kind=None):
        kind = kind or {ServiceRequest: 'requests', Appointment: 'appointments', Complaint: 'complaints',
                        Ticket: 'tickets', Invoice: 'invoices', Job: 'jobs', Quotation: 'quotations'}[type(record)]
        return services.is_archived(kind, record, user or self.admin)

    def where(self, record):
        """The portals whose archive has the record."""
        return [u.role for u in (self.admin, self.customer, self.handyman) if self.is_archived(record, u)]

    def press(self, user, action, kind, record):
        self.client.force_login(user)
        return self.client.post(reverse(f'archive:{action}', args=[kind, record.pk]), follow=True)


ALL = ['admin', 'customer', 'handyman']


class RunTests(Base):
    """The automatic archive: which records, and in which portals."""

    def test_old_finished_request_goes_in_the_three_portals(self):
        sr = self.finished()
        before = sr.updated_at
        result = run_archive()
        self.assertEqual([result[role]['requests'] for role in ALL], [1, 1, 1])
        self.assertEqual(self.where(sr), ALL)
        self.assertEqual(self.where(sr.appointments.get()), ALL)
        self.assertEqual(self.where(sr.invoices.get()), ['admin', 'customer'])      # never the customer's invoice
        sr.refresh_from_db()
        self.assertEqual(sr.updated_at, before)

    def test_only_records_older_than_the_setting(self):
        young, old = self.finished(days=29), self.finished(days=31)
        run_archive()
        self.assertEqual(self.where(young), [])
        self.assertEqual(self.where(old), ALL)
        with self.settings(ARCHIVE_AFTER_DAYS=10):
            run_archive()
        self.assertEqual(self.where(young), ALL)

    def test_open_work_keeps_the_request_for_the_people_it_concerns(self):
        when = timezone.now() - timedelta(days=60)

        def waiting(sr):
            InvoicePayment.objects.create(invoice=sr.invoices.first(), amount=1, date_received=when.date(),
                                          method='bank_transfer', recorded_by=self.customer, status=InvoicePayment.PENDING)
        cases = {       # why it stays: (what is open, the portals that still archive it)
            'a job is still open': (lambda sr: Job.objects.create(
                customer=self.customer, handyman=self.handyman, service_request=sr, service_name='x', status=Job.IN_PROGRESS), []),
            'an appointment is still open': (lambda sr: Appointment.objects.create(
                service_request=sr, handyman=self.handyman, appointment_date=when.date(), time_slot='afternoon', status='confirmed'), []),
            'an invoice is not paid': (lambda sr: self.invoice(sr, when, Invoice.ISSUED, Invoice.ADDITIONAL), ['handyman']),
            'a payment is waiting to be checked': (waiting, ['handyman']),
            'a refund or credit is being processed': (self.refund, ['handyman']),
            'a complaint is still open': (lambda sr: self.complaint(sr, Complaint.PENDING), []),
            'a Help Centre ticket is still open': (lambda sr: Ticket.objects.create(
                opened_by=self.customer, subject='x', job=sr.jobs.first()), ['handyman']),
        }
        for why, (make, archived_for) in cases.items():
            with self.subTest(why):
                sr = self.finished()
                make(sr)
                self.assertIn((sr.reference, why), run_archive()['kept'])
                self.assertEqual(self.where(sr), archived_for)

    def test_payout_not_confirmed_does_not_hold_the_customer(self):
        sr = self.finished(confirmed=False)
        self.assertEqual(run_archive()['kept'], [(sr.reference, 'the handyman has not confirmed the payout')])
        self.assertEqual(self.where(sr), ['customer'])

    def test_paid_and_cancelled_waits_for_the_refund_decision(self):
        sr = self.finished(status='cancelled')
        self.invoice(sr, timezone.now() - timedelta(days=60))
        run_archive()
        self.assertEqual(self.where(sr), ['handyman'])
        Refund.objects.filter(pk=self.refund(sr, Refund.COMPLETED).pk).update(completed_at=timezone.now() - timedelta(days=50))
        run_archive()
        self.assertEqual(self.where(sr), ALL)

    def test_cancelled_request_and_unfinished_request(self):
        cancelled, active = self.finished(status='cancelled'), self.finished(status='assigned')
        run_archive()
        self.assertEqual(self.where(cancelled), ALL)
        self.assertEqual(self.where(active), [])

    def test_old_visits_and_paid_invoices_of_a_request_that_is_still_open(self):
        sr = self.finished(status='assigned')
        when = timezone.now() - timedelta(days=60)
        visit, invoice = sr.appointments.get(), self.invoice(sr, when)
        Appointment.objects.filter(pk=visit.pk).update(updated_at=when)
        unpaid = self.invoice(sr, when, Invoice.ISSUED, Invoice.ADDITIONAL)
        run_archive()
        self.assertEqual([self.where(r) for r in (sr, visit, invoice, unpaid)], [[], ALL, ['admin', 'customer'], []])

    def test_old_quotations_of_a_request_that_is_still_open(self):
        sr = self.finished(status='booked')
        old, new, accepted = self.quotation(sr, days=40), self.quotation(sr, days=3), self.quotation(sr, 'accepted', days=40)
        cancelled = self.quotation(sr, 'cancelled', days=40)
        replaced = self.quotation(sr, 'replaced', days=40)
        run_archive()
        self.assertEqual([self.where(q) for q in (old, new, accepted, cancelled, replaced)], [ALL, [], [], ALL, []])

    def test_an_unarchived_request_keeps_its_visits_and_invoices_in_the_lists(self):
        sr = self.finished()
        Appointment.objects.update(updated_at=timezone.now() - timedelta(days=60))
        run_archive()
        self.press(self.customer, 'unarchive', 'requests', sr)
        run_archive()
        self.assertEqual([self.where(r) for r in (sr.appointments.get(), sr.invoices.get())], [['admin', 'handyman'], ['admin']])

    def test_complaints_tickets_and_subscription_invoices(self):
        sr = self.finished(days=5)
        old, new, still_open = self.complaint(sr), self.complaint(sr, days=3), self.complaint(sr, Complaint.IN_PROGRESS)
        ticket = Ticket.objects.create(opened_by=self.customer, subject='x', status=Ticket.CLOSED,
                                       closed_at=timezone.now() - timedelta(days=40))
        invoice = self.subscription_invoice()
        run_archive()
        self.assertEqual(self.where(old), ALL)
        self.assertEqual(self.where(ticket), ['admin', 'customer'])
        self.assertEqual([self.where(r) for r in (new, still_open, invoice)], [[], [], []])
        InvoicePayment.objects.filter(invoice=invoice).update(cleared_at=timezone.now() - timedelta(days=40))
        run_archive()
        self.assertEqual(self.where(invoice), ['admin', 'handyman'])

    def test_second_run_changes_nothing(self):
        self.finished()
        run_archive()
        before, result = list(ArchiveEntry.objects.values().order_by('pk')), run_archive()
        self.assertEqual(list(ArchiveEntry.objects.values().order_by('pk')), before)
        self.assertEqual(sum(sum(result[role].values()) for role in ALL) + result['back'], 0)

    def test_nothing_is_deleted(self):
        self.finished()
        models = (ServiceRequest, Appointment, Invoice, InvoicePayment, Job, HandymanPayout)
        before = [list(m.objects.order_by('pk').values()) for m in models]
        run_archive()
        self.assertEqual([list(m.objects.order_by('pk').values()) for m in models], before)

    def test_help_centre_command_still_archives_for_everybody(self):
        ticket = Ticket.objects.create(opened_by=self.customer, subject='x', status=Ticket.CLOSED,
                                       closed_at=timezone.now() - timedelta(days=40))
        call_command('archive_tickets', stdout=StringIO())
        self.assertEqual(self.where(ticket), ['admin', 'customer'])
        self.press(self.customer, 'unarchive', 'tickets', ticket)
        self.assertEqual(self.where(ticket), ['admin'])
        self.assertContains(self.client.get(reverse('helpdesk:list') + '?status=closed'), ticket.reference)


class CommandTests(Base):
    def run_command(self, *args):
        out = StringIO()
        call_command('archive_records', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_saves_nothing_and_tells_the_truth(self):
        sr = self.finished()
        line = 'Admin portal: requests: 1, appointments: 0, quotations: 0, invoices: 0, complaints: 0, tickets: 0, jobs: 0'
        self.assertIn(line, self.run_command('--dry-run'))
        self.assertEqual((self.where(sr), ArchiveSchedule.objects.count()), ([], 0))
        self.assertIn(line, self.run_command())

    def test_wrong_age_is_refused(self):
        for days in ('0', '-5'):
            with self.assertRaises(CommandError):
                self.run_command('--days', days)

    def failing_for(self, portal):
        real = services._archive_group

        def fails(role, *args, **kwargs):
            if role == portal:
                raise RuntimeError('broken')
            return real(role, *args, **kwargs)
        return patch.object(services, '_archive_group', fails)

    def test_one_failure_does_not_stop_the_others(self):
        sr = self.finished()
        with self.failing_for('customer'), self.assertLogs('archive.services', 'ERROR'), self.assertRaises(CommandError):
            self.run_command()
        self.assertEqual(self.where(sr), ['admin', 'handyman'])


@override_settings(ARCHIVE_AUTOMATIC=True)
class AutomaticTests(Base):
    """The website starts the archive by itself every 30 days."""
    def test_first_visit_archives_and_the_next_run_is_in_30_days(self):
        sr = self.finished()
        self.client.get('/')                        # not signed in: nothing
        self.assertEqual(self.where(sr), [])
        self.client.force_login(self.customer)
        self.client.get(LIST)
        self.assertEqual(self.where(sr), ALL)
        self.assertEqual(round((ArchiveSchedule.load().next_run_at - timezone.now()).total_seconds() / 86400), 30)

    def test_not_before_the_30_days(self):
        run_if_due()
        sr = self.finished()
        run_if_due()
        self.assertEqual(self.where(sr), [])
        ArchiveSchedule.objects.update(next_run_at=timezone.now() - timedelta(minutes=1))
        run_if_due()
        self.assertEqual(self.where(sr), ALL)

    def test_a_failed_run_is_tried_again_the_next_day(self):
        self.finished()
        with patch.object(services, '_archive_group', side_effect=RuntimeError), self.assertLogs('archive.services', 'ERROR'):
            run_if_due()
        self.assertLess(ArchiveSchedule.load().next_run_at, timezone.now() + timedelta(days=2))

    def test_the_page_opens_even_when_the_archive_breaks(self):
        self.client.force_login(self.customer)
        with patch('archive.middleware.run_if_due', side_effect=RuntimeError), self.assertLogs('archive.middleware', 'ERROR'):
            self.assertEqual(self.client.get(LIST).status_code, 200)

    def test_it_does_not_look_on_every_page(self):
        self.client.force_login(self.customer)
        with patch('archive.middleware.run_if_due', return_value=timezone.now() + timedelta(days=9)) as look:
            for _ in range(3):
                self.client.get(LIST)
        self.assertEqual(look.call_count, 1)


class ButtonTests(Base):
    """The Archive and Unarchive buttons."""
    def test_each_portal_is_independent(self):
        sr = self.finished(days=1)
        for number, user in enumerate((self.admin, self.customer, self.handyman), 1):
            self.press(user, 'archive', 'requests', sr)
            self.assertEqual(self.where(sr), ALL[:number])
        self.press(self.customer, 'unarchive', 'requests', sr)
        self.assertEqual(self.where(sr), ['admin', 'handyman'])

    def test_administrators_share_one_archive(self):
        second = User.objects.create_user(username='boss2', email='b2@example.com', password='x', role='admin', is_staff=True)
        sr = self.finished(days=1)
        self.press(self.admin, 'archive', 'requests', sr)
        self.assertTrue(self.is_archived(sr, second))
        self.press(second, 'unarchive', 'requests', sr)
        self.assertFalse(self.is_archived(sr))

    def test_open_records_are_refused_with_the_reason(self):
        unpaid = self.finished(days=1)
        self.invoice(unpaid, timezone.now(), Invoice.ISSUED, Invoice.ADDITIONAL)
        payout = self.finished(days=1, confirmed=False)
        active = self.finished(days=1, status='assigned')
        case = self.complaint(unpaid, Complaint.PENDING)
        for user, kind, record, why in (
                (self.admin, 'requests', payout, 'the handyman has not confirmed the payout'),
                (self.handyman, 'requests', payout, 'you have not confirmed the payout'),
                (self.admin, 'requests', active, 'it is not finished'), (self.customer, 'complaints', case, 'it is not finished'),
                (self.customer, 'requests', unpaid, 'a complaint is still open')):
            with self.subTest(why, user=user.role):
                self.assertContains(self.press(user, 'archive', kind, record), f'cannot be archived yet: {why}.')
                self.assertFalse(self.is_archived(record, user))
        self.assertEqual(ArchiveEntry.objects.count(), 0)

    def test_private_reasons_are_not_shown(self):
        payout = self.finished(days=1, confirmed=False)
        self.assertNotContains(self.press(self.customer, 'archive', 'requests', payout), 'payout')
        self.assertTrue(self.is_archived(payout, self.customer))
        unpaid = self.finished(days=1)
        self.invoice(unpaid, timezone.now(), Invoice.ISSUED, Invoice.ADDITIONAL)
        self.press(self.handyman, 'archive', 'requests', unpaid)
        self.assertTrue(self.is_archived(unpaid, self.handyman))

    def test_an_unarchived_record_is_left_alone_by_the_automatic_run(self):
        sr = self.finished()
        run_archive()
        self.press(self.customer, 'unarchive', 'requests', sr)
        run_archive()
        self.assertEqual(self.where(sr), ['admin', 'handyman'])
        self.press(self.customer, 'archive', 'requests', sr)
        self.assertEqual(self.where(sr), ALL)

    def test_pressing_twice_changes_nothing(self):
        sr = self.finished(days=1)
        for action, archived in (('archive', True), ('unarchive', False)):
            for _ in range(2):
                self.assertEqual(self.press(self.customer, action, 'requests', sr).status_code, 200)
                self.assertEqual(self.is_archived(sr, self.customer), archived)
        self.assertEqual(ArchiveEntry.objects.count(), 1)

    def test_unarchive_of_a_record_that_was_never_archived_saves_nothing(self):
        self.press(self.customer, 'unarchive', 'requests', self.finished())
        self.assertEqual(ArchiveEntry.objects.count(), 0)

    def test_somebody_elses_record_is_404(self):
        sr = self.finished(days=1)
        case, invoice, quote = self.complaint(sr), self.subscription_invoice(), self.quotation(sr)
        for action in ('archive', 'unarchive'):
            for user in (self.other_customer, self.other_handyman):
                for kind, record in (('requests', sr), ('complaints', case), ('invoices', invoice),
                                     ('quotations', quote), ('invoices', sr.invoices.get()), ('appointments', sr.appointments.get()), ('jobs', sr.jobs.get())):
                    self.assertEqual(self.press(user, action, kind, record).status_code, 404)
        self.assertEqual(ArchiveEntry.objects.count(), 0)

    def test_login_and_post_are_needed(self):
        url = reverse('archive:archive', args=['requests', self.finished(days=1).pk])
        self.assertEqual(self.client.post(url).status_code, 302)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(ArchiveEntry.objects.count(), 0)

    def test_an_appointment_and_an_invoice_can_be_archived_alone(self):
        sr = self.finished(days=1)
        visit, invoice = sr.appointments.get(), sr.invoices.get()
        self.press(self.customer, 'archive', 'appointments', visit)
        self.press(self.customer, 'archive', 'invoices', invoice)
        self.assertEqual([self.where(r) for r in (visit, invoice, sr)], [['customer'], ['customer'], []])
        self.press(self.customer, 'unarchive', 'appointments', visit)
        self.assertEqual([self.where(r) for r in (visit, invoice)], [[], ['customer']])

    def test_unarchiving_something_that_went_with_its_request(self):
        sr = self.finished(days=1)
        self.press(self.customer, 'archive', 'requests', sr)
        self.assertEqual(self.where(sr.appointments.get()), ['customer'])
        self.press(self.customer, 'unarchive', 'appointments', sr.appointments.get())
        self.assertEqual([self.where(r) for r in (sr, sr.appointments.get(), sr.invoices.get())], [[], [], []])

    def test_open_appointments_and_invoices_are_refused(self):
        sr = self.finished(days=1, status='assigned')
        visit = Appointment.objects.create(service_request=sr, handyman=self.handyman, appointment_date=timezone.localdate(),
                                           time_slot='afternoon', status='confirmed')
        unpaid, refunded = self.invoice(sr, timezone.now(), Invoice.ISSUED, Invoice.ADDITIONAL), self.finished(days=1)
        self.refund(refunded)
        for kind, record in (('appointments', visit), ('invoices', unpaid), ('invoices', refunded.invoices.get())):
            self.assertContains(self.press(self.customer, 'archive', kind, record), 'cannot be archived yet')
            self.assertEqual(self.where(record), [])

    def test_a_job_without_a_request(self):
        job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='x', status=Job.COMPLETED,
                                 completed_at=timezone.now())
        self.press(self.handyman, 'archive', 'jobs', job)
        self.assertEqual(self.where(job), ['handyman'])
        self.assertEqual(self.client.get(reverse('archive:detail', args=['jobs', job.pk])).status_code, 200)
        Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=job, subject='x', description='x')
        self.assertEqual(self.where(job), [])
        self.assertContains(self.press(self.customer, 'archive', 'jobs', job), 'a complaint is still open')

    def test_a_finished_job_of_a_request_that_is_still_open(self):
        sr, unconfirmed = self.finished(days=1), self.finished(days=1, confirmed=False)
        ServiceRequest.objects.update(status='booked')
        self.press(self.handyman, 'archive', 'jobs', sr.jobs.get())
        self.assertEqual([self.where(r) for r in (sr.jobs.get(), sr)], [['handyman'], []])
        self.assertContains(self.press(self.handyman, 'archive', 'jobs', unconfirmed.jobs.get()), 'you have not confirmed the payout')

    def test_quotations_that_can_and_cannot_be_archived(self):
        done, running = self.finished(days=1), self.finished(days=1, status='booked')
        accepted = self.quotation(done, 'accepted')
        for status in ('declined', 'cancelled'):
            self.press(self.customer, 'archive', 'quotations', self.quotation(running, status))
        self.press(self.customer, 'archive', 'quotations', accepted)
        self.assertEqual(ArchiveEntry.objects.filter(user=self.customer, kind='quotations').count(), 3)
        self.assertEqual(self.where(accepted), ['customer'])
        for status in ('accepted', 'sent', 'revision_requested', 'revised', 'draft', 'held', 'returned'):
            with self.subTest(status):
                quotation = self.quotation(running, status)
                self.assertContains(self.press(self.admin, 'archive', 'quotations', quotation), 'cannot be archived yet: it is not finished')
                hidden = status in ('draft', 'held', 'returned')        # the customer was never sent these
                self.assertEqual(self.press(self.customer, 'archive', 'quotations', quotation).status_code, 404 if hidden else 200)
                self.assertEqual(self.where(quotation), [])
                quotation.delete()

    def test_quotations_go_and_come_back_with_their_request(self):
        sr = self.finished(days=1)
        quotation = self.quotation(sr, 'accepted')
        for user in (self.admin, self.customer, self.handyman):
            self.press(user, 'archive', 'requests', sr)
        self.assertEqual(self.where(quotation), ALL)
        self.press(self.customer, 'unarchive', 'quotations', quotation)
        self.assertEqual([self.where(r) for r in (quotation, sr)], [['admin', 'handyman']] * 2)

    def test_materials_follow_their_quotation(self):
        def shown(user, page, query=''):
            self.client.force_login(user)
            answer = self.client.get(reverse(page) + query)
            self.assertEqual(answer.status_code, 200)
            rows = answer.context['purchase_requests' if user == self.admin else 'purchases']
            return [p.items for p in rows] == ['Copper pipe']
        mine, admins = (self.handyman, 'payments:my_materials'), (self.admin, 'payments:admin_materials')
        quotation = self.quotation(self.finished(days=1), 'accepted')
        purchase = MaterialPurchaseRequest.objects.create(
            request=quotation.request, handyman=self.handyman, items='Copper pipe', estimated_cost=100,
            status=MaterialPurchaseRequest.FORWARDED, quotation=quotation)
        self.assertTrue(shown(*mine) and shown(*admins))
        self.assertContains(self.press(self.handyman, 'archive', 'quotations', quotation), 'Copper pipe')
        self.assertEqual((shown(*mine), shown(*admins)), (False, True))
        self.assertTrue(shown(*mine, f'?material={purchase.pk}'))
        self.press(self.handyman, 'unarchive', 'quotations', quotation)
        self.assertTrue(shown(*mine))
        self.press(self.admin, 'archive', 'requests', quotation.request)
        self.assertEqual((shown(*mine), shown(*admins)), (True, False))
        self.assertTrue(shown(*admins, f'?find=mr-{purchase.pk}'))
        self.press(self.customer, 'archive', 'quotations', quotation)
        self.assertNotContains(self.detail_of(self.customer, quotation), 'Shop receipt')
        receipt = MaterialReceipt(purchase_request=purchase, uploaded_by=self.handyman, image='x.png', amount_spent=50)
        MaterialReceipt.objects.bulk_create([receipt])
        self.assertTrue(shown(*admins), 'a receipt waits for a check')
        MaterialReceipt.objects.update(status=MaterialReceipt.APPROVED)
        self.assertFalse(shown(*admins))
        self.assertContains(self.detail_of(self.admin, quotation), 'Shop receipt')
        for query in ('?material=x', '?material=%C2%B2', '?find=mr-', '?find=rc-99999999999999999999'):
            shown(*mine, query)
            shown(*admins, query)

    def detail_of(self, user, quotation):
        self.client.force_login(user)
        return self.client.get(reverse('archive:detail', args=['quotations', quotation.pk]))

    def test_the_buttons_of_a_list_need_no_extra_queries(self):
        for days in range(1, 4):
            sr = self.finished(days=days)
            self.complaint(sr)
            self.quotation(sr, 'accepted')
        context = {'request': RequestFactory().get('/')}
        context['request'].user = self.admin
        for kind in ('requests', 'appointments', 'jobs', 'quotations', 'invoices', 'complaints'):
            rows = list(services.in_lists(services.own(kind, self.admin, 'admin'), kind, self.admin))
            with self.subTest(kind), self.assertNumQueries(0):
                self.assertEqual([archive_button(context, kind, row, stay=True)['shown'] for row in rows], [True] * 3)

    def test_both_ways_to_ask_if_a_record_is_finished_agree(self):
        requests = [self.finished(days=1, status=status) for status in ('completed', 'cancelled', 'booked')]
        for status in dict(Quotation.STATUS_CHOICES):       # a request has one live quotation at most
            if status != 'replaced':
                self.quotation(self.finished(days=1), status)
                self.quotation(self.finished(days=1, status='booked'), status)
        self.complaint(requests[0])
        self.complaint(requests[0], Complaint.PENDING)
        self.invoice(requests[0], timezone.now(), Invoice.ISSUED, Invoice.ADDITIONAL)
        for kind in services.KINDS:
            done = set(services.finished(kind, self.admin, 'admin').values_list('pk', flat=True))
            for record in services.own(kind, self.admin, 'admin'):
                self.assertEqual(services.is_finished(kind, record), record.pk in done, (kind, record.status))

    def test_a_button_in_a_list_keeps_the_person_in_the_list(self):
        visit = self.finished(days=1).appointments.get()
        self.client.force_login(self.customer)
        url, page = reverse('archive:archive', args=['appointments', visit.pk]), reverse('customer_portal:appointments') + '?show=past'
        self.assertRedirects(self.client.post(url, {'next': page, 'stay': '1'}), page)
        self.client.post(reverse('archive:unarchive', args=['appointments', visit.pk]))
        answer = self.client.post(url, {'next': 'https://evil.example/', 'stay': '1'})
        self.assertRedirects(answer, reverse('archive:detail', args=['appointments', visit.pk]))

    def test_the_buttons_are_on_the_pages(self):
        sr = self.finished(days=1, service='Oldthing')
        case, active = self.complaint(sr), self.finished(status='assigned')
        ticket = Ticket.objects.create(opened_by=self.customer, subject='x', status=Ticket.CLOSED, closed_at=timezone.now())
        invoice = self.subscription_invoice()
        job = sr.jobs.get()
        visit, paid = sr.appointments.get(), sr.invoices.get()
        quote = self.quotation(sr, 'accepted')
        Quotation.objects.filter(pk=quote.pk).update(materials_amount=100)
        direct = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='x', status=Job.COMPLETED,
                                    completed_at=timezone.now())
        helpdesk = reverse('helpdesk:list') + '?status=closed'
        own_ticket = Ticket.objects.create(opened_by=self.handyman, subject='x', status=Ticket.CLOSED, closed_at=timezone.now())
        pages = [       # who, the page, the record, and whether the page is a list (the person then stays there)
            (self.admin, reverse('bookings:admin_requests'), 'requests', sr, True),
            (self.admin, reverse('bookings:admin_request_detail', args=[sr.pk]), 'requests', sr, False),
            (self.admin, reverse('accounts_admin:work_progress'), 'requests', sr, True),
            (self.admin, reverse('accounts_admin:work_progress'), 'jobs', direct, True),
            (self.admin, reverse('accounts_admin:work_progress_job', args=[job.pk]), 'requests', sr, False),
            (self.admin, reverse('jobs:list'), 'requests', sr, True),
            (self.admin, reverse('accounts_admin:appointments'), 'appointments', visit, True),
            (self.admin, reverse('accounts_admin:appointment_detail', args=[visit.pk]), 'appointments', visit, False),
            (self.admin, reverse('accounts_admin:complaints'), 'complaints', case, True),
            (self.admin, reverse('accounts_admin:complaint_case', args=[case.pk]), 'complaints', case, False),
            (self.admin, helpdesk, 'tickets', ticket, True),
            (self.admin, reverse('helpdesk:detail', args=[ticket.pk]), 'tickets', ticket, False),
            (self.admin, reverse('payments:invoice_list'), 'invoices', invoice, True),
            (self.admin, reverse('payments:invoice_list'), 'invoices', paid, True),
            (self.customer, reverse('customer_portal:requests'), 'requests', sr, True),
            (self.customer, reverse('customer_portal:request_submitted', args=[sr.pk]), 'requests', sr, False),
            (self.customer, reverse('jobs:list'), 'requests', sr, True),
            (self.customer, reverse('customer_portal:appointments'), 'appointments', visit, True),
            (self.customer, reverse('bookings:my_appointments'), 'appointments', visit, True),
            (self.customer, reverse('payments:my_invoices'), 'invoices', paid, True),
            (self.customer, reverse('payments:invoice_detail', args=[paid.pk]), 'invoices', paid, False),
            (self.customer, reverse('complaints:list'), 'complaints', case, True),
            (self.customer, reverse('complaints:detail', args=[case.pk]), 'complaints', case, False),
            (self.customer, helpdesk, 'tickets', ticket, True),
            (self.customer, reverse('helpdesk:detail', args=[ticket.pk]), 'tickets', ticket, False),
            (self.admin, reverse('payments:quotation_list'), 'quotations', quote, True),
            (self.admin, reverse('payments:material_quotation_list'), 'quotations', quote, True),
            (self.admin, reverse('payments:quotation_detail_admin', args=[quote.pk]), 'quotations', quote, False),
            (self.customer, reverse('payments:my_quotations'), 'quotations', quote, True),
            (self.customer, reverse('payments:quotation_detail', args=[quote.pk]), 'quotations', quote, False),
            (self.handyman, reverse('payments:my_estimates'), 'quotations', quote, True),
            (self.handyman, reverse('payments:handyman_quotation_detail', args=[quote.pk]), 'quotations', quote, False),
            (self.handyman, reverse('dashboard:job_completed') + f'?job=j{job.pk}', 'requests', sr, False),
            (self.handyman, reverse('dashboard:job_completed') + f'?job=j{direct.pk}', 'jobs', direct, False),
            (self.handyman, reverse('dashboard:job_requests'), 'requests', sr, True),
            (self.handyman, reverse('dashboard:report_customer'), 'complaints', case, True),
            (self.handyman, helpdesk, 'tickets', own_ticket, True),
            (self.handyman, reverse('helpdesk:detail', args=[own_ticket.pk]), 'tickets', own_ticket, False),
            (self.handyman, reverse('payments:my_subscription'), 'invoices', invoice, True),
        ]
        for user, page, kind, record, is_list in pages:
            with self.subTest(page, user=user.role, kind=kind):
                ArchiveEntry.objects.all().delete()
                self.client.force_login(user)
                url = reverse('archive:archive', args=[kind, record.pk])
                html = self.client.get(page).content.decode()
                self.assertIn(url, html)
                self.assertEqual('name="stay"' in html.split(url)[1].split('</form>')[0], is_list)
                # the answer is shown once, and a list does not show the record any more
                answer = self.client.post(url, {'next': page, **({'stay': '1'} if is_list else {})}, follow=True)
                self.assertContains(answer, 'Only your portal changed.', count=1)
                self.assertNotContains(answer, url)
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(reverse('bookings:admin_request_detail', args=[active.pk])), '/archive/requests/')


class BackToTheListsTests(Base):
    def check_back(self, make, left):
        sr = self.finished()
        run_archive()
        self.assertEqual(self.where(sr), ALL)
        make(sr)
        self.assertEqual(self.where(sr), left)

    def test_something_new_brings_it_back_for_the_people_it_concerns(self):
        self.check_back(lambda sr: self.complaint(sr, Complaint.PENDING), [])
        self.check_back(self.refund, ['handyman'])
        self.check_back(lambda sr: self.invoice(sr, timezone.now(), Invoice.ISSUED, Invoice.ADDITIONAL), ['handyman'])
        self.check_back(lambda sr: Ticket.objects.create(opened_by=self.customer, subject='x', job=sr.jobs.first()), ['handyman'])

    def test_status_that_is_not_finished_any_more(self):
        def reopen(sr):
            sr.status = 'assigned'
            sr.save()
        self.check_back(reopen, [])

    def test_closed_matters_do_not_bring_it_back(self):
        self.check_back(self.complaint, ALL)

    def test_it_is_archived_again_after_the_new_matter_is_closed(self):
        sr = self.finished()
        run_archive()
        case = self.complaint(sr, Complaint.PENDING)
        Complaint.objects.filter(pk=case.pk).update(status=Complaint.RESOLVED, resolved_at=timezone.now() - timedelta(days=40))
        run_archive()
        self.assertEqual(self.where(sr), ALL)

    def test_the_next_run_repairs_a_change_without_a_signal(self):
        sr = self.finished()
        run_archive()
        Job.objects.filter(service_request=sr).update(status=Job.IN_PROGRESS)
        self.assertEqual(run_archive()['back'], 3)
        self.assertEqual(self.where(sr), [])

    def test_a_deleted_record_leaves_the_archive(self):
        case = self.complaint(self.finished(days=1))
        self.press(self.admin, 'archive', 'complaints', case)
        case.delete()
        self.assertEqual(ArchiveEntry.objects.count(), 0)


class ReviewTests(Base):
    """The corrections asked for in the review."""
    def completion(self, sr, status=JobCompletion.WAITING, **extra):
        return JobCompletion.objects.create(job=sr.jobs.get(), status=status, deadline=timezone.now(), **extra)

    def old(self, model, pk, **values):
        model.objects.filter(pk=pk).update(**values)

    def test_an_administrator_without_staff_access_can_still_open_the_payment_pages(self):
        plain = User.objects.create_user('plainadmin', password='x', role='admin')      # no archive, but no crash
        sr = self.finished()
        run_archive()
        self.client.force_login(plain)
        self.assertEqual(self.client.get(reverse('payments:admin_materials')).status_code, 200)
        self.assertEqual(self.press(plain, 'archive', 'requests', sr).status_code, 403)

    # ---- the customer's confirmation
    def test_nothing_is_archived_before_the_customer_confirms_the_job(self):
        sr = self.finished()
        completion = self.completion(sr)
        run_archive()
        self.assertEqual(self.where(sr), [])
        for user, why in ((self.admin, 'the customer has not confirmed that the job is complete'),
                          (self.handyman, 'the customer has not confirmed that the job is complete'),
                          (self.customer, 'you have not confirmed that the job is complete')):
            self.assertContains(self.press(user, 'archive', 'requests', sr), why)
            self.assertContains(self.press(user, 'archive', 'jobs', sr.jobs.get()), why)
        completion.confirm(self.customer)
        for user in (self.admin, self.customer, self.handyman):
            self.press(user, 'archive', 'requests', sr)
        self.assertEqual(self.where(sr), ALL)

    def test_a_reported_problem_keeps_it_until_it_is_settled(self):
        sr = self.finished()
        completion = self.completion(sr, JobCompletion.PROBLEM)
        for user in (self.admin, self.customer, self.handyman):
            self.assertContains(self.press(user, 'archive', 'requests', sr), 'a problem reported on the job is not settled')
        completion.settle_problem()
        run_archive()
        self.assertEqual(self.where(sr), ALL)

    def test_a_job_alone_also_waits_for_the_confirmation(self):
        job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='x', status=Job.COMPLETED,
                                 completed_at=timezone.now() - timedelta(days=60))
        completion = JobCompletion.objects.create(job=job, deadline=timezone.now())
        run_archive()
        self.assertEqual(self.where(job), [])
        completion.confirm(self.customer)
        run_archive()
        self.assertEqual(self.where(job), ALL)

    def test_the_30_days_count_from_the_confirmation(self):
        sr = self.finished(days=60)
        completion = self.completion(sr, JobCompletion.CONFIRMED, responded_at=timezone.now() - timedelta(days=5))
        run_archive()
        self.assertEqual(self.where(sr), [])
        self.old(JobCompletion, completion.pk, responded_at=timezone.now() - timedelta(days=40))
        run_archive()
        self.assertEqual(self.where(sr), ALL)

    # ---- back to the lists
    def test_completion_and_payout_changes_bring_it_back_at_once(self):
        sr = self.finished()
        completion = self.completion(sr, JobCompletion.CONFIRMED, responded_at=timezone.now() - timedelta(days=50))
        payout = HandymanPayout.objects.get(job__service_request=sr)
        run_archive()
        self.assertEqual(self.where(sr), ALL)
        payout.status = HandymanPayout.PAID
        payout.save()
        self.assertEqual(self.where(sr), ['customer'])
        completion.status = JobCompletion.PROBLEM
        completion.save()
        self.assertEqual(self.where(sr), [])

    def test_a_deleted_payout_brings_it_back(self):
        sr = self.finished()
        run_archive()
        HandymanPayout.objects.get(job__service_request=sr).delete()
        self.assertEqual(self.where(sr), ['customer'])

    def test_updates_without_a_signal_are_found(self):
        cases = {
            'payout': (lambda sr: HandymanPayout.objects.filter(job__service_request=sr).update(status='paid'), ['customer']),
            'completion': (lambda sr: JobCompletion.objects.filter(job__service_request=sr).update(status='waiting'), []),
            'request': (lambda sr: ServiceRequest.objects.filter(pk=sr.pk).update(status='booked'), []),
            'invoice': (lambda sr: sr.invoices.update(status=Invoice.ISSUED), ['handyman']),
            'complaint': (lambda sr: Complaint.objects.filter(job__service_request=sr).update(status='in_progress'), []),
        }
        for name, (change, left) in cases.items():
            with self.subTest(name):
                sr, same = self.finished(), self.finished()
                self.completion(sr, JobCompletion.CONFIRMED, responded_at=timezone.now() - timedelta(days=50))
                self.complaint(sr)
                run_archive()
                change(sr)
                services.restore_reopened()
                self.assertEqual(self.where(sr), left)
                self.assertEqual(self.where(same), ALL)

    def test_both_ways_of_restoring_agree(self):
        changes = [lambda sr: HandymanPayout.objects.filter(job__service_request=sr).update(status='paid'),
                   lambda sr: sr.invoices.update(status=Invoice.ISSUED), lambda sr: None]
        pairs = [(self.finished(), self.finished(), change) for change in changes]
        run_archive()
        for one, two, change in pairs:
            change(one)
            change(two)
            services.recheck('requests', one.pk)
        services.restore_reopened()
        for one, two, _ in pairs:
            self.assertEqual(self.where(one), self.where(two))

    @override_settings(ARCHIVE_AUTOMATIC=True)
    def test_the_website_finds_them_between_two_runs(self):
        sr = self.finished()
        run_if_due()
        HandymanPayout.objects.update(status='paid')
        self.client.force_login(self.customer)
        self.client.get(LIST)
        self.assertEqual(self.where(sr), ['customer'])

    # ---- the age of a cancelled job
    def test_a_cancelled_job_counts_from_the_day_it_was_cancelled(self):
        def job(created, cancelled):
            job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='x', status=Job.CANCELLED)
            self.old(Job, job.pk, created_at=timezone.now() - timedelta(days=created), updated_at=timezone.now() - timedelta(days=cancelled))
            return job
        recent, old = job(created=90, cancelled=2), job(created=90, cancelled=40)
        run_archive()
        self.assertEqual([self.where(recent), self.where(old)], [[], ALL])

    # ---- the order of the page
    def test_the_latest_archived_comes_first_also_on_the_same_day(self):
        sr = self.finished(days=1)
        visit, invoice = sr.appointments.get(), sr.invoices.get()
        noon = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        for minutes, (kind, record) in enumerate((('requests', self.finished(days=1, status='cancelled')), ('appointments', visit), ('invoices', invoice))):
            self.press(self.admin, 'archive', kind, record)
            ArchiveEntry.objects.filter(kind=kind).update(archived_at=noon + timedelta(minutes=minutes))
        self.client.force_login(self.admin)
        kinds = [r['kind'] for r in self.client.get(LIST).context['rows']]
        self.assertEqual(kinds[:2], ['invoices', 'appointments'])
        self.assertIn(kinds[2], ('requests', 'appointments'))

    # ---- by hand and automatic follow the same rule
    def test_a_finished_job_of_an_open_request_is_also_archived_automatically(self):
        sr, unconfirmed = self.finished(), self.finished(confirmed=False)
        ServiceRequest.objects.update(status='booked')
        run_archive()
        self.assertEqual([self.where(sr.jobs.get()), self.where(unconfirmed.jobs.get()), self.where(sr)], [ALL, ['customer'], []])

    def test_a_job_of_a_finished_request_takes_the_request_with_it(self):
        sr = self.finished(days=1)
        self.press(self.handyman, 'archive', 'jobs', sr.jobs.get())
        self.assertEqual([self.where(sr), self.where(sr.jobs.get())], [['handyman']] * 2)
        self.assertEqual(list(ArchiveEntry.objects.values_list('kind', flat=True)), ['requests'])

    # ---- unarchiving a request with records that were archived before it
    def test_unarchive_with_records_that_were_archived_earlier(self):
        sr = self.finished(days=1)
        visit, invoice, quotation = sr.appointments.get(), sr.invoices.get(), self.quotation(sr, 'accepted')
        self.press(self.customer, 'archive', 'appointments', visit)                 # by hand: a choice of its own
        ArchiveEntry.objects.create(user=self.customer, kind='quotations', object_id=quotation.pk,
                                    archived_at=timezone.now(), automatic=True)     # by an earlier automatic run
        self.press(self.customer, 'archive', 'requests', sr)
        self.press(self.customer, 'unarchive', 'requests', sr)
        self.assertEqual([self.where(r) for r in (sr, quotation, invoice, visit)], [[], [], [], ['customer']])

    def test_the_record_that_was_clicked_always_comes_back(self):
        sr = self.finished(days=1)
        visit = sr.appointments.get()
        self.press(self.customer, 'archive', 'appointments', visit)
        self.press(self.customer, 'archive', 'requests', sr)
        self.press(self.customer, 'unarchive', 'appointments', visit)
        self.assertEqual([self.where(visit), self.where(sr)], [[], []])

    # ---- a large database
    def test_the_run_needs_the_same_queries_for_any_number_of_customers(self):
        ArchiveSchedule.load()

        def count():
            with CaptureQueriesContext(connection) as queries:
                run_archive()
            return len(queries)
        for n in range(2):
            self.finished(customer=User.objects.create_user(username=f'c{n}', email=f'c{n}@example.com', password='x', role='customer'))
        few = count()
        ArchiveEntry.objects.all().delete()
        for n in range(2, 12):
            self.finished(customer=User.objects.create_user(username=f'c{n}', email=f'c{n}@example.com', password='x', role='customer'))
        self.assertEqual(count(), few)

    @override_settings(ARCHIVE_BATCH=4)
    def test_one_visit_archives_a_limited_number_and_the_next_ones_do_the_rest(self):
        requests = [self.finished() for _ in range(4)]
        run_if_due()
        self.assertEqual(ArchiveEntry.objects.count(), 4)
        self.assertLessEqual(ArchiveSchedule.load().next_run_at, timezone.now())
        for _ in range(4):
            run_if_due()
        self.assertEqual([self.where(sr) for sr in requests], [ALL] * 4)
        self.assertGreater(ArchiveSchedule.load().next_run_at, timezone.now() + timedelta(days=29))

    # ---- tickets in the archived request
    def test_tickets_are_in_the_request_only_for_the_person_who_opened_them(self):
        sr = self.finished(days=1)
        theirs, his = (Ticket.objects.create(opened_by=user, subject=subject, job=sr.jobs.get(), status=Ticket.CLOSED, closed_at=timezone.now())
                       for user, subject in ((self.customer, 'CUSTOMER TICKET'), (self.handyman, 'HANDYMAN TICKET')))
        for user, sees in ((self.admin, (True, True)), (self.customer, (True, False)), (self.handyman, (False, True))):
            self.press(user, 'archive', 'requests', sr)
            html = self.client.get(reverse('archive:detail', args=['requests', sr.pk])).content.decode()
            self.assertEqual((theirs.subject in html, his.subject in html), sees, user.role)


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.sr = self.finished()
        self.case = self.complaint(self.sr, internal_notes='SECRET NOTE')
        ComplaintMessage.objects.create(complaint=self.case, author=self.admin, recipient=self.customer, kind='enquiry', body='ONLY FOR CORA')
        self.stranger = self.finished(customer=self.other_customer, service='Gate repair')
        run_archive()

    def keys(self, user, query=''):
        self.client.force_login(user)
        return [(r['kind'], r['reference']) for r in self.client.get(LIST + query).context['rows']]

    def detail(self, user, kind, pk):
        self.client.force_login(user)
        return self.client.get(reverse('archive:detail', args=[kind, pk]))

    def test_login_is_needed(self):
        self.assertEqual(self.client.get(LIST).status_code, 302)

    def test_each_person_sees_only_their_own(self):
        self.assertEqual({r for k, r in self.keys(self.admin, '?type=requests')}, {self.sr.reference, self.stranger.reference})
        self.assertEqual(self.keys(self.customer, '?type=requests'), [('requests', self.sr.reference)])
        self.assertEqual(len(self.keys(self.handyman, '?type=requests')), 2)
        self.assertEqual(self.keys(self.other_handyman), [])
        self.assertEqual(self.keys(self.handyman, '?type=invoices'), [])

    def test_opening_someone_elses_record_is_404(self):
        visit, invoice = self.sr.appointments.get(), self.sr.invoices.get()
        for kind, record in (('requests', self.sr), ('appointments', visit), ('complaints', self.case), ('invoices', invoice)):
            for user in (self.other_customer, self.other_handyman):
                self.assertEqual(self.detail(user, kind, record.pk).status_code, 404)
            for user in (self.admin, self.customer):
                self.assertEqual(self.detail(user, kind, record.pk).status_code, 200)
        self.assertEqual(self.detail(self.handyman, 'invoices', invoice.pk).status_code, 404)
        self.assertEqual(self.detail(self.admin, 'users', 1).status_code, 404)

    def test_a_handyman_who_declined_does_not_see_the_request(self):
        ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=self.other_handyman, status='rejected', sent_by=self.admin)
        self.assertEqual(self.detail(self.other_handyman, 'requests', self.sr.pk).status_code, 404)

    def test_record_that_is_not_archived_is_404(self):
        self.assertEqual(self.detail(self.admin, 'requests', self.finished(days=1).pk).status_code, 404)

    def test_private_things_stay_private(self):
        invoice, payout = self.sr.invoices.get().number, HandymanPayout.objects.get(job__service_request=self.sr).number
        page = self.detail(self.customer, 'requests', self.sr.pk)
        self.assertContains(page, invoice)
        self.assertNotContains(page, payout)
        page = self.detail(self.handyman, 'requests', self.sr.pk)
        self.assertContains(page, payout)
        self.assertNotContains(page, invoice)
        for user in (self.customer, self.handyman):
            self.assertNotContains(self.detail(user, 'complaints', self.case.pk), 'SECRET NOTE')
        self.assertNotContains(self.detail(self.handyman, 'complaints', self.case.pk), 'ONLY FOR CORA')
        self.assertContains(self.detail(self.customer, 'complaints', self.case.pk), 'ONLY FOR CORA')

    def test_search_type_and_month(self):
        self.assertEqual(self.keys(self.admin, '?q=gate&type=requests'), [('requests', self.stranger.reference)])
        self.assertEqual(self.keys(self.admin, '?q=Cora+Test&type=requests'), [('requests', self.sr.reference)])
        self.assertEqual(self.keys(self.admin, '?q=Cora+Ivan&type=requests'), [])
        visit = self.sr.appointments.get()
        self.assertEqual(self.keys(self.admin, f'?q=apt-{1000 + visit.pk}'), [('appointments', f'APT-{1000 + visit.pk}')])
        self.assertEqual(self.keys(self.customer, f'?q=apt-{1000 + visit.pk}'), [('appointments', f'APT-{1000 + visit.pk}')])
        ArchiveEntry.objects.filter(kind='requests', object_id=self.sr.pk).update(archived_at=timezone.now() - timedelta(days=70))
        month = timezone.localtime(timezone.now() - timedelta(days=70)).strftime('%Y-%m')
        self.assertEqual(self.keys(self.admin, f'?month={month}&type=requests'), [('requests', self.sr.reference)])

    def test_strange_addresses_do_not_break_the_page(self):
        self.client.force_login(self.admin)
        for query in ('?type=x&month=2026-99', '?month=abc', '?page=999', '?page=-1', '?q=%00', '?q=APT-99999999999999999999',
                      '?q=APT-%C2%B2', '?q=' + 'a+' * 500):
            with self.subTest(query):
                self.assertEqual(self.client.get(LIST + query).status_code, 200)

    def test_five_a_page_and_the_filter_stays(self):
        for _ in range(6):
            self.finished()
        run_archive()
        self.assertEqual(len(self.keys(self.admin, '?type=requests')), 5)
        self.assertContains(self.client.get(LIST + '?type=requests'), 'type=requests&amp;page=2')
        self.assertEqual(len(self.keys(self.admin, '?type=requests&page=2')), 3)

    def test_read_only(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(LIST).status_code, 405)
        url = reverse('archive:detail', args=['requests', self.sr.pk])
        self.assertEqual(self.client.post(url).status_code, 405)
        self.client.post(reverse('complaints:internal_note', args=[self.case.pk]), {'internal_notes': 'changed'})
        self.case.refresh_from_db()
        self.assertEqual(self.case.internal_notes, 'SECRET NOTE')
        job = self.sr.jobs.get()
        self.client.post(reverse('jobs:flag', args=[job.pk]), {'reason': 'changed'})
        job.refresh_from_db()
        self.assertFalse(job.is_flagged)

    def test_text_is_escaped(self):
        ServiceRequest.objects.filter(pk=self.sr.pk).update(problem_description='<script>x</script>')
        self.assertNotContains(self.detail(self.admin, 'requests', self.sr.pk), '<script>x</script>')


class NormalListTests(Base):
    def test_archived_records_leave_the_lists(self):
        sr = self.finished(service='Oldthing')
        case = self.complaint(sr)
        job, invoice = sr.jobs.get(), sr.invoices.get()
        pages = [
            (self.admin, 'bookings:admin_requests', sr.reference), (self.admin, 'accounts_admin:appointments', sr.reference),
            (self.admin, 'accounts_admin:complaints', case.reference), (self.admin, 'accounts_admin:work_progress', job.reference),
            (self.admin, 'payments:invoice_list', invoice.number), (self.customer, 'customer_portal:requests', sr.reference),
            (self.customer, 'customer_portal:appointments', 'Oldthing'), (self.customer, 'bookings:my_appointments', sr.reference),
            (self.customer, 'complaints:list', case.reference), (self.customer, 'jobs:list', job.reference),
            (self.handyman, 'dashboard:job_completed', 'Oldthing'), (self.handyman, 'dashboard:job_requests', 'Oldthing'),
            (self.handyman, 'dashboard:report_customer', f'?complaint={case.pk}'),
        ]
        for archived in (False, True):
            if archived:
                run_archive()
            for user, name, text in pages:
                with self.subTest(name, archived=archived):
                    self.client.force_login(user)
                    page = self.client.get(reverse(name))
                    (self.assertNotContains if archived else self.assertContains)(page, text)

    def test_old_links_still_open(self):
        sr = self.finished(service='Oldthing')
        case = self.complaint(sr)
        run_archive()
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(reverse('dashboard:report_customer') + f'?complaint={case.pk}'), case.reference)
        self.client.force_login(self.admin)
        for name, pk in (('bookings:admin_request_detail', sr.pk), ('accounts_admin:complaint_case', case.pk)):
            self.assertEqual(self.client.get(reverse(name, args=[pk])).status_code, 200)

    def test_reports_and_history_do_not_change(self):
        self.finished(days=40, service='Oldthing')
        pages = [(self.admin, reverse('reports:job_summary')), (self.customer, reverse('payments:payment_history')),
                 (self.customer, reverse('customer_portal:history')), (self.handyman, reverse('payments:my_earnings'))]

        def look():
            found = []
            for user, url in pages:
                self.client.force_login(user)
                html = self.client.get(url).content.decode()
                found.append((html.count('Oldthing'), html.count('1,000.00'), html.count('900.00')))
            return found
        before = look()
        run_archive()
        self.assertEqual(look(), before)
        self.assertTrue(all(any(counts) for counts in before[1:]), before)


class InvoiceRefundBadgeTests(Base):
    """The customer's Archive shows refunds on invoices, like their invoice list; the admin keeps the invoice status."""

    def setUp(self):
        super().setUp()
        self.sr = self.finished()
        self.inv = self.sr.invoices.get()
        Refund.objects.create(invoice=self.inv, amount=1000, reason='other', status=Refund.COMPLETED,
                              kind=Refund.REFUND)
        run_archive()

    def row(self, user):
        self.client.force_login(user)
        rows = self.client.get(LIST + '?type=invoices').context['rows']
        return next(r for r in rows if r['reference'] == self.inv.number)

    def detail(self, user, kind, pk):
        self.client.force_login(user)
        return self.client.get(reverse('archive:detail', args=[kind, pk])).content.decode()

    def test_customer_sees_refunded(self):
        r = self.row(self.customer)
        self.assertEqual((r['status_label'], r['status']), ('Refunded', 'closed'))
        self.assertIn('Refunded', self.detail(self.customer, 'invoices', self.inv.pk))
        self.assertIn('refunded', self.detail(self.customer, 'requests', self.sr.pk))

    def test_admin_keeps_the_invoice_status(self):
        r = self.row(self.admin)
        self.assertEqual((r['status_label'], r['status']), (self.inv.status_label, 'paid'))
        page = self.detail(self.admin, 'invoices', self.inv.pk)
        self.assertNotIn('>Refunded<', page)

    def test_paid_without_refund_unchanged_for_the_customer(self):
        Refund.objects.update(status=Refund.CANCELLED)
        r = self.row(self.customer)
        self.assertEqual((r['status_label'], r['status']), (self.inv.status_label, 'paid'))

    def test_part_refund_keeps_paid(self):
        Refund.objects.update(amount=100)
        self.assertEqual(self.row(self.customer)['status_label'], self.inv.status_label)
