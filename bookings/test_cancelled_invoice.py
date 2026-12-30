"""The invoice of a cancelled job says the same everywhere (customer pages, administrator pages, PDF), and only the
transfer the customer reported can still be confirmed on it (review of 29 Dec 2026)."""
import uuid
from decimal import Decimal as D
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone

from payments.models import Invoice, InvoicePayment, Receipt, Refund

from .test_cancellation import Base
from .test_new_price import NewPriceBase


class CancelledBase(Base):
    """The customer paid 400 of 1,650, then cancelled: a refund of 400 is recorded."""

    def cancelled(self, report=None, refund=True):
        _, self.invoice = self.accept_quote()
        self.pay(self.invoice, D('400'))
        self.reported = self.report(self.invoice, report) if report else None
        self.cancel()
        if not refund:                                   # the administrator cancelled the refund
            Refund.objects.update(status=Refund.CANCELLED)
        self.invoice = Invoice.objects.get(pk=self.invoice.pk)
        self.pay_url = reverse('payments:invoice_record_payment', args=[self.invoice.pk])
        return self.invoice

    def confirm(self, amount, reference, submission=None):
        return self.invoice.confirm_payment(self.admin, amount=D(amount), date_received=timezone.localdate(),
                                            reference=reference, token=uuid.uuid4(), submission=submission)

    def post(self, amount, reference, submission=''):
        return self.page(self.admin, 'payments:invoice_record_payment', self.invoice.pk, follow=True, post={
            'amount': amount, 'date_received': timezone.localdate(), 'reference': reference,
            'token': str(uuid.uuid4()), 'submission': submission})

    def nothing_changed(self):
        self.invoice.refresh_from_db()
        self.reported.refresh_from_db()
        self.assertEqual((self.invoice.status, self.invoice.confirmed_total), (Invoice.ISSUED, D('400')))
        self.assertEqual(self.reported.status, InvoicePayment.PENDING)
        self.assertEqual((self.invoice.payments.count(), Receipt.objects.count()), (2, 1))

    def pdf(self, invoice=None, name='invoice_pdf', pk=None):
        """(rows, details, status) given to the PDF."""
        with patch('payments.pdf_views.payment_document_pdf', return_value=HttpResponse(b'%PDF')) as made:
            self.page(self.customer, f'payments:{name}', pk or (invoice or self.invoice).pk)
        args = made.call_args[0]
        return dict(args[4]), args[5], args[6]

    def admin_row(self):
        page = self.page(self.admin, 'payments:invoice_list').content.decode()
        return page.split(self.invoice.number)[1].split('PDF</a>')[0]


class OnlyTheReportedTransfer(CancelledBase):
    def test_another_payment_is_refused_while_the_transfer_waits(self):
        """It would mark the invoice as paid and close the reported transfer."""
        self.cancelled(report='1250')
        with self.assertRaisesMessage(ValidationError, 'Only a transfer the customer reported'):
            self.confirm('1250', 'UNRELATED')
        self.nothing_changed()

    def test_the_page_refuses_it_too(self):
        self.cancelled(report='1250')
        self.assertContains(self.post('1250', 'UNRELATED'), 'Only a transfer the customer reported')
        self.nothing_changed()

    def test_the_same_without_a_recorded_refund(self):
        self.cancelled(report='1250', refund=False)
        with self.assertRaises(ValidationError):
            self.confirm('1250', 'UNRELATED')
        self.nothing_changed()

    def test_a_transfer_of_another_invoice_or_already_closed_is_refused(self):
        self.cancelled(report='1250')
        other = Invoice.objects.create(number='INV-OTHER', request=self.sr, invoice_type=Invoice.ADDITIONAL,
                                       total_amount=D('90'), due_date=timezone.localdate())
        with self.assertRaises(ValidationError):
            self.confirm('1250', 'X', submission=self.report(other, '90'))
        closed = self.report(self.invoice, '50')
        InvoicePayment.objects.filter(pk=closed.pk).update(status=InvoicePayment.CLOSED)
        closed.refresh_from_db()
        with self.assertRaises(ValidationError):
            self.confirm('1250', 'X', submission=closed)
        closed.delete()
        self.nothing_changed()

    def test_no_new_transfer_can_be_added(self):
        self.cancelled(report='1250', refund=False)
        with self.assertRaises(ValidationError):
            self.invoice.record_payment(self.admin, amount=D('50'), date_received=timezone.localdate())
        self.nothing_changed()

    def test_the_reported_transfer_is_confirmed_and_refunded(self):
        self.cancelled(report='1200')
        page = self.page(self.admin, 'payments:invoice_record_payment', self.invoice.pk)     # opened without ?submission=
        self.assertEqual(page.context['form'].initial['submission'], self.reported.pk)
        self.assertNotContains(page, 'Remaining balance')
        self.assertNotContains(page, 'Deadline')
        done = self.post('1200', 'REP', self.reported.pk)
        self.assertRedirects(done, reverse('payments:refund_create', args=[self.invoice.pk]))
        self.assertNotContains(done, 'Still to pay')
        self.reported.refresh_from_db()
        self.assertEqual((self.reported.status, self.invoice.refundable), (InvoicePayment.CLEARED, D('1200')))
        self.invoice.record_refund(self.admin, amount=D('1200'), kind=Refund.REFUND, reason=Refund.CANCELLED_JOB)
        self.assertEqual(self.invoice.refundable, 0)
        self.assertContains(self.post('50', 'LATE'), 'Only a transfer the customer reported')     # nothing left to check

    def test_a_transfer_that_never_arrived_is_closed(self):
        self.cancelled(report='1250')
        done = self.page(self.admin, 'payments:reported_transfer_close', self.reported.pk, post={}, follow=True)
        self.assertRedirects(done, reverse('payments:invoice_list'))
        self.assertContains(done, 'The reported transfer was closed')
        self.assertNotContains(done, 'nothing is owed')
        self.assertNotIn(self.pay_url, self.admin_row())


class ThePdf(CancelledBase):
    def nothing_to_pay(self, rows, details):
        self.assertEqual(rows['Balance due'], 0)
        self.assertIn('Nothing to pay', details)
        self.assertNotIn('Payment due by', details)
        self.assertNotIn('Payment instructions', details)

    def test_like_the_customer_page(self):
        self.cancelled(refund=False)
        rows, details, status = self.pdf()
        self.assertEqual(status, 'Job cancelled')
        self.nothing_to_pay(rows, details)
        page = self.page(self.customer, 'payments:invoice_detail', self.invoice.pk)
        self.assertContains(page, 'Job cancelled')
        self.assertContains(page, 'Nothing to pay')
        self.assertNotContains(page, 'Still to pay')
        self.assertNotContains(page, 'left after this payment')

    def test_with_the_refund(self):
        self.cancelled()
        rows, details, status = self.pdf()
        self.assertEqual((status, rows['Refunded or being refunded']), ('Refund in progress', D('400')))
        self.assertIn('this job was cancelled', details)
        self.nothing_to_pay(rows, details)

    def test_with_a_transfer_to_check(self):
        self.cancelled(report='1250', refund=False)
        rows, details, status = self.pdf()
        self.assertEqual(status, 'Job cancelled')
        self.nothing_to_pay(rows, details)

    def test_the_receipt_keeps_its_figures_and_explains(self):
        self.cancelled(refund=False)
        receipt = self.invoice.receipts.get()
        rows, details, _ = self.pdf(name='receipt_pdf', pk=receipt.pk)
        self.assertEqual(rows['Balance remaining after this payment'], D('1250'))
        self.assertIn('this job was cancelled', details)
        self.assertContains(self.page(self.customer, 'payments:receipt_detail', receipt.pk), 'The job was later cancelled')

    def test_a_live_invoice_still_asks_for_the_money(self):
        _, self.invoice = self.accept_quote()
        self.pay(self.invoice, D('400'))
        rows, details, status = self.pdf()
        self.assertEqual((status, rows['Balance due']), ('Partly paid', D('1250')))
        self.assertIn('Payment due by', details)
        self.assertIn('Payment instructions', details)


class TheAdministrator(CancelledBase):
    def payment_status(self):
        return self.page(self.admin, 'accounts_admin:payment_status', self.sr.pk)

    def test_invoice_list_without_a_transfer(self):
        self.cancelled(refund=False)
        row = self.admin_row()
        self.assertIn('Job cancelled', row)
        for gone in ('due ', ' left', 'Confirm payment', self.pay_url):
            self.assertNotIn(gone, row)
        self.assertIn(reverse('payments:refund_create', args=[self.invoice.pk]), row)        # still to be refunded

    def test_invoice_list_with_a_transfer_to_check(self):
        self.cancelled(report='1250', refund=False)
        row = self.admin_row()
        self.assertIn(self.pay_url, row)
        for gone in ('due ', ' left'):
            self.assertNotIn(gone, row)

    def test_invoice_list_with_a_refund(self):
        self.cancelled()
        row = self.admin_row()
        self.assertIn('Refund in progress', row)
        self.assertIn('Job cancelled', row)
        self.assertNotIn(self.pay_url, row)

    def test_a_live_invoice_keeps_everything(self):
        _, self.invoice = self.accept_quote()
        self.pay(self.invoice, D('400'))
        row = self.admin_row()
        for shown in ('due ', 'MUR 1,250.00 left', 'Confirm payment'):
            self.assertIn(shown, row)

    def test_payment_status_page(self):
        self.cancelled(refund=False)
        page = self.payment_status()
        self.assertContains(page, 'Job cancelled')
        self.assertEqual(page.context['page']['left'], 'MUR 0.00')
        for gone in ('Record Payment', 'Awaiting payment', 'Refunded or being refunded'):
            self.assertNotContains(page, gone)

    def test_payment_status_page_with_a_transfer_to_check(self):
        self.cancelled(report='1250')
        page = self.payment_status()
        self.assertContains(page, 'Check the transfer the customer reported')
        self.assertContains(page, self.pay_url)

    def test_the_url_itself_is_refused(self):
        self.cancelled(refund=False)
        page = self.page(self.admin, 'payments:invoice_record_payment', self.invoice.pk, follow=True)
        self.assertRedirects(page, reverse('payments:invoice_list'))
        self.assertContains(page, 'This job was cancelled')


class InspectionFee(CancelledBase):
    def test_a_reported_fee_can_be_checked_but_is_not_due(self):
        from accounts.admin_appointments import _inspection_fee
        self.inspection(2, status='pending')
        self.invoice = Invoice.issue_inspection(None, self.sr, timezone.localdate(), 'To see the leak', fee=D('250'))
        self.assertIn('due', _inspection_fee(self.sr, '')['row']['value'])
        self.report(self.invoice, '250')
        self.cancel()
        fee = _inspection_fee(self.sr, '')
        self.assertNotIn('due', fee['row']['value'])
        self.assertTrue(fee['pay_url'])
        rows, details, _ = self.pdf(Invoice.objects.get(pk=self.invoice.pk))
        self.assertEqual(rows['Balance due'], 0)
        self.assertNotIn('Payment due by', details)


class AnotherHandyman(NewPriceBase, CancelledBase):
    """The same places while the job waits for a new price, and once the invoice is replaced."""

    def test_waiting_for_the_new_price(self):
        _, self.invoice = self.accept_quote()
        self.pay(self.invoice, D('400'))
        self.reassign(reason='no_show')
        rows, details, status = self.pdf()
        self.assertEqual((status, rows['Balance due']), ('Waiting for the new price', 0))
        self.assertNotIn('Payment due by', details)
        self.assertNotIn(' left', self.admin_row())
        self.assertNotIn('due ', self.admin_row())

    def test_replaced(self):
        _, self.old = self.accept_quote()
        self.pay(self.old, D('400'))
        self.next(self.bruno, reason='unavailable')
        new, _ = self.approve(self.price())
        rows, details, status = self.pdf(self.old)
        self.assertEqual((status, rows['Balance due']), (f'Replaced by {new.number}', 0))
        self.assertNotIn('Payment due by', details)
        self.assertEqual(self.pdf(new)[0]['Balance due'], D('1250'))
