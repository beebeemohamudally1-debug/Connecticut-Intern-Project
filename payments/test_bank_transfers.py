import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import ServiceRequest

from .models import BANK_TRANSFER, Invoice, InvoicePayment, Receipt

D = Decimal


class BankTransferTests(TestCase):
    """The assignment's demo: a Rs 5,000 invoice paid in two bank transfers."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user('adm', password='x', role='admin')
        cls.customer = User.objects.create_user('cus', password='x', role='customer')
        cls.other = User.objects.create_user('oth', password='x', role='customer')
        cls.sr = ServiceRequest.objects.create(customer=cls.customer)

    def setUp(self):
        self.invoice = Invoice.objects.create(
            number='INV-T-1', invoice_type=Invoice.JOB, request=self.sr, total_amount=D('5000'),
            due_date=date.today() + timedelta(days=7), status=Invoice.ISSUED)

    def confirm(self, amount, ref, token=None):
        return self.invoice.confirm_payment(self.admin, amount=D(amount), date_received=date.today(),
                                            reference=ref, token=token or uuid.uuid4())

    def test_two_instalments_two_receipts(self):
        p1, _ = self.confirm('3000', 'R1')
        self.assertEqual(p1.receipt.balance_after, D('2000'))
        self.assertEqual(self.invoice.payment_state, 'partial')
        self.assertEqual(self.invoice.status, Invoice.ISSUED)          # still awaiting payment
        p2, _ = self.confirm('2000', 'R2')
        self.invoice.refresh_from_db()
        self.assertEqual(p2.receipt.balance_after, D('0'))
        self.assertEqual(self.invoice.status, Invoice.PAID)
        self.assertEqual(self.invoice.receipts.count(), 2)

    def test_repeat_does_not_duplicate(self):
        self.confirm('3000', 'R1')
        token = uuid.uuid4()
        self.confirm('2000', 'R2', token)
        _, created = self.confirm('2000', 'R2', token)
        self.assertFalse(created)
        self.assertEqual(self.invoice.payments.count(), 2)
        self.assertEqual(Receipt.objects.filter(invoice=self.invoice).count(), 2)

    def test_same_reference_rejected_but_equal_instalments_allowed(self):
        self.confirm('1000', 'R1')
        with self.assertRaises(ValidationError):
            self.confirm('1000', 'r1')
        self.confirm('1000', 'R2')
        self.assertEqual(self.invoice.confirmed_total, D('2000'))

    def test_cannot_overpay(self):
        with self.assertRaises(ValidationError):
            self.confirm('5001', 'R1')

    def test_views(self):
        self.client.force_login(self.admin)
        url = reverse('payments:invoice_record_payment', args=[self.invoice.pk])
        token = str(uuid.uuid4())
        data = {'amount': '3000', 'date_received': date.today().isoformat(), 'reference': 'R1', 'token': token}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.client.post(url, data)                                    # refresh / double click
        self.assertEqual(self.invoice.payments.count(), 1)
        receipt = self.invoice.receipts.get()
        self.assertEqual(self.client.get(reverse('payments:receipt_detail', args=[receipt.pk])).status_code, 200)
        self.client.force_login(self.customer)
        page = self.client.get(reverse('payments:invoice_detail', args=[self.invoice.pk]))
        self.assertContains(page, 'Partly paid')
        history = self.client.get(reverse('payments:payment_history'))
        self.assertContains(history, 'R1')
        self.client.force_login(self.other)                            # someone else's receipt
        self.assertEqual(self.client.get(reverse('payments:receipt_detail', args=[receipt.pk])).status_code, 404)

    def test_customer_report_waits_for_admin(self):
        self.client.force_login(self.customer)
        url = reverse('payments:invoice_detail', args=[self.invoice.pk])
        self.client.post(url, {'amount': '1000', 'date_sent': date.today().isoformat(), 'reference': 'C1'})
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.confirmed_total, D('0'))
        self.assertEqual(self.invoice.pending_payments.count(), 1)
        self.assertContains(self.client.get(url), 'Awaiting verification')