"""Refunds when a request is cancelled (team decisions of 28 Dec 2026): the processing fee once the visit is booked,
the materials already bought, the receipts still to review, and what the administrator decides."""
from datetime import datetime, time, timedelta
from decimal import Decimal as D
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from archive.services import _open_work
from jobs.models import TimeLog
from payments import auto_invoice
from payments.kept import KeptAmount
from payments.models import Invoice, MaterialReceipt, Quotation, Refund

from . import cancellation
from .cancellation import PlanChanged, cancel_plan, keep_rest
from .models import Appointment, ServiceRequest
from .stages import stage_of, with_records
from .test_cancellation import Base

WHY = 'The handyman came at 09:10 and nobody was at home.'


class MoneyBase(Base):
    """Labour 1,000, processing fee 150, materials 500: 1,650 paid."""

    def setUp(self):
        super().setUp()
        self.quotation, self.invoice = self.paid()

    def receipt(self, amount, status='submitted'):
        MaterialReceipt.objects.filter(pk=self.buy(self.quotation, amount).pk).update(status=status)
        return MaterialReceipt.objects.latest('pk')

    def kept(self):
        return {k.kind: k.amount for k in KeptAmount.objects.all()}

    def review(self, receipt, action='approve', note=''):
        return self.page(self.admin, 'payments:receipt_action', receipt.pk, post={'action': action, 'note': note}, follow=True)


class ProcessingFee(MoneyBase):
    def test_no_date_yet_everything_goes_back(self):
        self.assertEqual(self.cancel().refund_total, D('1650'))
        self.assertEqual(self.kept(), {})

    def test_a_date_the_customer_has_not_accepted_is_not_booked(self):
        Appointment.objects.create(service_request=self.sr, handyman=self.anna, appointment_type='service', time_slot='morning',
                                   appointment_date=timezone.localdate() + timedelta(days=3))
        self.assertEqual(cancel_plan(self.sr).refund_total, D('1650'))

    def test_booked_the_fee_is_kept(self):
        self.book()
        plan = self.cancel()
        self.assertEqual((plan.refund_total, self.kept()), (D('1500'), {'fee': D('150')}))
        self.assertIn('was already booked', plan.kept[0])
        self.told(self.customer, 'The processing fee of MUR 150.00 is not refunded')
        Refund.objects.get().complete(self.admin, 'BANK-1')
        stage = stage_of(self.sr)
        self.assertEqual((stage.money, stage.waiting_on, stage.note), ('kept', 'Nobody', 'MUR 150.00 kept: processing fee.'))

    def test_the_job_page_leads_to_the_cancel_page_until_work_starts(self):
        job = self.book()
        link = reverse('bookings:cancel_request', args=[self.sr.pk])
        page = self.page(self.customer, 'jobs:detail', job.pk)
        self.assertContains(page, link)
        self.assertNotContains(page, 'Ask to cancel this job')
        self.assertNotContains(self.page(self.anna, 'jobs:detail', job.pk), link)
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        page = self.page(self.customer, 'jobs:detail', job.pk)
        self.assertNotContains(page, link)
        self.assertContains(page, 'Ask to cancel this job')

    def test_the_handyman_left_so_the_fee_goes_back(self):
        self.book()
        self.withdraw()
        self.assertEqual(self.cancel().refund_total, D('1650'))

    def test_the_visit_passed_and_nobody_clocked_in(self):
        self.book()
        Appointment.objects.update(appointment_date=timezone.localdate() - timedelta(days=1))
        plan = self.cancel()
        self.assertEqual((plan.refund_total, self.kept()), (D('1500'), {'fee': None}))          # an administrator decides
        self.assertEqual(cancellation.open_money(self.sr), [(self.invoice, D('150'))])
        self.told(self.admin, 'nobody clocked in')

    def test_not_missed_before_the_slot_is_over(self):
        self.book()
        today = timezone.localdate()
        Appointment.objects.update(appointment_date=today)
        for hour, checks in ((11, 0), (12, 1)):
            with patch('bookings.cancellation.timezone.now', return_value=timezone.make_aware(datetime.combine(today, time(hour)))):
                self.assertEqual(len(cancel_plan(self.sr).to_check), checks)

    def test_an_earlier_refund_never_makes_the_total_too_high(self):
        self.book()
        self.invoice.record_refund(self.admin, amount=D('1600'), kind='refund', reason='other')
        self.assertEqual((self.cancel().refund_total, self.kept()), (0, {'fee': D('50')}))


class AdminCancels(MoneyBase):
    def go(self, asked, **extra):
        page = self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk)
        seen = {f"seen_{o['value']}": o['plan'].key for o in page.context['options']}
        done = self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk, follow=True,
                         post={**seen, 'asked': asked, 'reason': 'Agreed on the phone', **extra})
        self.refresh()
        return done

    def test_who_asked_decides_the_fee(self):
        self.book()
        page = self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk)
        self.assertContains(page, 'MUR 1,500.00 to be refunded')
        self.assertContains(page, 'MUR 1,650.00 to be refunded')
        done = self.go('customer')
        self.assertContains(done, 'Kept: processing fee')
        self.assertEqual((Refund.objects.get().amount, self.kept()), (D('1500'), {'fee': D('150')}))
        self.told(self.customer, 'was cancelled as you asked')

    def test_handyconnect_cancels(self):
        self.book()
        self.go('handyconnect')
        self.assertEqual((Refund.objects.get().amount, self.kept()), (D('1650'), {}))
        self.told(self.customer, 'was cancelled by HandyConnect')

    def test_an_unknown_answer_changes_nothing(self):
        self.assertContains(self.go('nobody'), 'Say who is cancelling')
        self.assertEqual(self.sr.status, 'assigned')


class MaterialsBought(MoneyBase):
    def test_the_example_of_the_discussion(self):
        """Labour 1,500, fee 150, materials 800, approved receipts 600: 1,700 back and 600 of materials left."""
        sr = ServiceRequest.objects.create(customer=self.customer, chosen_handyman=self.bruno, service_category='Plumbing',
                                           materials_provider='handyman', status='submitted', service_address='Moka', problem_description='Tap')
        from . import services
        self.offer = services.send_request(sr)
        services.respond_to_assignment(self.offer, self.bruno, True)
        self.sr = sr
        self.refresh()
        with patch('payments.quotations.processing_fee_percent', return_value=D('10')):
            quote, invoice = self.paid(handyman=self.bruno, labour='1500', price='800')
        self.assertEqual(invoice.total_amount, D('2450'))
        self.buy(quote, '600')
        self.book(handyman=self.bruno)
        page = self.page(self.customer, 'bookings:cancel_request', sr.pk)
        self.assertContains(page, 'get back MUR 1,700.00')
        self.assertContains(page, 'Materials worth MUR 600.00 were already bought and will be left with you')
        self.assertEqual(self.cancel().refund_total, D('1700'))
        self.assertEqual(self.kept(), {'fee': D('150'), 'materials': D('600')})
        self.assertEqual(stage_of(self.sr).note, 'To be refunded: MUR 1,700.00. MUR 750.00 kept: processing fee, materials already bought.')

    def test_nothing_bought(self):
        self.assertEqual(cancel_plan(self.sr).refund_total, D('1650'))
        self.quotation.purchase_request.no_materials_purchased = True
        self.quotation.purchase_request.save()
        self.assertEqual(cancel_plan(self.sr).refund_total, D('1650'))

    def test_rejected_receipts_are_not_deducted(self):
        self.receipt('200', 'approved')
        self.receipt('250', 'rejected')
        self.assertEqual(cancel_plan(self.sr).refund_total, D('1450'))

    def test_spent_more_than_quoted(self):
        self.receipt('700', 'approved')
        self.assertEqual((self.cancel().refund_total, self.kept()), (D('1150'), {'materials': D('500')}))

    def test_an_accepted_and_paid_higher_cost_raises_the_limit(self):
        extra = Quotation.objects.create(request=self.sr, quotation_type='extra', extra_for=self.quotation, work_description='x',
                                         labour_estimate=self.quotation.labour_estimate, total_amount=D('200'),
                                         materials_amount=D('700'), status='accepted', created_by=self.anna)
        self.pay(auto_invoice.issue_additional_if_ready(extra))
        self.receipt('650', 'approved')
        plan = self.cancel()
        self.assertEqual(plan.refund_total, D('1200'))                    # 1650 + 200 - 650
        self.assertEqual(sorted(k.amount for k in KeptAmount.objects.all()), [D('150'), D('500')])

    def test_an_approval_after_the_preview_is_noticed(self):
        receipt = self.receipt('300')
        key = cancel_plan(self.sr).key
        MaterialReceipt.objects.filter(pk=receipt.pk).update(status='approved')
        with self.assertRaises(PlanChanged):
            self.cancel(seen=key)


class ReceiptsToReview(MoneyBase):
    def setUp(self):
        super().setUp()
        self.book()
        self.first, self.second = self.receipt('300'), self.receipt('150')
        self.plan = cancel_plan(self.sr)
        self.cancel()

    def test_the_refund_waits(self):
        self.assertEqual((self.plan.refunds, Refund.objects.count()), ([], 0))
        self.assertIn('at least MUR 1,050.00', self.plan.to_check[0][0])
        stage = stage_of(self.sr)
        self.assertEqual((stage.money, stage.waiting_on), ('decide', 'Admin'))
        self.assertIn('Review the material receipts', stage.note)
        self.assertContains(self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk), 'We are checking the material receipts')
        page = self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk)
        self.assertContains(page, 'href="#materials-bought"')
        self.assertContains(page, reverse('payments:receipt_action', args=[self.first.pk]))
        with self.assertRaisesMessage(ValidationError, 'Review the material receipts first'):
            keep_rest(self.sr, self.admin, WHY)

    def test_the_last_review_creates_one_refund(self):
        self.review(self.first)
        self.assertFalse(Refund.objects.exists())
        done = self.review(self.second, 'reject', 'Not for this job')
        self.assertContains(done, 'A refund of MUR 1,200.00 was created')
        self.assertEqual((Refund.objects.get().amount, self.kept()), (D('1200'), {'fee': D('150'), 'materials': D('300')}))
        self.told(self.customer, 'MUR 1,200.00 is being refunded to you')
        self.told(self.admin, 'Refund to send')
        self.assertIsNone(cancellation.settle_receipts(self.sr))                 # again: nothing happens twice
        self.assertEqual(Refund.objects.count(), 1)

    def test_all_rejected(self):
        self.review(self.first, 'reject', 'No')
        self.review(self.second, 'reject', 'No')
        self.assertEqual((Refund.objects.get().amount, self.kept()['materials']), (D('1500'), 0))


class MissedVisitAndReceipts(MoneyBase):
    def test_reviewing_the_receipts_does_not_decide_the_fee(self):
        self.book()
        receipt = self.receipt('300')
        Appointment.objects.update(appointment_date=timezone.localdate() - timedelta(days=1))
        self.cancel()
        self.review(receipt)
        self.assertEqual(Refund.objects.get().amount, D('1200'))                 # 1650 - 300 - the fee
        self.assertEqual(cancellation.open_money(self.sr), [(self.invoice, D('150'))])
        self.assertEqual(stage_of(self.sr).money, 'refund')
        self.assertIn('MUR 150.00 more to decide on', stage_of(self.sr).note)
        keep_rest(self.sr, self.admin, WHY)
        self.assertEqual(cancellation.open_money(self.sr), [])


class AdminDecides(MoneyBase):
    def setUp(self):
        super().setUp()
        self.book()
        Appointment.objects.update(appointment_date=timezone.localdate() - timedelta(days=1))
        self.cancel()

    def keep(self, user, note=WHY):
        return self.page(user, 'bookings:admin_keep_rest', self.sr.pk, post={'note': note}, follow=True)

    def test_keep_it(self):
        page = self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk)
        self.assertContains(page, 'id="modal-keep"')
        self.assertContains(page, reverse('payments:refund_create', args=[self.invoice.pk]))
        self.assertContains(self.keep(self.admin, 'short'), 'Explain why the money is kept')
        self.assertContains(self.keep(self.admin), 'MUR 150.00 is kept')
        row = KeptAmount.objects.get(kind='decision')
        self.assertEqual((row.kind, row.amount, row.note, row.created_by), ('decision', D('150'), WHY, self.admin))
        self.assertContains(self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk), WHY)
        self.assertContains(self.keep(self.admin), 'no money left to decide on')
        self.assertEqual(KeptAmount.objects.filter(kind='decision').count(), 1)

    def test_or_refund_it(self):
        self.invoice.refresh_from_db()
        self.invoice.record_refund(self.admin, amount=D('150'), kind='refund', reason='cancelled_job')
        self.assertEqual(cancellation.open_money(self.sr), [])
        self.assertNotContains(self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk), 'id="modal-keep"')

    def test_only_an_administrator(self):
        for user in (self.customer, self.anna):
            self.assertEqual(self.keep(user).status_code, 403)
        self.assertFalse(KeptAmount.objects.filter(kind='decision').exists())

    def test_the_archive_accepts_a_kept_amount_as_the_decision(self):
        Refund.objects.all().delete()
        text = 'no refund or credit has been decided'
        blocked = lambda: next(q for label, q in _open_work(self.admin, 'admin') if text in label)
        self.assertTrue(ServiceRequest.objects.filter(blocked(), pk=self.sr.pk).exists())
        keep_rest(self.sr, self.admin, WHY)
        self.assertFalse(ServiceRequest.objects.filter(blocked(), pk=self.sr.pk).exists())

    def test_a_list_needs_no_extra_query_per_request(self):
        keep_rest(self.sr, self.admin, WHY)
        row = with_records(ServiceRequest.objects.filter(pk=self.sr.pk)).get()
        with self.assertNumQueries(0):
            stage_of(row)
