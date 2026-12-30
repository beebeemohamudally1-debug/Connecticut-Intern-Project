"""A new handyman on a paid job sets his own price (payments/new_price.py): what the customer paid counts towards it, he
pays the difference or gets it back, and he may decline."""
from datetime import timedelta
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job
from payments import auto_invoice, new_price
from payments.history import customer_payment_rows
from payments.kept import KeptAmount
from payments.models import Invoice, InvoicePayment, MaterialReceipt, Quotation, Refund, request_payment_state
from payments.overdue import remind_overdue
from payments.payouts import payable_limit
from payments.quotations import submit_service_quotation

from . import cancellation, services
from .cancellation import cancel_plan
from .models import InspectionRequest, ServiceRequestAssignment as Offer
from .stages import stage_of, timeline_of
from .test_cancellation import Base


class NewPriceBase(Base):
    """anna was paid 1,650 (labour 1,000, fee 150, materials 500). bruno took over."""

    def take_over(self, bought=None, status='approved'):
        self.first, self.old = self.paid()
        if bought:
            self.receipt = self.buy(self.first, bought)
            MaterialReceipt.objects.filter(pk=self.receipt.pk).update(status=status)
        self.next(self.bruno, reason='no_show')

    def next(self, who, **kw):
        services.respond_to_assignment(self.reassign(who, **kw), who, True)
        self.refresh()

    def price(self, labour='1000', price='500', who=None):
        quotation = self.quote(handyman=who or self.bruno, labour=labour, price=price)
        Quotation.objects.filter(pk=quotation.pk).update(status='sent')
        quotation.refresh_from_db()
        return quotation

    def approve(self, quotation, **kw):
        done = new_price.approve(quotation, self.customer, **kw)
        self.old.refresh_from_db()
        self.sr.refresh_from_db()
        return done

    def answer(self, quotation, **post):
        return self.page(self.customer, 'payments:quotation_detail', quotation.pk, post=post, follow=True)


class TheMoney(NewPriceBase):
    def test_higher_price_the_customer_pays_the_difference(self):
        self.take_over()
        new, money = self.approve(self.price(labour='1600'))                         # 1600 + 240 + 500 = 2340
        self.assertEqual((money.to_pay, money.refund, new.balance, new.status), (D('690'), 0, D('690'), 'issued'))
        self.assertEqual((self.old.status, self.old.replaced_by, self.old.refundable), ('cancelled', new, 0))
        self.assertEqual(request_payment_state(self.sr), 'partial')
        self.assertFalse(services.service_payment_readiness(self.sr)['ready'])
        self.told(self.customer, 'Pay MUR 690.00')
        self.pay(new, D('690'), 'TRF-2')
        self.assertTrue(services.service_payment_readiness(self.sr)['ready'])
        self.assertEqual(self.book(handyman=self.bruno, days=4).handyman, self.bruno)

    def test_lower_price_the_rest_goes_back(self):
        self.take_over()
        new, money = self.approve(self.price(labour='800', price='200'))             # 800 + 120 + 200 = 1120
        self.assertEqual((money.refund, new.status, new.balance), (D('530'), 'paid', 0))
        refund = Refund.objects.get(kind='refund')
        self.assertEqual((refund.amount, refund.status, refund.reason, refund.invoice), (D('530'), 'pending', 'new_price', self.old))
        self.assertEqual(self.old.refundable, 0)
        self.assertTrue(services.service_payment_readiness(self.sr)['ready'])
        self.told(self.admin, 'Refund to send')
        self.told(self.bruno, 'You can now buy the materials')

    def test_same_price(self):
        self.take_over()
        new, money = self.approve(self.price())
        self.assertEqual((money.to_pay, money.refund, new.status), (0, 0, 'paid'))
        self.assertFalse(Refund.objects.filter(kind='refund').exists())

    def test_materials_already_bought_stay_paid(self):
        self.take_over(bought='300')
        new, money = self.approve(self.price(labour='1000', price='200'))            # 1350 left, new price 1350
        self.assertEqual((money.materials, money.credit, new.status), (D('300'), D('1350'), 'paid'))
        self.assertEqual((KeptAmount.objects.get().amount, self.old.refundable), (D('300'), D('300')))

    def test_a_receipt_refused_later_is_refunded(self):
        self.take_over(bought='300', status='submitted')
        new, money = self.approve(self.price(labour='1000', price='200'))
        self.assertTrue(money.waiting)
        self.assertFalse(Refund.objects.filter(kind='refund').exists())
        self.page(self.admin, 'payments:receipt_action', self.receipt.pk, post={'action': 'reject', 'note': 'Not a receipt'})
        refund = Refund.objects.get(kind='refund')
        self.assertEqual((refund.amount, refund.reason, refund.invoice), (D('300'), 'new_price', self.old))
        self.assertEqual(KeptAmount.objects.get().amount, 0)

    def test_the_first_handymans_receipts_can_still_be_reviewed(self):
        """Payment Status shows only the receipts of the handyman on the job, so the request page has the others."""
        self.take_over(bought='300', status='submitted')
        new, _ = self.approve(self.price(labour='1000', price='200'))
        mine = MaterialReceipt.objects.create(purchase_request=new.labour_quotation.purchase_request, uploaded_by=self.bruno,
                                              image='y.png', amount_spent=D('180'))
        url = reverse('bookings:admin_request_detail', args=[self.sr.pk])
        page = self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk)
        self.assertContains(page, reverse('payments:receipt_action', args=[self.receipt.pk]))
        self.assertNotContains(page, reverse('payments:receipt_action', args=[mine.pk]))
        done = self.page(self.admin, 'payments:receipt_action', self.receipt.pk, post={'action': 'approve', 'next': url})
        self.assertRedirects(done, url)
        self.assertContains(self.client.get(url), 'To repay Anna')

    def test_a_receipt_approved_later_changes_nothing(self):
        self.take_over(bought='300', status='submitted')
        self.approve(self.price(labour='1000', price='200'))
        self.page(self.admin, 'payments:receipt_action', self.receipt.pk, post={'action': 'approve'})
        self.assertFalse(Refund.objects.filter(kind='refund').exists())
        self.assertEqual(KeptAmount.objects.get().amount, D('300'))

    def test_partly_paid(self):
        self.first, self.old = self.accept_quote()
        self.pay(self.old, D('400'))
        self.next(self.bruno, reason='unavailable')
        new, money = self.approve(self.price())
        self.assertEqual((money.credit, new.balance), (D('400'), D('1250')))
        page = self.page(self.customer, 'payments:my_invoices')              # not "Partly refunded": the money moved
        self.assertContains(page, f'Replaced by {new.number}')

    def test_extra_materials_invoice_counts_too(self):
        self.first, self.old = self.paid()
        extra = Quotation.objects.create(request=self.sr, quotation_type='extra', extra_for=self.first, work_description='x',
                                         labour_estimate=self.first.labour_estimate, total_amount=D('100'),
                                         materials_amount=D('600'), status='accepted', created_by=self.anna)
        added = auto_invoice.issue_additional_if_ready(extra)
        self.pay(added)
        self.next(self.bruno, reason='no_show')
        new, money = self.approve(self.price(labour='1600'))
        self.assertEqual((money.credit, new.balance), (D('1750'), D('590')))
        added.refresh_from_db()
        self.assertEqual((added.status, added.replaced_by), ('cancelled', new))

    def test_a_third_handyman(self):
        self.take_over()
        new, _ = self.approve(self.price(labour='1600'))
        self.pay(new, D('690'), 'TRF-2')
        self.next(self.chloe, reason='unavailable')
        last, money = new_price.approve(self.price(labour='1000', who=self.chloe), self.customer)
        self.assertEqual((money.credit, money.refund, last.status), (D('2340'), D('690'), 'paid'))

    def test_the_payout_uses_the_new_price(self):
        self.take_over(bought='300')
        self.approve(self.price(labour='800', price='200'))
        job = self.book(handyman=self.bruno, days=4)
        self.assertEqual(payable_limit(job), D('1000.00'))                 # 800 labour + 200 materials, no fee, not anna's 300

    def test_cancelling_after_the_new_price(self):
        self.take_over(bought='300')
        new, _ = self.approve(self.price(labour='1600', price='200'))      # 1600 + 240 + 200 = 2040, 1350 counts
        self.pay(new, D('690'), 'TRF-2')
        self.book(handyman=self.bruno, days=4)
        self.assertEqual(self.cancel().refund_total, D('1800'))            # all but the new fee; anna's 300 stay paid
        self.assertEqual(cancellation.open_money(self.sr), [])
        self.assertEqual(stage_of(self.sr).money, 'refund')

    def test_all_or_nothing(self):
        from unittest.mock import patch
        self.take_over()
        quotation = self.price(labour='1600')
        with patch('payments.new_price._tell', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.approve(quotation)
        quotation.refresh_from_db()
        self.old.refresh_from_db()
        self.assertEqual((quotation.status, self.old.status, Refund.objects.count(), Invoice.objects.count()), ('sent', 'paid', 0, 1))

    def test_twice_is_once(self):
        self.take_over()
        quotation = self.price(labour='800')
        self.approve(quotation)
        with self.assertRaises(ValidationError):
            self.approve(quotation)
        self.assertEqual((Invoice.objects.count(), Refund.objects.count()), (2, 2))

    def test_the_amounts_changed_meanwhile(self):
        self.take_over(bought='300')
        quotation = self.price()
        key = new_price.position(quotation).key
        self.old.record_refund(self.admin, amount=D('100'), kind='refund', reason='other')
        with self.assertRaisesMessage(ValidationError, 'The amounts changed'):
            self.approve(quotation, seen=key)

    def test_only_the_customer(self):
        self.take_over()
        with self.assertRaises(ValidationError):
            new_price.approve(self.price(), self.stranger)


class TheCustomerDeclines(NewPriceBase):
    def test_the_money_stays_and_an_admin_finds_the_next_one(self):
        self.take_over()
        quotation = self.price(labour='3000')
        page = self.answer(quotation, decline='1')
        self.assertContains(page, 'We are finding you another handyman')
        self.assertContains(page, 'You declined the price of Bruno')
        self.assertContains(page, 'Cancel this request')
        self.refresh()
        offer = Offer.objects.get(handyman=self.bruno)
        self.assertEqual((offer.status, offer.ended_by_role, offer.end_reason), ('ended', 'customer', 'price_declined'))
        self.told(self.bruno, 'It does not count against you')
        self.told(self.admin, 'declined the price of Bruno')
        stage = stage_of(self.sr)
        self.assertEqual((stage.short, stage.waiting_on), ('New price declined', 'Admin'))
        self.assertContains(self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk), 'Reassign handyman')
        self.next(self.chloe)
        new, _ = self.approve(self.price(who=self.chloe))
        self.assertEqual(new.status, 'paid')

    def test_or_he_cancels_for_a_full_refund(self):
        self.take_over()
        new_price.decline(self.price(labour='3000'), self.customer)
        self.assertEqual(self.cancel().refund_total, D('1650'))            # the fee too: no visit is booked

    def test_changes_can_be_asked_first(self):
        self.take_over()
        quotation = self.price(labour='3000')
        self.answer(quotation, revision='1', note='Too high')
        quotation.refresh_from_db()
        self.assertEqual(quotation.status, 'revision_requested')

    def test_an_unpaid_first_price_is_declined_as_before(self):
        quotation = self.price(who=self.anna)
        self.answer(quotation, decline='1')
        self.refresh()
        self.assertEqual(self.offer.status, 'released')       # spec 11.5: the customer chooses another handyman

    def test_the_new_price_waits_for_the_materials_to_be_confirmed_again(self):
        self.first, self.old = self.paid()
        self.next(self.bruno, reason='no_show')
        self.assertIsNone(self.sr.materials_confirmed_at)
        quotation = submit_service_quotation(
            self.bruno, self.sr, work_to_do='Replace the leaking kitchen tap and test it', parts_or_areas='Kitchen sink',
            labour_amount='1000', materials=[{'description': 'Mixer tap', 'quantity': 1, 'unit_price': '500'}])
        self.assertEqual(quotation.status, 'held')
        self.page(self.admin, 'payments:quotation_confirm_provider', quotation.pk, post={'provider': 'handyman'})
        self.page(self.admin, 'payments:quotation_check', quotation.pk, post={'action': 'approve'})
        quotation.refresh_from_db()
        self.assertEqual(quotation.status, 'sent')
        new, _ = self.approve(quotation)
        self.assertEqual(new.status, 'paid')


class ReportedTransfers(NewPriceBase):
    def test_checked_before_the_job_goes_to_somebody_else(self):
        _, invoice = self.accept_quote()
        self.report(invoice, '1650')
        page = self.page(self.admin, 'bookings:admin_reassign', self.sr.pk)
        self.assertContains(page, 'Check the transfer')
        self.assertContains(page, reverse('payments:invoice_record_payment', args=[invoice.pk]))
        with self.assertRaisesMessage(ValidationError, 'not checked yet'):
            self.reassign(reason='no_show')

    def test_a_report_that_never_arrived_on_a_part_paid_invoice(self):
        _, invoice = self.accept_quote()
        self.pay(invoice, D('400'))
        report = self.report(invoice, '1250')
        self.assertContains(self.page(self.admin, 'payments:invoice_record_payment', invoice.pk), 'It did not arrive')
        self.assertEqual(self.page(self.customer, 'payments:reported_transfer_close', report.pk, post={}).status_code, 403)
        self.page(self.admin, 'payments:reported_transfer_close', report.pk, post={})
        report.refresh_from_db()
        self.assertEqual((report.status, invoice.confirmed_total), ('closed', D('400')))
        self.told(self.customer, 'did not arrive')
        self.reassign(reason='no_show')

    def test_paid_without_an_invoice_cannot_move(self):
        from payments.models import Payment
        quote = self.quote()
        Quotation.objects.filter(pk=quote.pk).update(status='accepted')
        quote.refresh_from_db()
        Payment.objects.create(quotation=quote, amount=quote.total_amount, date_received=timezone.localdate(),
                               method='bank_transfer', recorded_by=self.admin)
        with self.assertRaisesMessage(ValidationError, 'before invoices existed'):
            self.reassign(reason='no_show')


class ThePages(NewPriceBase):
    def test_the_customer_sees_the_difference_and_approves(self):
        self.take_over(bought='300')
        self.assertContains(self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk), 'He sends you his own price next')
        quotation = self.price(labour='1600', price='200')
        self.assertContains(self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk), 'Review the new price')
        page = self.page(self.customer, 'payments:quotation_detail', quotation.pk)
        for text in ('Approve new price', 'You already paid', 'MUR 1,650.00', 'materials already bought', 'MUR 300.00',
                     'MUR 1,350.00', 'You still pay', 'MUR 690.00'):
            self.assertContains(page, text)
        done = self.answer(quotation, accept='1', seen=page.context['price_key'])
        self.assertContains(done, 'Pay the difference of MUR 690.00')
        new = Invoice.objects.get(status='issued')
        invoice = self.page(self.customer, 'payments:invoice_detail', new.pk)
        self.assertContains(invoice, 'Counts towards this invoice')
        self.assertContains(invoice, 'Send transfer details')
        old = self.page(self.customer, 'payments:invoice_detail', self.old.pk)
        self.assertContains(old, f'invoice {new.number}')
        self.assertNotContains(old, 'Send transfer details')
        self.assertContains(self.page(self.customer, 'payments:my_invoices'), f'Replaced by {new.number}')
        self.assertContains(self.page(self.customer, 'payments:quotation_detail', self.first.pk), 'This price is no longer used')
        self.assertContains(self.page(self.admin, 'payments:invoice_list'), f'Replaced by {new.number}')
        self.assertEqual(self.page(self.admin, 'accounts_admin:payment_status', self.sr.pk).status_code, 200)
        self.told(self.bruno, 'approved your quotation')

    def test_the_new_handyman_sees_the_first_price(self):
        self.take_over(bought='300')
        page = self.page(self.bruno, 'payments:estimate_submit', self.sr.pk)
        self.assertContains(page, 'Set your own price')
        self.assertContains(page, 'add only what is still missing')
        self.assertNotContains(self.page(self.anna, 'dashboard:job_requests'), 'Withdraw')

    def test_nothing_is_due_while_the_price_is_open(self):
        self.first, self.old = self.accept_quote()
        self.pay(self.old, D('400'))
        self.withdraw()
        Invoice.objects.update(due_date=timezone.localdate() - timedelta(days=1))
        self.old.refresh_from_db()
        self.assertEqual((self.old.on_pause, self.old.is_overdue, self.old.status_label), (True, False, 'Waiting for the new price'))
        self.assertEqual(remind_overdue(), [])
        page = self.page(self.customer, 'payments:invoice_detail', self.old.pk)
        self.assertContains(page, 'Nothing to pay now')
        self.assertNotContains(page, 'Send transfer details')
        self.pay(self.old, D('1250'), 'TRF-9')                             # he paid the rest anyway: it is not lost
        self.next(self.bruno)
        self.assertEqual(new_price.position(self.price()).credit, D('1650'))

    def test_money_is_counted_once(self):
        self.take_over()
        self.approve(self.price(labour='800', price='200'))
        rows = customer_payment_rows(self.customer, include_refunds=True)
        self.assertEqual([(r.kind, r.amount) for r in rows if r.kind == 'transfer'], [('transfer', D('1650'))])
        report = self.page(self.admin, 'reports:payments_received')
        self.assertEqual((report.context['received'], report.context['payment_count']), (D('1650'), 1))
        self.assertEqual(InvoicePayment.objects.count(), 2)
        texts = [e['text'] for e in timeline_of(self.sr)]
        moved = next(i for i, t in enumerate(texts) if 'already paid moved to' in t)
        self.assertLess(next(i for i, t in enumerate(texts) if t.startswith('Anna replaced')), moved)
        self.assertIn('Accepted by Anna', texts)
        self.assertContains(self.page(self.admin, 'payments:invoice_list'), 'what was paid counts towards')

    def test_a_visit_is_paid_for_once(self):
        """The first handyman inspected the job already: the next one quotes without a second visit."""
        self.inspection(days=-1, status='completed')
        self.next(self.bruno, reason='unavailable')
        with self.assertRaisesMessage(ValidationError, 'already took place'):
            services.request_inspection(self.sr, self.bruno, 'See the pipe')
        self.assertNotContains(self.page(self.bruno, 'dashboard:job_requests'), 'Request inspection')

    def test_an_inspection_for_the_next_handyman_can_be_answered(self):
        self.take_over()
        ask = services.request_inspection(self.sr, self.bruno, 'See the pipe')
        services.answer_inspection(ask, self.customer, True)               # was refused: a cancelled quotation existed
        ask.refresh_from_db()
        self.assertEqual(ask.status, InspectionRequest.ACCEPTED)

    def test_a_price_the_admin_cancelled_does_not_block_the_next_one(self):
        first, invoice = self.accept_quote()
        first.cancel(self.admin)
        new, money = new_price.approve(self.price(labour='2000', who=self.anna), self.customer)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, new.total_amount, money.paid), ('cancelled', D('2800'), 0))
