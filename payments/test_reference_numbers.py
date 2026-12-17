"""Document numbers tied to the request: quotation numbers (QT-1029 for SR-1029) everywhere they are shown,
and the request reference on the payout PDF."""
import importlib
from contextlib import contextmanager
from unittest.mock import patch
from datetime import timedelta
from decimal import Decimal

from django.apps import apps
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import ImageDraw

from bookings.models import ServiceRequest

from .models import Invoice, Quotation, QuotationCounter, quotation_number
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
        base = 'QT-' + self.req.reference.replace('SR-', '')
        self.assertEqual(quotation_number(self.req, []), base)
        self.assertEqual(quotation_number(self.req, [base, f'{base}-2']), f'{base}-3')
        self.assertEqual(quotation_number(self.req, [base, f'{base}-3']), f'{base}-4')     # -2 stays unused
        self.assertEqual(quotation_number(self.req, [f'{base}-2']), f'{base}-3')          # first one deleted
        self.assertEqual(quotation_number(self.req, [base, f'{base}-9', f'{base}-10']), f'{base}-11')
        self.assertEqual(quotation_number(self.req, [base, 'QT-99999', f'{base}9-2']), f'{base}-2')  # other requests

    def test_a_deleted_quotation_number_is_not_given_again(self):
        digits = self.req.reference.replace('SR-', '')
        extra = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(extra.number, f'QT-{digits}-3')
        self.material.delete()                                         # leaves a gap at -2
        again = make_quotation(self.req, self.admin, Quotation.FINAL, '100.00', status=Quotation.SENT)
        self.assertEqual(again.number, f'QT-{digits}-4')

    def test_deleting_the_highest_number_does_not_give_it_out_again(self):
        digits = self.req.reference.replace('SR-', '')
        extra = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(extra.number, f'QT-{digits}-3')
        extra.delete()                                                  # the highest one goes
        again = make_quotation(self.req, self.admin, Quotation.FINAL, '100.00', status=Quotation.SENT)
        self.assertEqual(again.number, f'QT-{digits}-4')
        again.delete()
        third = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(third.number, f'QT-{digits}-5')

    def test_deleting_every_quotation_does_not_start_again(self):
        digits = self.req.reference.replace('SR-', '')
        Quotation.objects.filter(request=self.req).delete()
        fresh = make_quotation(self.req, self.admin, Quotation.LABOUR, '100.00')
        self.assertEqual(fresh.number, f'QT-{digits}-3')

    def test_a_new_version_does_not_move_the_counter(self):
        self.labour.status = Quotation.REPLACED
        self.labour.save()
        Quotation.objects.create(request=self.req, quotation_type=Quotation.LABOUR, work_description='v2',
                                 total_amount=Decimal('1'), created_by=self.admin, previous=self.labour, revision_number=2)
        self.assertEqual(QuotationCounter.objects.get(request=self.req).last, 2)
        extra = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(extra.number, 'QT-' + self.req.reference.replace('SR-', '') + '-3')

    def test_each_request_has_its_own_counter(self):
        other = ServiceRequest.objects.create(customer=self.customer)
        first = make_quotation(other, self.admin, Quotation.LABOUR, '500.00')
        self.assertEqual(first.number, 'QT-' + other.reference.replace('SR-', ''))
        self.assertEqual(QuotationCounter.objects.get(request=other).last, 1)
        self.assertEqual(QuotationCounter.objects.get(request=self.req).last, 2)

    def test_a_request_without_a_counter_starts_after_its_highest_number(self):
        digits = self.req.reference.replace('SR-', '')
        QuotationCounter.objects.filter(request=self.req).delete()      # a request from before the counter
        extra = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(extra.number, f'QT-{digits}-3')

    def test_a_counter_behind_the_numbers_jumps_past_them(self):
        digits = self.req.reference.replace('SR-', '')
        QuotationCounter.objects.filter(request=self.req).update(last=0)
        Quotation.objects.filter(pk=self.material.pk).update(number=f'QT-{digits}-7')     # set by hand
        extra = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(extra.number, f'QT-{digits}-8')

    def test_a_number_set_by_hand_is_kept(self):
        manual = Quotation.objects.create(request=self.req, quotation_type=Quotation.EXTRA, work_description='x',
                                          total_amount=Decimal('1'), created_by=self.admin, status=Quotation.SENT,
                                          number='QT-OLD-1')
        self.assertEqual(manual.number, 'QT-OLD-1')
        self.assertEqual(QuotationCounter.objects.get(request=self.req).last, 2)

    def test_a_refused_save_does_not_use_up_a_number(self):
        digits = self.req.reference.replace('SR-', '')
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_quotation(self.req, self.admin, Quotation.LABOUR, '100.00', status=Quotation.SENT)   # second live labour
        self.assertEqual(QuotationCounter.objects.get(request=self.req).last, 2)
        extra = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(extra.number, f'QT-{digits}-3')

    def test_a_request_without_a_reference_uses_its_id(self):
        other = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequest.objects.filter(pk=other.pk).update(reference='')
        other.refresh_from_db()
        quotation = make_quotation(other, self.admin, Quotation.LABOUR, '500.00')
        self.assertEqual(quotation.number, f'QT-{other.pk}')

    def test_deleting_a_request_removes_its_counter(self):
        other = ServiceRequest.objects.create(customer=self.customer)
        Quotation.objects.filter(request=other).delete()
        QuotationCounter.objects.create(request=other, last=4)
        other.delete()
        self.assertFalse(QuotationCounter.objects.filter(last=4).exists())

    def test_versions_share_a_number_but_not_a_revision(self):
        self.labour.status = Quotation.REPLACED
        self.labour.save()
        version_2 = Quotation.objects.create(
            request=self.req, quotation_type=Quotation.LABOUR, work_description='v2', total_amount=Decimal('1'),
            created_by=self.admin, previous=self.labour, revision_number=2)
        self.assertEqual(version_2.number, self.labour.number)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Quotation.objects.filter(pk=version_2.pk).update(revision_number=1)

    def test_demo_reset_can_clear_versions_and_delete(self):
        # seed_demo --reset clears `previous` on every demo quotation, then deletes them
        self.labour.status = Quotation.REPLACED
        self.labour.save()
        Quotation.objects.create(request=self.req, quotation_type=Quotation.LABOUR, work_description='v2',
                                 total_amount=Decimal('1'), created_by=self.admin, previous=self.labour, revision_number=2)
        Invoice.objects.filter(request=self.req).delete()
        Quotation.objects.filter(request=self.req).update(previous=None, based_on=None, extra_for=None)
        Quotation.objects.filter(request=self.req).delete()
        self.assertFalse(Quotation.objects.filter(request=self.req).exists())

    def test_migration_fills_the_counters_from_existing_numbers(self):
        digits = self.req.reference.replace('SR-', '')
        make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)   # -3
        Quotation.objects.filter(pk=self.material.pk).delete()
        other = ServiceRequest.objects.create(customer=self.customer)                          # no quotations
        QuotationCounter.objects.all().delete()
        migration = importlib.import_module('payments.migrations.0020_quotation_counter')
        migration.fill_counters(apps, None)
        self.assertEqual(QuotationCounter.objects.get(request=self.req).last, 3)
        self.assertFalse(QuotationCounter.objects.filter(request=other).exists())
        again = make_quotation(self.req, self.admin, Quotation.FINAL, '100.00', status=Quotation.SENT)
        self.assertEqual(again.number, f'QT-{digits}-4')

    def test_two_quotations_saved_at_the_same_moment_get_different_numbers(self):
        # Both work out their number before either is saved, so both pick the same next number.
        digits = self.req.reference.replace('SR-', '')
        stale = quotation_number(self.req, Quotation.objects.filter(request=self.req))
        first = make_quotation(self.req, self.admin, Quotation.EXTRA, '100.00', status=Quotation.SENT)
        self.assertEqual(first.number, stale)
        real = Quotation._next_number
        calls = []

        def clashing(quotation):
            calls.append(1)
            return stale if len(calls) == 1 else real(quotation)
        with patch.object(Quotation, '_next_number', clashing):
            second = make_quotation(self.req, self.admin, Quotation.FINAL, '100.00', status=Quotation.SENT)
        self.assertEqual(len(calls), 2)                                # refused once, then retried
        self.assertEqual(second.number, f'QT-{digits}-4')
        self.assertEqual(Quotation.objects.filter(number=stale).count(), 1)

    def test_the_database_refuses_a_duplicate_number(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Quotation.objects.filter(pk=self.material.pk).update(number=self.labour.number)

    def test_other_save_errors_are_not_hidden(self):
        # A second live labour quotation breaks a different rule: it is refused, not retried as a number clash.
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_quotation(self.req, self.admin, Quotation.LABOUR, '100.00', status=Quotation.SENT)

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

    def test_customer_quotations_page_shows_both_references(self):
        self.client.force_login(self.customer)
        page = self.client.get(reverse('payments:my_quotations'))
        self.assertContains(page, f'{self.req.reference} · {self.labour.number}')
        self.assertContains(page, f'{self.req.reference} · {self.material.number}')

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
