import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import ServiceRequest

from .history import customer_payment_rows
from .models import Invoice, Refund

D = Decimal


class RefundBase(TestCase):
    """Refunds and credits: recorded against the original payment, shown in Payment History."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user('adm', password='x', role='admin')
        cls.customer = User.objects.create_user('cus', password='x', role='customer')
        cls.sr = ServiceRequest.objects.create(customer=cls.customer)

    def setUp(self):
        self.invoice = Invoice.objects.create(
            number='INV-R-1', invoice_type=Invoice.JOB, request=self.sr, total_amount=D('5000'),
            due_date=date.today() + timedelta(days=7), status=Invoice.ISSUED)
        self.payment, _ = self.invoice.confirm_payment(
            self.admin, amount=D('3000'), date_received=date.today(), reference='R1', token=uuid.uuid4())

    def refund(self, amount, kind=Refund.REFUND, payment=None):
        return self.invoice.record_refund(self.admin, amount=D(amount), kind=kind, reason=Refund.CANCELLED_JOB,
                                          payment=payment)


class RefundTests(RefundBase):
    """Recording, limits, completing, Payment History and the admin pages."""

    def test_refund_is_recorded_against_confirmed_money(self):
        refund = self.refund('1000', payment=self.payment)
        self.assertEqual(refund.status, Refund.PENDING)
        self.assertEqual(refund.payment, self.payment)
        self.assertEqual(self.invoice.refunded_total, D('1000'))
        self.assertEqual(self.invoice.refundable, D('2000'))
        self.assertEqual(self.invoice.confirmed_total, D('3000'))      # the balance and receipts do not change
        self.assertEqual(self.invoice.balance, D('2000'))

    def test_cannot_refund_more_than_was_confirmed(self):
        with self.assertRaises(ValidationError):
            self.refund('3000.01')
        self.refund('2000')
        with self.assertRaises(ValidationError):
            self.refund('1000.01')

    def test_cannot_refund_an_invoice_with_no_confirmed_money(self):
        other = Invoice.objects.create(
            number='INV-R-2', invoice_type=Invoice.JOB, request=ServiceRequest.objects.create(customer=self.customer),
            total_amount=D('900'), due_date=date.today() + timedelta(days=7), status=Invoice.ISSUED)
        with self.assertRaises(ValidationError):
            other.record_refund(self.admin, amount=D('100'), kind=Refund.REFUND, reason=Refund.OTHER)

    def test_refunds_of_one_transfer_cannot_exceed_it(self):
        second, _ = self.invoice.confirm_payment(
            self.admin, amount=D('2000'), date_received=date.today(), reference='R2', token=uuid.uuid4())
        self.refund('2500', payment=self.payment)                       # R1 now has 500 left
        with self.assertRaises(ValidationError):
            self.refund('600', payment=self.payment)                    # R1 has only 500 left
        self.refund('2000', payment=second)

    def test_only_an_administrator_can_record_one(self):
        with self.assertRaises(ValidationError):
            self.invoice.record_refund(self.customer, amount=D('100'), kind=Refund.REFUND, reason=Refund.OTHER)

    def test_complete_needs_a_bank_reference_for_a_refund_only(self):
        refund = self.refund('500')
        with self.assertRaises(ValidationError):
            refund.complete(self.admin, '')
        refund.complete(self.admin, 'BK-77')
        self.assertEqual((refund.status, refund.reference, refund.completed_by), (Refund.COMPLETED, 'BK-77', self.admin))
        with self.assertRaises(ValidationError):
            refund.complete(self.admin, 'BK-78')                       # already completed
        credit = self.refund('100', kind=Refund.CREDIT)
        credit.complete(self.admin)                                    # a credit has no bank reference
        self.assertEqual(credit.status, Refund.COMPLETED)

    def test_cancelled_refund_frees_the_amount(self):
        refund = self.refund('3000')
        self.assertEqual(self.invoice.refundable, D('0'))
        refund.cancel(self.admin)
        self.assertEqual(self.invoice.refundable, D('3000'))

    def test_payment_history_shows_refunds_and_credits(self):
        refund = self.refund('1000')
        credit = self.refund('200', kind=Refund.CREDIT)
        rows = {r.code: r for r in customer_payment_rows(self.customer, include_refunds=True)}
        self.assertEqual(rows[f'REF-{refund.pk}'].status_label, 'Refund being processed')
        self.assertEqual(rows[f'REF-{credit.pk}'].status_label, 'Credit being applied')
        refund.complete(self.admin, 'BK-1')
        rows = {r.code: r for r in customer_payment_rows(self.customer, include_refunds=True)}
        self.assertEqual(rows[f'REF-{refund.pk}'].status_label, 'Refunded')
        credit.cancel(self.admin)
        self.assertNotIn(f'REF-{credit.pk}', {r.code for r in customer_payment_rows(self.customer, include_refunds=True)})
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('payments:payment_history')), 'Refunded')

    def test_other_payment_lists_do_not_get_refunds(self):
        self.refund('100')
        self.assertFalse([r for r in customer_payment_rows(self.customer) if r.kind == 'refund'])
        self.assertTrue([r for r in customer_payment_rows(self.customer, include_refunds=True) if r.kind == 'refund'])

    def test_subscription_invoices_cannot_be_refunded(self):
        sub = Invoice.objects.create(
            number='SUB-R-1', invoice_type=Invoice.SUBSCRIPTION, total_amount=D('1500'),
            due_date=date.today() + timedelta(days=7), status=Invoice.ISSUED)
        with self.assertRaises(ValidationError):
            sub.record_refund(self.admin, amount=D('100'), kind=Refund.REFUND, reason=Refund.OTHER)
        self.client.force_login(self.admin)
        url = reverse('payments:refund_create', args=[sub.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.post(url, {'kind': 'refund', 'reason': 'other', 'amount': '100'}).status_code, 302)
        self.assertEqual(Refund.objects.count(), 0)

    def test_record_form_shows_fields_and_errors(self):
        self.client.force_login(self.admin)
        url = reverse('payments:refund_create', args=[self.invoice.pk])
        self.assertContains(self.client.get(url), 'name="amount"')
        page = self.client.post(url, {'kind': 'refund', 'reason': 'other', 'amount': '9999'})
        self.assertContains(page, 'name="amount"')
        self.assertContains(page, 'can still be refunded')

    def test_admin_pages(self):
        self.client.force_login(self.admin)
        url = reverse('payments:refund_create', args=[self.invoice.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        data = {'kind': Refund.REFUND, 'reason': Refund.DISPUTE, 'amount': '400', 'payment': self.payment.pk, 'note': 'x'}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        refund = Refund.objects.get()
        self.assertEqual(refund.amount, D('400'))
        self.assertContains(self.client.get(reverse('payments:refund_list')), 'Being processed')
        self.client.post(reverse('payments:refund_action', args=[refund.pk]), {'action': 'complete', 'reference': 'BK-9'})
        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.COMPLETED)
        # more than the refundable amount is rejected by the form
        page = self.client.post(url, dict(data, amount='9999'))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(Refund.objects.count(), 1)
        self.assertContains(self.client.get(reverse('payments:invoice_list')), reverse('payments:refund_create', args=[self.invoice.pk]))

    def test_customers_cannot_use_the_admin_pages(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse('payments:refund_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('payments:refund_create', args=[self.invoice.pk])).status_code, 403)


class RefundNoticeTests(RefundBase):
    """Customer visibility: bell notifications and the notice page."""

    def test_customer_is_notified_and_can_open_the_notice(self):
        self.client.force_login(self.admin)
        url = reverse('payments:refund_create', args=[self.invoice.pk])
        with patch('payments.views.notify_user') as notify:
            self.client.post(url, {'kind': Refund.REFUND, 'reason': Refund.OTHER, 'amount': '300',
                                   'payment': self.payment.pk})
            refund = Refund.objects.get()
            self.assertEqual(notify.call_args.args[0], self.customer)
            self.assertEqual(notify.call_args.args[2], 'Refund being processed')
            self.client.post(reverse('payments:refund_action', args=[refund.pk]),
                             {'action': 'complete', 'reference': 'BK-5'})
            self.assertEqual(notify.call_args.args[2], 'Refund sent')
            self.assertIn('BK-5', notify.call_args.args[3])
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('payments:refund_detail', args=[refund.pk])), 'BK-5')
        self.assertContains(self.client.get(reverse('payments:payment_history')), 'Refund notice')

    def test_notice_is_private_to_its_customer(self):
        refund = self.refund('100')
        stranger = User.objects.create_user('str', password='x', role='customer')
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(reverse('payments:refund_detail', args=[refund.pk])).status_code, 404)
        refund.cancel(self.admin)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse('payments:refund_detail', args=[refund.pk])).status_code, 404)

    def test_refund_pdf_follows_the_same_access_rules(self):
        refund = self.refund('100')
        url = reverse('payments:refund_pdf', args=[refund.pk])
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(url)['Content-Type'], 'application/pdf')
        stranger = User.objects.create_user('str', password='x', role='customer')
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(url).status_code, 403)
        refund.cancel(self.admin)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 200)
