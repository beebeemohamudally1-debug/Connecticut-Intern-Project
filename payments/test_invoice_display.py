"""The customer's invoice list and job invoice page once an invoice is paid or refunded."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import ServiceRequest

from .invoice_display import customer_badge, customer_money
from .models import Invoice, Refund

D = Decimal


class InvoiceBase(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user('adm', password='x', role='admin')
        cls.customer = User.objects.create_user('cus', password='x', role='customer')
        cls.sr = ServiceRequest.objects.create(customer=cls.customer)

    def setUp(self):
        self.invoice = Invoice.objects.create(
            number='INV-D-1', invoice_type=Invoice.JOB, request=self.sr, total_amount=D('5000'),
            due_date=date.today() + timedelta(days=7), status=Invoice.ISSUED)
        self.page = reverse('payments:invoice_detail', args=[self.invoice.pk])
        self.client.force_login(self.customer)

    def pay(self, amount='5000'):
        self.invoice.confirm_payment(self.admin, amount=D(amount), date_received=date.today(),
                                     reference=f'R{amount}', token=uuid.uuid4())
        self.invoice.refresh_from_db()

    def refund(self, amount, kind=Refund.REFUND, complete=False):
        refund = self.invoice.record_refund(self.admin, amount=D(amount), kind=kind, reason=Refund.CANCELLED_JOB)
        if complete:
            Refund.objects.filter(pk=refund.pk).update(status=Refund.COMPLETED)
        return refund

    def listing(self):
        return self.client.get(reverse('payments:my_invoices')).content.decode()


class InvoiceDisplayTests(InvoiceBase):

    def test_unpaid_keeps_how_to_pay_and_due_date(self):
        r = self.client.get(self.page)
        self.assertContains(r, 'How to pay')
        self.assertContains(r, 'Pay before')
        self.assertIsNotNone(r.context['form'])
        self.assertIn('due ', self.listing())

    def test_partly_paid_still_takes_payments(self):
        self.pay('2000')
        self.assertContains(self.client.get(self.page), 'How to pay')
        self.assertEqual(customer_badge(self.invoice), 'Partly paid')

    def test_paid_shows_payment_box(self):
        self.pay()
        r = self.client.get(self.page)
        self.assertNotContains(r, 'How to pay')
        self.assertNotContains(r, 'Pay before')
        self.assertContains(r, '<h2>Payment</h2>', html=False)
        self.assertContains(r, 'Paid in full. Your receipts are listed below.')
        page = self.listing()
        self.assertNotIn('due ', page)
        self.assertIn('>Paid<', page)

    def test_refund_in_progress_then_completed(self):
        self.pay()
        refund = self.refund('5000')
        self.assertContains(self.client.get(self.page), 'Refund being processed')
        self.assertIn('Refund in progress', self.listing())
        Refund.objects.filter(pk=refund.pk).update(status=Refund.COMPLETED)
        r = self.client.get(self.page)
        self.assertContains(r, '<h2>Refund</h2>', html=False)
        self.assertContains(r, 'Paid in full, then refunded.')
        self.assertIn('>Refunded<', self.listing())

    def test_part_refund_keeps_paid_badge(self):
        self.pay()
        self.refund('800', complete=True)                 # e.g. unused materials
        self.assertEqual(customer_badge(self.invoice), 'Paid')
        self.assertContains(self.client.get(self.page), 'Part of your payment was refunded.')

    def test_credit(self):
        self.pay()
        self.refund('5000', kind=Refund.CREDIT, complete=True)
        self.assertEqual(customer_badge(self.invoice), 'Credited')
        self.assertContains(self.client.get(self.page), 'Credited')

    def test_cancelled_refund_ignored(self):
        self.pay()
        refund = self.refund('5000')
        Refund.objects.filter(pk=refund.pk).update(status=Refund.CANCELLED)
        self.assertEqual(customer_badge(self.invoice), 'Paid')
        self.assertEqual(customer_money(self.invoice)['title'], 'Payment')

    def test_refund_before_paid_in_full_stops_payments(self):
        self.pay('2000')
        self.refund('2000', complete=True)
        r = self.client.get(self.page)
        self.assertNotContains(r, 'How to pay')
        self.assertIsNone(r.context['form'])
        self.assertContains(r, 'nothing more is due')
        self.client.post(self.page, {'amount': '3000', 'date_sent': date.today().isoformat(), 'reference': 'LATE'})
        self.assertEqual(self.invoice.payments.count(), 1)
        self.assertNotIn('due ', self.listing())
        self.assertEqual(customer_badge(self.invoice), 'Refunded')


class RefundClosesPaymentsTests(InvoiceBase):
    """Second review: a refund on a partly paid invoice ends payments, on every page and in the backend."""

    def setUp(self):
        super().setUp()
        self.pay('2000')
        self.refund('2000', complete=True)

    def test_customer_page_heading_and_balance(self):
        r = self.client.get(self.page)
        self.assertContains(r, 'A refund was recorded on this invoice, so nothing more is due.')
        self.assertNotContains(r, 'Pay the remaining balance')
        self.assertContains(r, 'Refunded or being refunded')
        self.assertEqual(r.context['balance'], 0)
        self.assertContains(r, '<span>Still to pay</span><span>MUR 0.00</span>', html=False)
        self.assertNotIn(' left', self.listing())
        self.assertNotContains(r, 'left after this payment')

    def test_admin_cannot_confirm_more(self):
        with self.assertRaisesMessage(ValidationError, 'takes no more payments'):
            self.invoice.confirm_payment(self.admin, amount=D('3000'), date_received=date.today(),
                                         reference='LATE', token=uuid.uuid4())
        with self.assertRaises(ValidationError):
            self.invoice.record_payment(self.admin, amount=D('3000'), date_received=date.today())
        self.invoice.refresh_from_db()
        self.assertEqual((self.invoice.status, self.invoice.confirmed_total), (Invoice.ISSUED, D('2000')))

    def test_admin_pages(self):
        self.client.force_login(self.admin)
        url = reverse('payments:invoice_record_payment', args=[self.invoice.pk])
        r = self.client.post(url, {'amount': '3000', 'date_received': date.today().isoformat(),
                                   'reference': 'LATE', 'token': str(uuid.uuid4()), 'submission': ''}, follow=True)
        self.assertContains(r, 'takes no more payments')
        self.assertEqual(self.invoice.payments.count(), 1)
        self.assertNotContains(self.client.get(reverse('payments:invoice_list')), f'href="{url}"')

    def test_a_reported_transfer_cannot_be_confirmed_either(self):
        Refund.objects.update(status=Refund.CANCELLED)
        report = self.invoice.record_payment(self.admin, amount=D('3000'), date_received=date.today())
        Refund.objects.update(status=Refund.COMPLETED)
        with self.assertRaises(ValidationError):
            self.invoice.confirm_payment(self.admin, amount=D('3000'), date_received=date.today(),
                                         reference=report.reference, token=uuid.uuid4(), submission=report)

    def test_cancelling_the_refund_reopens_payments(self):
        Refund.objects.update(status=Refund.CANCELLED)
        self.assertFalse(Invoice.objects.get(pk=self.invoice.pk).closed_by_refund)
        self.invoice.confirm_payment(self.admin, amount=D('3000'), date_received=date.today(),
                                     reference='LATE', token=uuid.uuid4())
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.PAID)
        self.assertContains(self.client.get(self.page), 'This invoice has been paid in full.')

    def test_pending_refund_also_closes_payments(self):
        Refund.objects.update(status=Refund.PENDING)
        self.assertTrue(Invoice.objects.get(pk=self.invoice.pk).closed_by_refund)
        self.assertContains(self.client.get(self.page), 'nothing more is due')


class RefundClosedReminderTests(InvoiceBase):
    """Third review: no overdue reminders or balances on an invoice closed by a refund."""

    def setUp(self):
        super().setUp()
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=date.today() - timedelta(days=3))
        self.invoice.refresh_from_db()
        self.pay('2000')
        self.refund_obj = self.refund('2000')                    # pending, as in the review

    def remind(self):
        from notifications.models import Notification
        from .overdue import CUSTOMER_TITLE, remind_overdue
        remind_overdue()
        return Notification.objects.filter(recipient=self.customer, title=CUSTOMER_TITLE)

    def test_no_reminder_while_a_refund_is_recorded(self):
        self.assertFalse(self.remind().exists())
        Refund.objects.filter(pk=self.refund_obj.pk).update(status=Refund.COMPLETED)
        self.assertFalse(self.remind().exists())

    def test_cancelled_refund_brings_reminders_back(self):
        Refund.objects.filter(pk=self.refund_obj.pk).update(status=Refund.CANCELLED)
        notes = self.remind()
        self.assertEqual(notes.count(), 1)
        self.assertIn('MUR 3,000.00', notes.get().message)

    def test_balance_and_overdue(self):
        invoice = Invoice.objects.get(pk=self.invoice.pk)
        self.assertEqual((invoice.closed_by_refund, invoice.is_overdue), (True, False))
        self.assertNotEqual(invoice.status_label, 'Overdue')
        Refund.objects.update(status=Refund.CANCELLED)
        invoice = Invoice.objects.get(pk=self.invoice.pk)
        self.assertEqual((invoice.closed_by_refund, invoice.is_overdue), (False, True))

    def test_admin_list_and_pdf(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('payments:invoice_list')).content.decode()
        self.assertNotIn('MUR 3,000.00 left', page)
        self.assertNotIn('Overdue', page.split(self.invoice.number)[1][:400])
        self.client.force_login(self.customer)
        pdf = self.client.get(reverse('payments:invoice_pdf', args=[self.invoice.pk]))
        self.assertEqual(pdf.status_code, 200)

    def test_finished_request_can_be_archived(self):
        from archive import services
        self.sr.status = 'cancelled'
        self.sr.save(update_fields=['status'])
        Refund.objects.update(status=Refund.COMPLETED)
        self.assertNotEqual(services.blocker(services.REQUESTS, self.sr, self.customer, 'customer'),
                            'an invoice is not paid')
        Refund.objects.update(status=Refund.CANCELLED)
        self.assertEqual(services.blocker(services.REQUESTS, self.sr, self.customer, 'customer'), 'an invoice is not paid')


class RefundClosedPdfArchiveTests(InvoiceBase):
    """Fourth review: the PDF and the Archive for an invoice closed by a refund; the admin list."""

    def setUp(self):
        super().setUp()
        self.pay('2000')
        self.refund_obj = self.refund('2000')                    # pending

    def pdf_args(self, user=None):
        from unittest import mock
        self.client.force_login(user or self.customer)
        from django.http import HttpResponse
        with mock.patch('payments.pdf_views.payment_document_pdf', return_value=HttpResponse(b'%PDF')) as made:
            self.client.get(reverse('payments:invoice_pdf', args=[self.invoice.pk]))
        args = made.call_args[0]
        return args[5], args[6]                     # details text, status

    def complete(self):
        self.refund_obj.status = Refund.COMPLETED
        self.refund_obj.save()

    def test_pdf_status_and_no_payment_details(self):
        details, status = self.pdf_args()
        self.assertEqual(status, 'Refund in progress')
        self.assertNotIn('Payment instructions', details)
        self.assertNotIn('Payment due by', details)
        self.complete()
        self.assertEqual(self.pdf_args()[1], 'Refunded')

    def test_pdf_still_payable_keeps_its_details(self):
        Refund.objects.update(status=Refund.CANCELLED)
        Invoice.objects.filter(pk=self.invoice.pk).update(payment_instructions='Bank: MCB 000')
        details, status = self.pdf_args()
        self.assertIn('Payment due by', details)
        self.assertIn('Payment instructions', details)
        self.assertNotIn('Refund', status)

    def test_pdf_paid_invoice_has_no_payment_details(self):
        Refund.objects.update(status=Refund.CANCELLED)
        self.pay('3000')
        details, status = self.pdf_args()
        self.assertNotIn('Payment due by', details)
        self.assertNotIn('Payment instructions', details)

    def test_archive_waits_for_the_refund_then_allows_it(self):
        from archive import services
        why = services.blocker(services.INVOICES, self.invoice, self.customer, 'customer')
        self.assertEqual(why, 'a refund or credit is being processed')
        self.complete()
        self.assertEqual(services.blocker(services.INVOICES, self.invoice, self.customer, 'customer'), '')
        self.assertTrue(services.is_finished(services.INVOICES, Invoice.objects.get(pk=self.invoice.pk)))
        services.archive(services.INVOICES, self.invoice, self.customer)
        self.assertTrue(services.is_archived(services.INVOICES, self.invoice, self.customer))
        self.refund_obj.status = Refund.CANCELLED        # payable again: it comes back out of the archive
        self.refund_obj.save()
        self.assertFalse(services.is_archived(services.INVOICES, self.invoice, self.customer))

    def test_archive_button_on_my_invoices(self):
        self.complete()
        page = self.client.get(reverse('payments:invoice_detail', args=[self.invoice.pk])).content.decode()
        self.assertIn('Archive', page)
        self.invoice.refresh_from_db()
        self.assertEqual((self.invoice.status, self.invoice.confirmed_total), (Invoice.ISSUED, D('2000')))   # records kept
        self.assertEqual(self.invoice.receipts.count(), 1)

    def test_admin_list(self):
        self.complete()
        self.client.force_login(self.admin)
        page = self.client.get(reverse('payments:invoice_list')).content.decode()
        row = page.split(self.invoice.number)[1][:900]
        self.assertIn('>Refunded<', row)
        self.assertNotIn('due ', row.split('</span></span>')[0])
        self.assertNotIn('Confirm payment', row)

    def test_invoice_follows_its_archived_request(self):
        from archive import services
        from bookings.models import ServiceRequest
        self.complete()
        ServiceRequest.objects.filter(pk=self.sr.pk).update(status='cancelled')
        services.archive(services.REQUESTS, ServiceRequest.objects.get(pk=self.sr.pk), self.customer)
        self.assertNotIn(self.invoice.number, self.listing())
        self.assertTrue(services.is_archived(services.INVOICES, self.invoice, self.customer))


class RefundClosedOtherPagesTests(InvoiceBase):
    """Own check after the fourth review: receipt note, admin Payment Status label, request cancellation alert."""

    def setUp(self):
        super().setUp()
        self.pay('2000')
        self.refund('2000', complete=True)

    def test_receipt_keeps_its_figures_and_explains(self):
        receipt = self.invoice.receipts.get()
        r = self.client.get(reverse('payments:receipt_detail', args=[receipt.pk]))
        self.assertContains(r, 'MUR 3,000.00')                               # the historical figure stays
        self.assertContains(r, 'A refund was later recorded on this invoice, so nothing more is due.')

    def test_cancelling_the_request_does_not_ask_for_another_refund_decision(self):
        from notifications.models import Notification
        from .cancellation import cancel_unpaid_invoices
        cancelled, kept = cancel_unpaid_invoices(self.sr)
        self.assertEqual(cancelled, [])
        self.assertFalse(Notification.objects.filter(title__startswith='Check the money on cancelled request').exists())
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.ISSUED)               # records kept


class RefundClosedPaymentStatusPageTests(TestCase):
    """The admin Payment Status page and the Request History badge, rendered, for a job invoice partly paid and
    then closed by a refund (fifth review)."""

    def setUp(self):
        from .test_service_quotation import ServiceFlowBase
        ServiceFlowBase.setUp(self)
        self.submit = lambda: ServiceFlowBase.submit(self)
        q = self.submit()
        q.accept(self.customer)
        self.invoice = (Invoice.objects.filter(request=self.req, invoice_type=Invoice.JOB).first()
                        or Invoice.issue_job(self.admin, self.req, date.today() + timedelta(days=5)))
        self.invoice.confirm_payment(self.admin, amount=D('300'), date_received=date.today(), reference='R1',
                                     token=uuid.uuid4())
        self.client.login(username='adm', password='x')
        self.url = reverse('accounts_admin:payment_status', args=[self.req.pk])

    def close(self):
        return self.invoice.record_refund(self.admin, amount=D('300'), kind=Refund.REFUND, reason=Refund.CANCELLED_JOB)

    def test_partly_paid_page_before_the_refund(self):
        page = self.client.get(self.url).content.decode()
        self.assertIn('Awaiting payment', page)
        self.assertIn('Record Payment', page)
        self.assertNotIn('Refund recorded', page)
        r = self.client.get(self.url).context['page']
        self.assertEqual(r['paid'], 'MUR 300.00')                         # the part payment counts as paid
        self.assertEqual(r['left'], f'MUR {self.invoice.total_amount - 300:,.2f}')

    def test_refund_closed_page(self):
        self.close()
        r = self.client.get(self.url)
        page = r.content.decode()
        self.assertNotIn('Awaiting payment', page)
        self.assertNotIn('Record Payment', page)
        self.assertNotIn('Record the payment once the customer pays', page)
        self.assertNotIn('Due ', page)
        self.assertIn('Refund recorded', page)
        self.assertIn('Refund in progress', page)               # the invoice tag: the refund is being processed
        self.assertIn('A refund was recorded on the job invoice, so no more payments are taken.', page)
        self.assertEqual(r.context['page']['left'], 'MUR 0.00')
        self.assertEqual(r.context['page']['paid'], 'MUR 300.00')
        self.assertIn('Refunded or being refunded', page)
        self.assertEqual(r.context['page']['refunded'], 'MUR 300.00')

    def test_a_cancelled_refund_brings_the_payment_back(self):
        Refund.objects.filter(pk=self.close().pk).update(status=Refund.CANCELLED)
        page = self.client.get(self.url).content.decode()
        self.assertIn('Awaiting payment', page)
        self.assertIn('Record Payment', page)
        self.assertNotIn('Refunded or being refunded', page)

    def test_request_history_badge(self):
        from bookings import stages
        self.close()
        stage = stages.stage_of(self.req)
        self.assertEqual((stage.key, stage.label, stage.waiting_on), (stages.AWAITING_PAYMENT, 'Refund recorded', 'Admin'))
        page = self.client.get(reverse('bookings:admin_request_detail', args=[self.req.pk])).content.decode()
        self.assertIn('Refund recorded', page)
