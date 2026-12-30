"""Hardening of the payment side: reminders skip cancelled requests, confirmed payments notify the customer (and the
handyman once materials can be bought), and one test follows the whole money path from approval to refund."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.urls import reverse

from bookings.models import ServiceRequest, ServiceRequestAssignment
from bookings.services import service_payment_readiness
from notifications.models import Notification

from .material_navigation import material_request_url
from .models import Invoice, MaterialPurchaseRequest, Quotation, Refund, request_payment_state
from .overdue import remind_overdue
from .payment_notices import payment_confirmed
from .quotations import answer_higher_cost, send_higher_cost
from .test_higher_material_cost import NEW_PRICES, HigherCostBase
from .test_overdue_and_reports import OverdueFlowBase


class CancelledRequestTests(OverdueFlowBase):
    def test_no_overdue_reminder_for_a_cancelled_request(self):
        self.make_overdue()
        type(self.req).objects.filter(pk=self.req.pk).update(status='cancelled')
        self.assertEqual(remind_overdue(), [])
        self.assertFalse(Notification.objects.filter(recipient=self.customer, title='Invoice overdue').exists())


class PaymentNoticeTests(OverdueFlowBase):
    def setUp(self):
        super().setUp()
        ServiceRequestAssignment.objects.update_or_create(
            service_request=self.req, handyman=self.handyman, defaults={'status': 'accepted'})
        self.set_materials(ServiceRequest.MATERIALS_HANDYMAN, Decimal('100.00'))

    def set_materials(self, provider, amount):
        """Who provides the materials, and how much of the invoice is materials (the total stays the same)."""
        ServiceRequest.objects.filter(pk=self.req.pk).update(materials_provider=provider)
        Invoice.objects.filter(pk=self.invoice.pk).update(materials_amount=amount)
        self.req.refresh_from_db()
        self.invoice.refresh_from_db()

    def handyman_notes(self):
        return Notification.objects.filter(recipient=self.handyman, title__startswith='Invoice paid')

    def confirm(self, amount, reference):
        payment, _ = self.invoice.confirm_payment(self.admin, amount=amount, date_received=date.today(),
                                                  reference=reference)
        return payment

    def test_a_part_payment_tells_the_customer_the_balance_and_not_the_handyman(self):
        part = (self.invoice.total_amount / 2).quantize(Decimal('0.01'))
        payment = self.confirm(part, 'R1')
        payment_confirmed(payment)
        note = Notification.objects.get(recipient=self.customer, title='Payment confirmed')
        self.assertIn('still to pay', note.message)
        self.assertEqual(note.url, reverse('payments:receipt_detail', args=[payment.receipt.pk]))
        self.assertFalse(Notification.objects.filter(recipient=self.handyman, title__startswith='Invoice paid').exists())

    def test_full_payment_tells_the_customer_and_the_handyman(self):
        payment = self.confirm(self.invoice.total_amount, 'R1')
        payment_confirmed(payment)
        self.assertIn('paid in full', Notification.objects.get(recipient=self.customer, title='Payment confirmed').message)
        note = Notification.objects.get(recipient=self.handyman, title__startswith='Invoice paid')
        self.assertIn(self.invoice.number, note.message)

    def test_the_materials_notice_opens_the_purchase_request(self):
        purchase = MaterialPurchaseRequest.objects.create(
            request=self.req, handyman=self.handyman, items='Tap', estimated_cost=Decimal('100.00'))
        payment_confirmed(self.confirm(self.invoice.total_amount, 'R1'))
        note = self.handyman_notes().get()
        self.assertEqual(note.title, 'Invoice paid: you can buy the materials')
        self.assertEqual(note.url, material_request_url(purchase))

    def test_no_materials_notice_when_the_customer_provides_the_materials(self):
        self.set_materials(ServiceRequest.MATERIALS_CUSTOMER, Decimal('0.00'))
        payment_confirmed(self.confirm(self.invoice.total_amount, 'R1'))
        self.assertFalse(self.handyman_notes().filter(title__contains='buy the materials').exists())
        ready = service_payment_readiness(self.req)['ready']
        self.assertEqual(self.handyman_notes().filter(title__contains='can now be scheduled').exists(), ready)

    def test_no_materials_notice_when_the_invoice_has_no_materials(self):
        self.set_materials(ServiceRequest.MATERIALS_HANDYMAN, Decimal('0.00'))
        payment_confirmed(self.confirm(self.invoice.total_amount, 'R1'))
        self.assertFalse(self.handyman_notes().filter(title__contains='buy the materials').exists())

    def test_no_materials_notice_when_the_final_material_quotation_exists(self):
        service = self.invoice.labour_quotation
        Quotation.objects.create(request=self.req, quotation_type=Quotation.FINAL, work_description='Receipts',
                                 total_amount=Decimal('90.00'), status=Quotation.SENT, based_on=service,
                                 created_by=self.handyman)
        payment_confirmed(self.confirm(self.invoice.total_amount, 'R1'))
        self.assertFalse(self.handyman_notes().filter(title__contains='buy the materials').exists())

    def test_the_admin_confirm_page_sends_the_notice_once(self):
        self.client.login(username='adm', password='x')
        url = reverse('payments:invoice_record_payment', args=[self.invoice.pk])
        post = {'amount': str(self.invoice.total_amount), 'date_received': date.today().isoformat(),
                'reference': 'BANK-1', 'token': str(uuid4()), 'submission': ''}
        self.client.post(url, post)
        self.assertEqual(Notification.objects.filter(recipient=self.customer, title='Payment confirmed').count(), 1)


class WholeMoneyPathTests(HigherCostBase):
    """Approval, invoice, part payment, full payment, higher cost, extra invoice, receipts, final quotation, refund."""

    def pay(self, invoice, amount, reference):
        invoice.confirm_payment(self.admin, amount=amount, date_received=date.today(), reference=reference)
        invoice.refresh_from_db()

    def test_from_approval_to_refund(self):
        job = Invoice.issue_job_if_ready(self.req)                       # spec 3.1: issued when the customer approved
        self.assertEqual((job.status, job.total_amount), (Invoice.ISSUED, self.q.amount_due))
        self.assertEqual(request_payment_state(self.req), 'unpaid')
        self.assertTrue(self.purchase.upload_issue)                        # nothing is bought before payment

        part = (job.total_amount / 2).quantize(Decimal('0.01'))
        self.pay(job, part, 'R1')                                          # spec 3.6: a part payment, the job waits
        self.assertEqual((job.status, job.balance), (Invoice.ISSUED, job.total_amount - part))
        self.assertEqual(request_payment_state(self.req), 'partial')
        self.assertFalse(service_payment_readiness(self.req)['ready'])

        self.pay(job, job.balance, 'R2')                                   # the rest: paid in full
        self.assertEqual((job.status, request_payment_state(self.req)), (Invoice.PAID, 'paid'))
        self.assertTrue(service_payment_readiness(self.req)['ready'])
        self.assertEqual(self.purchase.upload_issue, '')

        extra = send_higher_cost(self.handyman, self.purchase, materials=NEW_PRICES, reason='Price went up')
        answer_higher_cost(self.customer, extra, 'accept')                 # spec 5.5a: its own invoice, paid first
        more = Invoice.objects.get(invoice_type=Invoice.ADDITIONAL)
        self.assertEqual(more.total_amount, Decimal('100.00'))
        self.assertFalse(service_payment_readiness(self.req)['ready'])     # booking waits for the extra invoice
        self.assertTrue(self.purchase.upload_issue)
        self.pay(more, more.total_amount, 'R3')
        self.assertTrue(service_payment_readiness(self.req)['ready'])
        self.assertEqual(self.purchase.upload_issue, '')

        final = self.finish('980')                                         # spec 5.7a: 20 of the 1000 paid is unused
        self.assertEqual(final.total_amount, Decimal('980.00'))
        refund = Refund.objects.get()
        self.assertEqual((refund.amount, refund.reason, refund.status), (Decimal('20.00'), Refund.UNUSED_MATERIALS, Refund.PENDING))
        refund.complete(self.admin, reference='BANK-REFUND-1')
        self.assertEqual(refund.status, Refund.COMPLETED)
        self.assertEqual(job.receipts.count(), 2)                          # one receipt for each confirmed transfer
