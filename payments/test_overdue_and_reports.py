"""Spec 3.4 (admin told when the customer reports a transfer) and 3.8 (overdue invoices are reminded once)."""
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification

from .models import Invoice, InvoicePayment
from .overdue import CUSTOMER_TITLE, remind_overdue
from .test_service_quotation import ServiceFlowBase


class OverdueFlowBase(ServiceFlowBase):
    def setUp(self):
        super().setUp()
        self.q = self.submit()
        self.q.accept(self.customer)
        self.invoice = Invoice.issue_job_if_ready(self.req)

    def make_overdue(self, days=2):
        Invoice.objects.filter(pk=self.invoice.pk).update(due_date=timezone.localdate() - timedelta(days=days))
        self.invoice.refresh_from_db()


class TransferReportTests(OverdueFlowBase):
    def test_admin_is_told_when_the_customer_reports_a_transfer(self):
        self.client.login(username='cus', password='x')
        response = self.client.post(reverse('payments:invoice_detail', args=[self.invoice.pk]), {
            'amount': str(self.invoice.total_amount), 'date_sent': timezone.localdate().isoformat(),
            'reference': 'BANK-REF-1'})
        self.assertEqual(response.status_code, 302)
        report = InvoicePayment.objects.get(invoice=self.invoice)
        note = Notification.objects.get(recipient=self.admin, title='Transfer reported')
        self.assertIn('BANK-REF-1', note.message)
        self.assertIn(f'?submission={report.pk}', note.url)


class OverdueTests(OverdueFlowBase):
    def test_not_overdue_yet_sends_nothing(self):
        self.assertEqual(remind_overdue(), [])
        self.assertFalse(Notification.objects.filter(title=CUSTOMER_TITLE).exists())

    def test_overdue_invoice_reminds_the_customer_once_and_tells_the_admin(self):
        self.make_overdue()
        self.assertTrue(self.invoice.is_overdue)
        self.assertEqual(remind_overdue(), [self.invoice])
        note = Notification.objects.get(recipient=self.customer, title=CUSTOMER_TITLE)
        self.assertIn(self.invoice.number, note.message)
        self.assertIn(f'{self.invoice.total_amount:,.2f}', note.message)
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__startswith='Invoice overdue').exists())
        self.assertEqual(remind_overdue(), [])              # the same invoice is never reminded twice
        self.assertEqual(Notification.objects.filter(recipient=self.customer, title=CUSTOMER_TITLE).count(), 1)

    def test_paid_or_cancelled_invoices_are_not_reminded(self):
        self.make_overdue()
        Invoice.objects.filter(pk=self.invoice.pk).update(status=Invoice.PAID)
        self.assertEqual(remind_overdue(), [])
        Invoice.objects.filter(pk=self.invoice.pk).update(status=Invoice.CANCELLED)
        self.assertEqual(remind_overdue(), [])

    def test_a_cancelled_overdue_invoice_can_be_replaced_and_is_reminded_on_its_own(self):
        self.make_overdue()
        remind_overdue()
        self.invoice.cancel(self.admin)
        new = Invoice.issue_job(self.admin, self.req, timezone.localdate() + timedelta(days=5))
        self.assertNotEqual(new.pk, self.invoice.pk)
        self.assertEqual(remind_overdue(), [])              # the new one is not due yet
        Invoice.objects.filter(pk=new.pk).update(due_date=timezone.localdate() - timedelta(days=1))
        self.assertEqual([i.pk for i in remind_overdue()], [new.pk])
