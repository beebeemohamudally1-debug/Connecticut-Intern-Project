"""Document numbers tied to the request: quotation numbers (QT-1029 for SR-1029) everywhere they are shown,
and the request reference on the payout PDF."""
import importlib
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal

from django.apps import apps
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import ImageDraw

from bookings.models import ServiceRequest

from .models import Invoice, Quotation, quotation_number
from .test_invoicing import make_quotation, make_service_request, make_user
from .test_payouts import PayoutBase


@contextmanager
def drawn_text():
    """Collect every piece of text drawn on a PDF page."""
    drawn, real = [], ImageDraw.ImageDraw.text

    def text(self, xy, value, *args, **kwargs):
        drawn.append(str(value))
        return real(self, xy, value, *args, **kwargs)

    ImageDraw.ImageDraw.text = text
    try:
        yield drawn
    finally:
        ImageDraw.ImageDraw.text = real


class RequestWithQuotes(TestCase):
    """One request with a labour and a material quotation (the older pair, enough for an invoice)."""

    def setUp(self):
        self.admin = make_user('admin1', 'admin')
        self.customer = make_user('cust1', 'customer')
        self.req = make_service_request(self.customer)
        self.labour = make_quotation(self.req, self.admin, Quotation.LABOUR, '11000.00')
        self.material = make_quotation(self.req, self.admin, Quotation.MATERIAL, '1500.00')

    def issue(self):
        return Invoice.issue_job(self.admin, self.req, timezone.localdate() + timedelta(days=5))

    def pay(self, invoice, amount, clear):
        return invoice.record_payment(self.admin, amount=Decimal(amount), date_received=timezone.localdate(),
                                      method='bank_transfer', reference='TRF-1', clear=clear)


class QuotationNumberTests(RequestWithQuotes):

    def test_numbers_follow_the_request(self):
        digits = self.req.reference.replace('SR-', '')
        self.assertEqual(self.labour.number, f'QT-{digits}')
        self.assertEqual(self.material.number, f'QT-{digits}-2')
        third = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(third.number, f'QT-{digits}-3')

    def test_each_request_starts_again(self):
        other = ServiceRequest.objects.create(customer=self.customer)
        quotation = make_quotation(other, self.admin, Quotation.LABOUR, '500.00')
        self.assertEqual(quotation.number, 'QT-' + other.reference.replace('SR-', ''))

    def test_a_new_version_keeps_the_number(self):
        self.labour.status = Quotation.REPLACED
        self.labour.save()
        version_2 = Quotation.objects.create(
            request=self.req, quotation_type=Quotation.LABOUR, work_description='v2', total_amount=Decimal('1'),
            created_by=self.admin, previous=self.labour, revision_number=2)
        self.assertEqual(version_2.number, self.labour.number)

    def test_the_number_never_changes(self):
        number = self.labour.number
        self.labour.work_description = 'Changed'
        self.labour.save()
        self.labour.refresh_from_db()
        self.assertEqual(self.labour.number, number)

    def test_a_gap_is_not_reused(self):
        self.assertEqual(quotation_number(self.req, ['QT-1001', 'QT-1001-3']), 'QT-1001-2')
        self.assertEqual(quotation_number(self.req, ['QT-1001', 'QT-1001-2']), 'QT-1001-3')

    def test_migration_numbers_existing_quotations_the_same_way(self):
        before = dict(Quotation.objects.values_list('pk', 'number'))
        Quotation.objects.update(number='')
        migration = importlib.import_module('payments.migrations.0018_quotation_number')
        migration.number_existing(apps, None)
        self.assertEqual(dict(Quotation.objects.values_list('pk', 'number')), before)

    def test_admin_list_shows_and_searches_the_number(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('payments:quotation_list'), {'q': self.labour.number})
        self.assertContains(page, self.labour.number)
        self.assertNotContains(page, f'Q-{self.labour.pk}<')

    def test_quotation_pdf_uses_the_number(self):
        self.client.force_login(self.customer)
        with drawn_text() as drawn:
            self.client.get(reverse('payments:quotation_pdf', args=[self.labour.pk]))
        self.assertTrue(any(self.labour.number in text for text in drawn))
        self.assertFalse(any(f'Q-{self.labour.pk}' in text for text in drawn))


class PdfReferenceTests(RequestWithQuotes):
    def test_payment_record_pdf_shows_the_quotation_number(self):
        invoice = self.issue()
        self.pay(invoice, '12500.00', clear=True)
        payment = self.labour.payment
        self.client.force_login(self.customer)
        with drawn_text() as drawn:
            self.client.get(reverse('payments:payment_pdf', args=[payment.pk]))
        self.assertIn(f'PMT-{payment.pk}', drawn)
        self.assertTrue(any(f'Quotation {self.labour.number}' in text for text in drawn))
        self.assertFalse(any(f'Q-{self.labour.pk}' in text for text in drawn))


class PayoutPdfReferenceTests(PayoutBase):
    def test_payout_pdf_shows_the_request(self):
        job = self.make_job(receipt=False)
        payout = self.pay(job)
        self.client.force_login(self.admin)
        with drawn_text() as drawn:
            self.client.get(reverse('payments:payout_pdf', args=[payout.pk]))
        self.assertTrue(any(f'Service request {job.service_request.reference}' in text for text in drawn))
