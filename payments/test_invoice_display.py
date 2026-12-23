"""The customer's invoice list and job invoice page once an invoice is paid or refunded."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from bookings.models import ServiceRequest

from .invoice_display import customer_badge, customer_money
from .models import Invoice, Refund

D = Decimal


class InvoiceDisplayTests(TestCase):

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
