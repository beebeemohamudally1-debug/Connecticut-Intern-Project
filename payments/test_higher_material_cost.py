"""Higher material cost: before buying, the handyman sends the new prices when the materials cost more than
the approved quotation. The customer approves, asks for changes or declines (the request is cancelled).
If the handyman buys more without asking, the customer pays only the approved amount."""
import tempfile
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification

from .models import Invoice, MaterialPurchaseRequest, MaterialReceipt, Quotation, Refund, request_payment_state
from .quotations import (answer_higher_cost, approved_materials, higher_cost_issue, receipts_done,
                         send_final_if_ready, send_higher_cost, withdraw_higher_cost)
from .test_final_material_quotation import image
from .test_service_quotation import ServiceFlowBase

# The quotation had 850 + 4 x 12.50 = 900 of materials; the tap now costs 950, so 1000 in total (100 more)
NEW_PRICES = [{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '950'},
              {'description': 'Washer', 'quantity': '4', 'unit_price': '12.50'}]


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class HigherCostBase(ServiceFlowBase):
    def setUp(self):
        super().setUp()
        self.q = self.submit()
        self.q.accept(self.customer)
        self.purchase = MaterialPurchaseRequest.objects.get(request=self.req)

    def send(self, materials=NEW_PRICES, reason='The shop raised the price of the mixer tap', **over):
        return send_higher_cost(self.handyman, self.purchase, materials=materials, reason=reason, **over)

    def upload(self, amount):
        receipt = MaterialReceipt(purchase_request=self.purchase, uploaded_by=self.handyman, image=image(),
                                  amount_spent=Decimal(amount))
        receipt.full_clean()
        receipt.save()
        return receipt

    def pay(self, invoice):
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=date.today(),
                               method='bank_transfer', clear=True)

    def finish(self, *amounts):
        """Upload and approve receipts, then say every receipt is uploaded: returns the final quotation."""
        receipts = [self.upload(a) for a in amounts]
        for r in receipts:
            r.approve(self.admin)
        self.purchase.refresh_from_db()
        return receipts_done(self.handyman, self.purchase)


class SendTests(HigherCostBase):
    def test_sent_to_the_customer_and_uploads_wait(self):
        extra = self.send()
        self.assertEqual((extra.quotation_type, extra.status, extra.extra_for), ('extra', 'sent', self.q))
        self.assertEqual((extra.materials_amount, extra.total_amount), (Decimal('1000.00'), Decimal('100.00')))
        self.assertEqual([l.total for l in extra.lines.all()], [Decimal('950.00'), Decimal('50.00')])
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title__startswith='Higher material cost').exists())
        self.assertIn('not answered', self.purchase.upload_issue)
        with self.assertRaises(ValidationError):
            self.upload('900')
        self.assertEqual(approved_materials(self.q), Decimal('900.00'))   # not approved yet

    def test_rules(self):
        with self.assertRaisesMessage(ValidationError, 'not higher'):
            self.send(materials=[{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '900'}])
        with self.assertRaisesMessage(ValidationError, 'Explain why'):
            self.send(reason=' ')
        with self.assertRaisesMessage(ValidationError, 'Add the materials'):
            self.send(materials=[])
        stranger = type(self.handyman).objects.create_user('h2', password='x', role='handyman')
        self.assertTrue(higher_cost_issue(stranger, self.purchase))
        self.send()
        with self.assertRaisesMessage(ValidationError, 'already waiting'):
            self.send()

    def test_can_be_raised_during_the_job_after_some_receipts(self):
        # Spec 5.5a: items found on site, or prices that changed after the first purchase
        self.upload('300')
        self.assertEqual(higher_cost_issue(self.handyman, self.purchase), '')
        extra = self.send()
        self.assertEqual((extra.status, extra.total_amount), ('sent', Decimal('100.00')))
        self.assertIn('not answered', self.purchase.upload_issue)           # no more buying until the customer answers

    def test_not_after_the_handyman_said_every_receipt_is_uploaded(self):
        self.upload('300')
        self.purchase.receipts_done_at = timezone.now()
        self.purchase.save()
        self.assertIn('every receipt is uploaded', higher_cost_issue(self.handyman, self.purchase))

    def test_only_after_the_customer_approved_the_quotation(self):
        self.q.status = Quotation.SENT
        self.q.save()
        self.assertIn('approved', higher_cost_issue(self.handyman, self.purchase))


class AnswerTests(HigherCostBase):
    def test_approve_bills_the_difference_on_its_own_invoice(self):
        job = Invoice.issue_job_if_ready(self.req)         # issued when the customer approved the quotation
        self.pay(job)
        extra = self.send()
        answer_higher_cost(self.customer, extra, 'accept')
        self.purchase.refresh_from_db()
        self.assertEqual((approved_materials(self.q), self.purchase.estimated_cost), (Decimal('1000.00'),) * 2)
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__startswith='Higher material cost approved').exists())
        self.assertIn('already approved', higher_cost_issue(self.handyman, self.purchase))
        more = Invoice.objects.get(invoice_type=Invoice.ADDITIONAL)         # spec 5.5a, 5.12
        self.assertEqual((more.total_amount, more.material_quotation, more.issued_by, more.status),
                         (Decimal('100.00'), extra, None, Invoice.ISSUED))
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title='Invoice for the extra materials').exists())
        self.assertIn('extra materials', self.purchase.upload_issue)        # nothing is bought before it is paid
        with self.assertRaises(ValidationError):
            self.upload('980')
        self.assertEqual(request_payment_state(self.req), 'partial')
        self.pay(more)
        extra.refresh_from_db()
        self.assertTrue(extra.is_paid)
        self.assertEqual(request_payment_state(self.req), 'paid')
        self.assertEqual(self.purchase.upload_issue, '')
        final = self.finish('980')                          # actual cost, up to the approved 1000
        self.assertEqual((final.total_amount, final.materials_amount), (Decimal('980.00'),) * 2)
        refund = Refund.objects.get()                       # paid 900 + 100 for materials, 980 spent
        self.assertEqual((refund.amount, refund.reason, refund.status), (Decimal('20.00'), Refund.UNUSED_MATERIALS, Refund.PENDING))

    def test_decline_before_payment_cancels_the_unpaid_invoice(self):
        job = Invoice.issue_job_if_ready(self.req)
        answer_higher_cost(self.customer, self.send(), 'decline')
        job.refresh_from_db()
        self.req.refresh_from_db()
        self.assertEqual((job.status, self.req.status), (Invoice.CANCELLED, 'cancelled'))

    def test_decline_after_payment_keeps_the_job_open(self):
        self.pay(Invoice.issue_job_if_ready(self.req))
        answer_higher_cost(self.customer, self.send(), 'decline')
        self.req.refresh_from_db()
        self.q.refresh_from_db()
        self.assertEqual((self.req.status == 'cancelled', self.q.status), (False, 'accepted'))
        self.assertEqual(Invoice.objects.filter(invoice_type=Invoice.ADDITIONAL).count(), 0)
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__startswith='Higher material cost declined').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__startswith='Higher material cost declined').exists())

    def test_ask_for_changes_then_a_new_version(self):
        extra = self.send()
        answer_higher_cost(self.customer, extra, 'revision', 'Use a cheaper tap')
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__startswith='Changes asked').exists())
        new = self.send(materials=[{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '880'},
                                   {'description': 'Washer', 'quantity': '4', 'unit_price': '12.50'}], previous=extra)
        extra.refresh_from_db()
        self.assertEqual((extra.status, new.status, new.revision_number, new.total_amount),
                         ('replaced', 'sent', 2, Decimal('30.00')))
        with self.assertRaises(ValidationError):            # the customer must ask first
            self.send(previous=new)

    def test_withdraw_keeps_the_original_price(self):
        extra = self.send()
        withdraw_higher_cost(self.handyman, extra)
        extra.refresh_from_db()
        self.assertEqual(extra.status, 'cancelled')
        self.assertEqual(self.purchase.upload_issue, '')
        self.assertEqual(approved_materials(self.q), Decimal('900.00'))
        self.assertEqual(higher_cost_issue(self.handyman, self.purchase), '')   # can send again if needed

    def test_decline_cancels_the_request(self):
        extra = self.send()
        answer_higher_cost(self.customer, extra, 'decline')
        self.req.refresh_from_db()
        self.q.refresh_from_db()
        self.assertEqual((self.req.status, self.q.status, extra.status), ('cancelled', 'cancelled', 'declined'))
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__contains='cancelled').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__contains='cancelled').exists())
        with self.assertRaises(ValidationError):
            self.upload('900')

    def test_only_the_customer_answers(self):
        extra = self.send()
        with self.assertRaises(ValidationError):
            answer_higher_cost(self.handyman, extra, 'accept')


class BoughtWithoutAskingTests(HigherCostBase):
    def test_customer_pays_only_the_approved_amount(self):
        final = self.finish('700', '250')                   # 950 spent, 900 approved, nothing asked
        self.assertEqual((final.total_amount, final.materials_amount), (Decimal('900.00'), Decimal('950.00')))
        invoice = Invoice.issue_job(self.admin, self.req, date.today())
        self.assertEqual(invoice.materials_amount, Decimal('900.00'))
        note = Notification.objects.filter(recipient=self.customer, title__startswith='Final material cost').get()
        self.assertIn('you pay only MUR 900.00', note.message)

    def test_handyman_sees_a_warning(self):
        self.upload('950')
        self.client.login(username='han', password='x')
        self.assertContains(self.client.get(reverse('payments:my_materials')), 'over the approved amount')


class PageTests(HigherCostBase):
    def test_higher_cost_pdf_explains_the_new_total_and_extra_amount(self):
        extra = self.send()
        self.client.force_login(self.customer)
        with patch('payments.pdf_views.payment_document_pdf', return_value=HttpResponse(b'%PDF-test')) as render_pdf:
            response = self.client.get(reverse('payments:quotation_pdf', args=[extra.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_pdf.call_args.args[0], 'Higher Material Cost')
        rows = render_pdf.call_args.args[4]
        self.assertIn(('New material total', Decimal('1000.00')), rows)
        self.assertIn(('Amount already quoted (deducted)', Decimal('-900.00')), rows)
        self.assertIn(('Additional amount to pay', Decimal('100.00')), rows)
        self.assertEqual(sum(label == 'Additional amount to pay' for label, _ in rows), 1)

    def test_handyman_sends_it_from_my_materials(self):
        self.client.login(username='han', password='x')
        self.assertContains(self.client.get(reverse('payments:my_materials')), 'Materials cost more')
        url = reverse('payments:higher_cost_send', args=[self.purchase.pk])
        self.assertContains(self.client.get(url), 'Mixer tap')
        post = {'material_description': ['Mixer tap', 'Washer'], 'material_quantity': ['1', '4'],
                'material_unit_price': ['950', '12.50'], 'reason': 'Price went up'}
        expected_url = reverse('payments:my_materials') + f'?material={self.purchase.pk}#material-{self.purchase.pk}'
        self.assertRedirects(self.client.post(url, post), expected_url)
        extra = Quotation.objects.get(quotation_type='extra')
        page = self.client.get(reverse('payments:my_materials'))
        self.assertContains(page, 'Waiting for the customer')
        self.assertNotContains(page, 'Upload receipt')
        self.assertContains(page, reverse('payments:higher_cost_withdraw', args=[extra.pk]))
        pdf = self.client.get(reverse('payments:quotation_pdf', args=[self.q.pk]))   # View / save PDF on My Materials
        self.assertEqual((pdf.status_code, pdf['Content-Type']), (200, 'application/pdf'))

    def test_customer_answers_on_the_quotation_page(self):
        extra = self.send()
        self.client.login(username='cus', password='x')
        self.assertContains(self.client.get(reverse('customer_portal:requests')), 'Review higher cost')
        page = self.client.get(reverse('payments:quotation_detail', args=[extra.pk]))
        self.assertContains(page, 'Approve higher cost')
        self.assertContains(page, 'Decline and cancel request')
        self.assertContains(self.client.get(reverse('payments:quotation_detail', args=[self.q.pk])),
                            'Review the higher material cost')
        self.client.post(reverse('payments:quotation_detail', args=[extra.pk]), {'decline': '1'})
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'cancelled')
        self.assertContains(self.client.get(reverse('payments:quotation_detail', args=[extra.pk])), 'Your request was cancelled')

    def test_admin_materials_compares_receipts_with_the_approved_cost(self):
        # quoted 900 of materials, higher cost 1000 approved, 980 spent: 20 under what was approved
        self.pay(Invoice.issue_job_if_ready(self.req))      # nothing is bought before both invoices are paid
        answer_higher_cost(self.customer, self.send(), 'accept')
        self.pay(Invoice.objects.get(invoice_type=Invoice.ADDITIONAL))
        self.upload('980').approve(self.admin)
        self.client.login(username='adm', password='x')
        page = self.client.get(reverse('payments:admin_materials'))
        p = next(x for x in page.context['purchase_requests'] if x.pk == self.purchase.pk)
        self.assertEqual((p.quoted_materials, p.material_total, p.difference),
                         (Decimal('900.00'), Decimal('1000.00'), Decimal('20.00')))
        self.assertTrue(p.higher_cost_approved)
        self.assertContains(page, 'Higher cost approved')

    def test_admin_materials_without_a_higher_cost(self):
        self.upload('950').approve(self.admin)
        self.client.login(username='adm', password='x')
        page = self.client.get(reverse('payments:admin_materials'))
        p = next(x for x in page.context['purchase_requests'] if x.pk == self.purchase.pk)
        self.assertEqual((p.material_total, p.difference, p.higher_cost_approved), (Decimal('900.00'), Decimal('-50.00'), False))
        self.assertNotContains(page, 'Higher cost approved')

    def test_admin_sees_it(self):
        extra = self.send()
        self.client.login(username='adm', password='x')
        self.assertRedirects(self.client.get(reverse('payments:quotation_detail_admin', args=[extra.pk])),
                             reverse('payments:quotation_detail_admin', args=[self.q.pk]) + '#higher-cost')
        page = self.client.get(reverse('payments:quotation_detail_admin', args=[self.q.pk]))
        self.assertContains(page, 'Higher Material Cost')
        self.assertContains(page, 'The shop raised the price')
        self.assertContains(page, reverse('payments:quotation_pdf', args=[self.q.pk]))
        status = self.client.get(reverse('accounts_admin:payment_status', args=[self.req.pk]))
        self.assertContains(status, 'Waiting for the customer to answer the higher material cost')
