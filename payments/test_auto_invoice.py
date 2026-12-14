from decimal import Decimal
from unittest.mock import PropertyMock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequest

from . import auto_invoice
from .models import Invoice, Quotation, Refund, default_due_date

User = get_user_model()
D = Decimal


class AutoInvoiceTests(TestCase):
    """Spec 3.1: the job invoice is issued by itself once the customer has agreed to everything billed."""

    def setUp(self):
        self.admin = User.objects.create_user('adm', password='x', role='admin')
        self.customer = User.objects.create_user('cus', password='x', role='customer')
        self.req = ServiceRequest.objects.create(customer=self.customer)

    def service_quotation(self, materials='0', status=Quotation.SENT):
        materials = D(materials)
        return Quotation.objects.create(
            request=self.req, quotation_type=Quotation.SERVICE, work_description='Fix leak',
            labour_amount=D('1000'), fee_amount=D('150'), materials_amount=materials,
            total_amount=D('1150') + materials, status=status, created_by=self.admin,
            sent_at=timezone.now())

    def accept_through_the_page(self, quotation):
        self.client.force_login(self.customer)
        with patch('payments.views.service_quotes.notify_handyman_answer'), \
                patch('payments.auto_invoice.notify_user') as to_customer, \
                patch('payments.auto_invoice.notify_admins') as to_admins:
            self.client.post(reverse('payments:quotation_detail', args=[quotation.pk]), {'accept': '1'})
        return to_customer, to_admins

    def test_accepting_a_service_quotation_issues_the_invoice(self):
        quotation = self.service_quotation()
        to_customer, to_admins = self.accept_through_the_page(quotation)
        invoice = Invoice.objects.get()
        self.assertEqual((invoice.invoice_type, invoice.total_amount), (Invoice.JOB, D('1150')))
        self.assertIsNone(invoice.issued_by)                       # issued by the system
        self.assertEqual(invoice.due_date, default_due_date())
        self.assertEqual(invoice.status, Invoice.ISSUED)
        self.assertEqual(to_customer.call_args.args[0], self.customer)
        self.assertEqual(to_customer.call_args.args[2], 'Invoice ready to pay')
        self.assertEqual(to_customer.call_args.kwargs['url'], reverse('payments:invoice_detail', args=[invoice.pk]))
        self.assertTrue(to_admins.called)

    def test_it_is_issued_only_once(self):
        quotation = self.service_quotation()
        self.accept_through_the_page(quotation)
        with patch('payments.auto_invoice.notify_user') as again, patch('payments.auto_invoice.notify_admins'):
            self.assertIsNone(auto_invoice.issue_if_ready(self.req))
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertFalse(again.called)                              # nobody is told twice

    def final_quotation(self, quotation, total):
        return Quotation.objects.create(
            request=self.req, quotation_type=Quotation.FINAL, based_on=quotation, work_description='Final',
            materials_amount=D(total), total_amount=D(total), status=Quotation.SENT, created_by=self.admin)

    def test_materials_are_billed_on_approval_at_the_quoted_amount(self):
        quotation = self.service_quotation(materials='400')
        self.accept_through_the_page(quotation)
        invoice = Invoice.objects.get()                             # no waiting for the receipts (spec 3.1)
        self.assertEqual((invoice.labour_amount, invoice.materials_amount), (D('1150'), D('400')))
        self.assertEqual(invoice.total_amount, D('1550'))

    def test_unused_material_money_becomes_a_pending_refund(self):
        quotation = self.service_quotation(materials='400', status=Quotation.ACCEPTED)
        invoice = Invoice.issue_job(None, self.req, default_due_date())
        invoice.status = Invoice.PAID
        invoice.save(update_fields=['status'])
        final = self.final_quotation(quotation, '380')
        with patch.object(Invoice, 'refundable', new_callable=PropertyMock, return_value=D('1550')), \
                patch('payments.auto_invoice.notify_user'), patch('payments.auto_invoice.notify_admins'):
            refund = auto_invoice.record_unused_materials(final)
            self.assertEqual((refund.amount, refund.reason, refund.status, refund.kind),
                             (D('20'), Refund.UNUSED_MATERIALS, Refund.PENDING, Refund.REFUND))
            self.assertIsNone(refund.created_by)                    # recorded by the system
            self.assertIsNone(auto_invoice.record_unused_materials(final))     # never recorded twice

    def test_nothing_to_refund_when_all_the_materials_were_used(self):
        quotation = self.service_quotation(materials='400', status=Quotation.ACCEPTED)
        invoice = Invoice.issue_job(None, self.req, default_due_date())
        invoice.status = Invoice.PAID
        invoice.save(update_fields=['status'])
        with patch.object(Invoice, 'refundable', new_callable=PropertyMock, return_value=D('1550')):
            self.assertIsNone(auto_invoice.record_unused_materials(self.final_quotation(quotation, '400')))
        self.assertEqual(Refund.objects.count(), 0)

    def test_no_refund_while_the_invoice_is_unpaid(self):
        quotation = self.service_quotation(materials='400', status=Quotation.ACCEPTED)
        Invoice.issue_job(None, self.req, default_due_date())
        self.assertIsNone(auto_invoice.record_unused_materials(self.final_quotation(quotation, '380')))

    def test_declining_or_asking_for_changes_issues_nothing(self):
        quotation = self.service_quotation()
        self.client.force_login(self.customer)
        with patch('payments.views.service_quotes.notify_handyman_answer'):
            self.client.post(reverse('payments:quotation_detail', args=[quotation.pk]), {'decline': '1'})
        self.assertEqual(Invoice.objects.count(), 0)

    def test_older_labour_quotations_stay_manual(self):
        Quotation.objects.create(
            request=self.req, quotation_type=Quotation.LABOUR, work_description='Old', total_amount=D('900'),
            status=Quotation.ACCEPTED, created_by=self.admin)
        self.assertIsNone(Invoice.issue_job_if_ready(self.req))
        self.assertEqual(Invoice.objects.count(), 0)

    def test_a_cancelled_request_gets_no_invoice(self):
        self.service_quotation(status=Quotation.ACCEPTED)
        self.req.status = 'cancelled'
        self.req.save()
        self.assertIsNone(Invoice.issue_job_if_ready(self.req))

    def test_the_administrator_can_still_issue_by_hand_and_customers_still_cannot(self):
        self.service_quotation(status=Quotation.ACCEPTED)
        with self.assertRaises(ValidationError):
            Invoice.issue_job(self.customer, self.req, default_due_date())
        invoice = Invoice.issue_job(self.admin, self.req, default_due_date())
        self.assertEqual(invoice.issued_by, self.admin)
        self.assertIsNone(Invoice.issue_job_if_ready(self.req))     # already invoiced: nothing more is issued

    def test_the_ready_to_invoice_box_no_longer_lists_an_invoiced_request(self):
        from .views import _ready_to_invoice
        quotation = self.service_quotation()
        self.accept_through_the_page(quotation)
        self.assertNotIn(self.req, _ready_to_invoice())

    def test_the_amount_due_stays_the_invoiced_amount_when_the_materials_cost_less(self):
        quotation = self.service_quotation(materials='400', status=Quotation.ACCEPTED)
        invoice = Invoice.issue_job(None, self.req, default_due_date())
        self.final_quotation(quotation, '380')
        self.assertEqual(quotation.amount_due, invoice.total_amount)       # locked: 1,550, not 1,530

    def test_additional_invoice_only_for_an_approved_higher_cost(self):
        quotation = self.service_quotation(materials='400', status=Quotation.ACCEPTED)
        extra = Quotation.objects.create(
            request=self.req, quotation_type=Quotation.EXTRA, extra_for=quotation, work_description='Price up',
            handyman_note='Price up', materials_amount=D('450'), total_amount=D('50'), status=Quotation.SENT,
            created_by=self.admin)
        self.assertIsNone(Invoice.issue_additional_if_ready(extra))       # not approved yet
        extra.status = Quotation.ACCEPTED
        extra.save()
        invoice = Invoice.issue_additional_if_ready(extra)
        self.assertEqual((invoice.invoice_type, invoice.total_amount, invoice.number[:3]), (Invoice.ADDITIONAL, D('50'), 'ADD'))
        self.assertIsNone(Invoice.issue_additional_if_ready(extra))       # only once
