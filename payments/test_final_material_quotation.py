"""Final Material Quotation: sent by the system once the handyman has uploaded every receipt and the
administrator has reviewed them all. The customer only reads it; the invoice bills the actual cost."""
import tempfile
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from PIL import Image

from notifications.models import Notification

from .models import Invoice, MaterialPurchaseRequest, MaterialReceipt, Payment
from .quotations import receipts_done, send_final_if_ready
from .test_service_quotation import ServiceFlowBase
from bookings.models import ServiceRequest
from jobs.models import Job
from django.utils import timezone

def image():
    buffer = BytesIO()
    Image.new('RGB', (4, 4), 'white').save(buffer, 'PNG')
    return SimpleUploadedFile('receipt.png', buffer.getvalue(), content_type='image/png')


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class FinalMaterialQuotationTests(ServiceFlowBase):
    """Materials on the quotation: 850 + 4 x 12.50 = 900. Labour 1000 + fee 150."""

    def setUp(self):
        super().setUp()
        self.q = self.submit()
        self.q.accept(self.customer)
        self.purchase = MaterialPurchaseRequest.objects.get(request=self.req)

    def complete_work(self):
        Job.objects.create(service_request=self.req, customer=self.customer, handyman=self.handyman,
                           service_name='Repair tap', description='Repair tap', address='Test address',
                           status=Job.COMPLETED, completed_at=timezone.now())

    def upload(self, amount):
        receipt = MaterialReceipt(purchase_request=self.purchase, uploaded_by=self.handyman, image=image(),
                                  amount_spent=Decimal(amount))
        receipt.full_clean()
        receipt.save()
        return receipt

    def review(self, receipt, approve=True):
        """Like the Approve / Reject buttons: review, then let the system check for the final quotation."""
        receipt.approve(self.admin) if approve else receipt.reject(self.admin, 'Wrong amount')
        self.purchase.refresh_from_db()
        return send_final_if_ready(self.purchase)

    def test_sent_after_all_uploaded_and_every_receipt_approved(self):
        self.complete_work()
        first, second = self.upload('600'), self.upload('250')
        self.assertIsNone(self.review(first))                 # one still waiting
        self.assertIsNone(self.review(second))                # every receipt approved, but not said "all uploaded"
        final = receipts_done(self.handyman, self.purchase)   # now it goes
        self.assertEqual((final.status, final.total_amount, final.based_on), ('sent', Decimal('850.00'), self.q))
        self.assertEqual([line.total for line in final.lines.all()], [Decimal('600.00'), Decimal('250.00')])
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title__startswith='Final material cost').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__startswith='Final material').exists())

    def test_sent_by_the_last_approval_and_even_when_the_cost_is_the_same(self):
        self.complete_work()
        receipt = self.upload('900')
        receipts_done(self.handyman, self.purchase)
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__startswith='Receipts ready').exists())
        final = self.review(receipt)
        self.assertEqual(final.total_amount, self.q.materials_amount)
        self.assertIsNone(send_final_if_ready(self.purchase))  # only once

    def test_a_rejected_receipt_waits_for_its_replacement(self):
        self.complete_work()
        good, bad = self.upload('600'), self.upload('400')
        receipts_done(self.handyman, self.purchase)
        self.review(good)
        self.assertIsNone(self.review(bad, approve=False))     # waits for the replacement
        self.assertEqual(self.purchase.upload_issue, '')
        replacement = self.upload('250')
        self.assertTrue(self.purchase.upload_issue)            # only one replacement
        with self.assertRaises(ValidationError):
            self.upload('10')
        self.assertEqual(self.review(replacement).total_amount, Decimal('850.00'))

    def test_customer_only_reads_it(self):
        self.complete_work()
        receipt = self.upload('900')
        receipts_done(self.handyman, self.purchase)
        final = self.review(receipt)
        with self.assertRaises(ValidationError):
            final.accept(self.customer)
        self.client.login(username='cus', password='x')
        page = self.client.get(reverse('payments:quotation_detail', args=[final.pk]))
        self.assertContains(page, 'The actual cost of your materials')
        self.assertNotContains(page, 'Accept quotation')
        self.client.post(reverse('payments:quotation_detail', args=[final.pk]), {'accept': '1'})
        final.refresh_from_db()
        self.assertEqual(final.status, 'sent')

    def test_legacy_manual_invoice_bills_the_actual_cost(self):
        self.complete_work()
        receipt = self.upload('820')
        receipts_done(self.handyman, self.purchase)
        final = self.review(receipt)
        invoice = Invoice.issue_job(self.admin, self.req, date.today())
        self.assertEqual((invoice.labour_amount, invoice.materials_amount, invoice.total_amount),
                         (Decimal('1150.00'), Decimal('820.00'), Decimal('1970.00')))
        self.assertEqual(invoice.material_quotation, final)
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=date.today(),
                               method='bank_transfer', clear=True)
        self.assertEqual(Payment.objects.get().amount, Decimal('1970.00'))
        final.refresh_from_db()
        self.assertTrue(final.is_paid and self.q.is_paid)
        self.assertTrue(self.purchase.upload_issue)            # no more receipts once paid

    def test_handyman_button_and_admin_page(self):
        self.complete_work()
        receipt = self.upload('900')
        self.client.login(username='han', password='x')
        self.assertContains(self.client.get(reverse('payments:my_materials')), 'All receipts uploaded')
        self.client.post(reverse('payments:receipts_done', args=[self.purchase.pk]))
        self.purchase.refresh_from_db()
        self.assertIsNotNone(self.purchase.receipts_done_at)
        self.client.login(username='adm', password='x')
        status_url = reverse('accounts_admin:payment_status', args=[self.req.pk])
        self.assertNotContains(self.client.get(status_url), 'Send Final Material Quotation')
        self.client.post(reverse('payments:receipt_action', args=[receipt.pk]), {'action': 'approve'})
        page = self.client.get(status_url)
        self.assertContains(page, 'Final material quotation sent')
        self.assertContains(page, 'Issue Invoice')
        self.assertContains(page, reverse('payments:invoice_issue', args=[self.req.pk]))

    def test_receipt_upload_returns_to_correct_material_page(self):
        for i in range(5):
            MaterialPurchaseRequest.objects.create(
                request=ServiceRequest.objects.create(
                    customer=self.customer,
                ),
                handyman=self.handyman,
                items=f'New material request {i}',
                estimated_cost=Decimal('500.00'),
            )

        self.client.force_login(self.handyman)

        materials_url = reverse('payments:my_materials')
        expected_url = (
            materials_url
            + f'?material={self.purchase.pk}'
            + f'#material-{self.purchase.pk}'
        )

        first_page = self.client.get(materials_url)

        self.assertNotIn(
            self.purchase,
            first_page.context['purchases'],
        )

        upload_url = reverse(
            'payments:receipt_upload',
            args=[self.purchase.pk],
        )

        response = self.client.post(
            upload_url,
            {
                'image': image(),
                'amount_spent': '850.00',
            },
        )

        self.assertRedirects(response, expected_url)

        self.assertTrue(
            MaterialReceipt.objects.filter(
                purchase_request=self.purchase,
                amount_spent=Decimal('850.00'),
            ).exists()
        )

        page = self.client.get(
            materials_url,
            {'material': self.purchase.pk},
        )

        self.assertEqual(
            page.context['pagination']['page'].number,
            2,
        )

        self.assertIn(
            self.purchase,
            page.context['purchases'],
        )

        self.assertContains(
            page,
            f'id="material-{self.purchase.pk}"',
        )

    def test_only_the_handyman_and_only_with_receipts(self):
        with self.assertRaises(ValidationError):
            receipts_done(self.handyman, self.purchase)        # nothing uploaded yet
        self.upload('100')
        with self.assertRaises(ValidationError):
            receipts_done(self.customer, self.purchase)
