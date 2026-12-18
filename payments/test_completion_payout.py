"""Completion, review, disputes, payout limits, weekly statements, bank details, cancelling unpaid invoices."""
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from complaints.models import Complaint
from notifications.models import Notification

from .cancellation import cancel_unpaid_invoices
from .completion import JobCompletion, confirm_overdue
from .disputes import held_amount
from .models import Invoice, InvoicePayment, MaterialReceipt, Quotation, Refund
from .payouts import (HandymanPayout, PayoutBatch, amounts_warning, ceiling, cycle_date_for, handyman_earnings,
                      payable_limit, payout_queue)
from .test_payouts import PayoutBase


class CompletionTests(PayoutBase):
    def waiting_job(self):
        job = self.make_job(reviewed=False)
        JobCompletion.objects.create(job=job, deadline=timezone.now() + timedelta(days=3))
        return job

    def test_starting_gives_the_customer_a_deadline_and_a_notice(self):
        job = self.make_job(reviewed=False)
        completion = JobCompletion.start(job)
        self.assertEqual(completion.status, JobCompletion.WAITING)
        self.assertGreater(completion.deadline, timezone.now())
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title__contains='confirm').exists())
        self.assertEqual(JobCompletion.start(job).pk, completion.pk)          # never two records

    def test_deadline_days_is_a_setting(self):
        with override_settings(COMPLETION_CONFIRM_DAYS=7):
            completion = JobCompletion.start(self.make_job(reviewed=False))
        self.assertGreater(completion.deadline, timezone.now() + timedelta(days=6))

    def test_only_the_customer_confirms_or_reports(self):
        completion = JobCompletion.objects.get(job=self.waiting_job())
        for user in (self.handyman, self.admin):
            with self.assertRaises(ValidationError):
                completion.confirm(user)
        completion.confirm(self.customer)
        self.assertEqual(completion.status, JobCompletion.CONFIRMED)
        with self.assertRaises(ValidationError):
            completion.confirm(self.customer)                                 # already answered

    def test_a_problem_needs_a_reason(self):
        completion = JobCompletion.objects.get(job=self.waiting_job())
        with self.assertRaises(ValidationError):
            completion.report_problem(self.customer, '  ')
        completion.report_problem(self.customer, 'The tap still leaks')
        self.assertEqual(completion.status, JobCompletion.PROBLEM)

    def test_silence_confirms_after_the_deadline(self):
        job = self.waiting_job()
        self.assertEqual(confirm_overdue(), [])                              # not due yet
        JobCompletion.objects.filter(job=job).update(deadline=timezone.now() - timedelta(minutes=1))
        out = StringIO()
        call_command('confirm_completed_jobs', stdout=out)
        completion = JobCompletion.objects.get(job=job)
        self.assertEqual((completion.status, completion.auto_confirmed), (JobCompletion.CONFIRMED, True))
        self.assertEqual(confirm_overdue(), [])                              # a second run does nothing

    def test_a_reported_problem_is_not_auto_confirmed(self):
        job = self.waiting_job()
        completion = JobCompletion.objects.get(job=job)
        completion.report_problem(self.customer, 'Not finished')
        JobCompletion.objects.filter(job=job).update(deadline=timezone.now() - timedelta(days=1))
        confirm_overdue()
        completion.refresh_from_db()
        self.assertEqual(completion.status, JobCompletion.PROBLEM)

    def test_review_needs_a_confirmed_job_and_an_admin(self):
        job = self.waiting_job()
        completion = JobCompletion.objects.get(job=job)
        with self.assertRaises(ValidationError):
            completion.review(self.admin)                                    # not confirmed yet
        completion.confirm(self.customer)
        with self.assertRaises(ValidationError):
            completion.review(self.handyman)
        completion.review(self.admin, 'Receipts match')
        self.assertTrue(completion.is_reviewed)
        with self.assertRaises(ValidationError):
            completion.review(self.admin)                                    # only once

    def test_an_old_job_without_a_record_still_needs_review(self):
        job = self.make_job(reviewed=False)
        with self.assertRaises(ValidationError):
            self.pay(job)                                                    # not reviewed
        JobCompletion.review_job(self.admin, job)
        self.assertEqual(self.pay(job).amount, Decimal('8850.00'))

    def test_the_customer_buttons(self):
        job = self.waiting_job()
        self.client.force_login(self.customer)
        self.client.post(reverse('payments:completion_confirm', args=[job.pk]))
        self.assertEqual(JobCompletion.objects.get(job=job).status, JobCompletion.CONFIRMED)
        self.client.force_login(self.other_handyman)
        self.assertEqual(self.client.post(reverse('payments:completion_confirm', args=[job.pk])).status_code, 403)

    def test_report_a_problem_button_goes_to_the_complaint_form(self):
        job = self.waiting_job()
        self.client.force_login(self.customer)
        r = self.client.post(reverse('payments:completion_problem', args=[job.pk]), {'note': 'Leak is back'})
        self.assertEqual(r.status_code, 302)
        self.assertIn(f'job={job.pk}', r['Location'])
        self.assertEqual(JobCompletion.objects.get(job=job).status, JobCompletion.PROBLEM)

    def test_payout_waits_for_the_customer_then_the_review(self):
        job = self.waiting_job()
        with self.assertRaisesMessage(ValidationError, 'customer has until'):
            self.pay(job)
        JobCompletion.objects.get(job=job).confirm(self.customer)
        with self.assertRaisesMessage(ValidationError, 'not reviewed'):
            self.pay(job)
        JobCompletion.objects.get(job=job).review(self.admin)
        self.assertEqual(self.pay(job).status, 'paid')


class PayoutLimitTests(PayoutBase):
    def job_with_fee(self):
        job = self.make_job()
        invoice = Invoice.objects.get(request_id=job.service_request_id, invoice_type=Invoice.JOB)
        Quotation.objects.filter(pk=invoice.labour_quotation_id).update(fee_amount=Decimal('1200.00'))
        return job, invoice

    def test_the_platform_fee_is_never_paid_to_the_handyman(self):
        job, invoice = self.job_with_fee()                      # labour 12000 includes a 1200 fee: 10800 + 900 materials
        self.assertEqual(invoice.labour_without_fee, Decimal('10800.00'))
        self.assertEqual(payable_limit(job), Decimal('11700.00'))
        with self.assertRaises(ValidationError):
            self.pay(job, labour_amount=Decimal('10800.01'), materials_amount=Decimal('900.00'))
        self.assertEqual(self.pay(job, labour_amount=Decimal('10800.00'), materials_amount=Decimal('900.00')).amount,
                         Decimal('11700.00'))

    def test_the_form_shows_the_limit(self):
        job, _ = self.job_with_fee()
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('payments:payout_record', args=[job.pk])), 'at most MUR 11700.00')

    def test_cash_is_not_a_method(self):
        with self.assertRaises(ValidationError):
            self.pay(self.make_job(), method='cash')


class DisputeTests(PayoutBase):
    def complaint(self, job, amount=None):
        return Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=job, subject='Leak',
                                        description='Still leaking', disputed_amount=amount)

    def resolve(self, complaint, **data):
        self.admin.is_staff = True            # the complaints pages and the admin notifications want a staff administrator
        self.admin.save()
        self.client.force_login(self.admin)
        post = {'status': 'resolved', 'outcome': 'Decided', **data}
        return self.client.post(reverse('complaints:resolution', args=[complaint.pk]), post)

    def test_only_the_disputed_amount_is_held(self):
        job = self.make_job()                                           # most payable 12900
        self.complaint(job, Decimal('2000.00'))
        self.assertEqual(held_amount(job), Decimal('2000.00'))
        self.assertEqual(payable_limit(job), Decimal('10900.00'))
        with self.assertRaises(ValidationError):
            self.pay(job, labour_amount=Decimal('12000.00'), materials_amount=Decimal('900.00'))
        self.pay(job, labour_amount=Decimal('10000.00'), materials_amount=Decimal('900.00'))   # the rest is paid

    def test_an_open_complaint_without_an_amount_blocks_the_payout(self):
        job = self.make_job()
        self.complaint(job)
        with self.assertRaisesMessage(ValidationError, 'no disputed amount'):
            self.pay(job)

    def test_rework_keeps_the_case_open_and_the_amount_held(self):
        job = self.make_job()
        c = self.complaint(job, Decimal('1500.00'))
        self.resolve(c, outcome_type='rework')
        c.refresh_from_db()
        self.assertEqual((c.status, c.outcome_type), ('in_progress', 'rework'))
        self.assertEqual(held_amount(job), Decimal('1500.00'))

    def test_refund_outcome_creates_a_dispute_refund_and_releases_the_rest(self):
        job = self.make_job()
        c = self.complaint(job, Decimal('2000.00'))
        r = self.resolve(c, outcome_type='refund', disputed_amount='2000.00', refunded_amount='800.00')
        self.assertEqual(r.status_code, 302)
        c.refresh_from_db()
        self.assertEqual((c.status, c.refunded_amount, c.released_amount), ('resolved', Decimal('800.00'), Decimal('1200.00')))
        refund = Refund.objects.get()
        self.assertEqual((refund.reason, refund.amount), (Refund.DISPUTE, Decimal('800.00')))
        self.assertEqual(held_amount(job), Decimal('0.00'))
        self.assertEqual(payable_limit(job), Decimal('12100.00'))           # 12900 - the 800 refunded

    def test_rejected_outcome_releases_everything(self):
        job = self.make_job()
        c = self.complaint(job, Decimal('2000.00'))
        self.resolve(c, outcome_type='rejected')
        c.refresh_from_db()
        self.assertEqual(c.released_amount, Decimal('2000.00'))
        self.assertFalse(Refund.objects.exists())
        self.assertEqual(payable_limit(job), Decimal('12900.00'))

    def test_a_refund_cannot_be_more_than_the_disputed_amount(self):
        job = self.make_job()
        c = self.complaint(job, Decimal('500.00'))
        self.resolve(c, outcome_type='refund', refunded_amount='900.00')
        c.refresh_from_db()
        self.assertEqual(c.status, 'pending')
        self.assertFalse(Refund.objects.exists())

    def test_resolving_a_problem_lets_the_job_go_on(self):
        job = self.make_job(reviewed=False)
        completion = JobCompletion.objects.create(job=job, deadline=timezone.now() + timedelta(days=3))
        completion.report_problem(self.customer, 'Leak')
        c = self.complaint(job, Decimal('0'))
        self.resolve(c, outcome_type='rejected')
        completion.refresh_from_db()
        self.assertEqual(completion.status, JobCompletion.CONFIRMED)


class StatementTests(PayoutBase):
    def test_one_statement_per_handyman_and_cycle(self):
        a, b = self.pay(self.make_job()), self.pay(self.make_job())
        self.assertEqual(a.batch_id, b.batch_id)
        self.assertRegex(a.batch.number, r'^PST-\d{4}-0001$')
        self.assertEqual(a.batch.total, Decimal('17700.00'))
        self.assertEqual((a.batch.labour_total, a.batch.materials_total), (Decimal('16000.00'), Decimal('1700.00')))
        self.assertEqual(cycle_date_for(timezone.localdate()).weekday(), 4)       # Friday by default

    def test_payout_day_is_a_setting(self):
        with override_settings(PAYOUT_WEEKDAY=1):
            self.assertEqual(cycle_date_for(timezone.localdate()).weekday(), 1)

    def test_a_line_cannot_be_paid_twice(self):
        job = self.make_job()
        self.pay(job)
        with self.assertRaises(ValidationError):
            self.pay(job)
        self.assertEqual(HandymanPayout.objects.filter(job=job).count(), 1)

    def test_the_handyman_confirms_the_whole_statement(self):
        a = self.pay(self.make_job())
        self.pay(self.make_job())
        self.client.force_login(self.other_handyman)
        self.assertEqual(self.client.post(reverse('payments:batch_confirm', args=[a.batch_id])).status_code, 404)
        self.client.force_login(self.handyman)
        self.client.post(reverse('payments:batch_confirm', args=[a.batch_id]))
        self.assertEqual(set(HandymanPayout.objects.values_list('status', flat=True)), {'confirmed'})
        self.assertTrue(a.batch.is_confirmed)

    @override_settings(PAYOUT_CUTOFF_DAYS=0)          # so the result does not depend on the weekday the test runs on
    def test_admin_pays_a_whole_cycle_at_once(self):
        self.make_job(), self.make_job()
        self.client.force_login(self.admin)
        r = self.client.post(reverse('payments:payout_cycle_pay'), {
            'handyman': self.handyman.pk, 'date_paid': timezone.localdate().isoformat(), 'reference': 'BANK-9'})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(HandymanPayout.objects.count(), 2)
        self.assertEqual(PayoutBatch.objects.count(), 1)

    @override_settings(PAYOUT_CUTOFF_DAYS=0)
    def test_jobs_waiting_for_review_are_not_paid_with_the_cycle(self):
        self.make_job(), self.make_job(reviewed=False)
        self.client.force_login(self.admin)
        self.client.post(reverse('payments:payout_cycle_pay'), {
            'handyman': self.handyman.pk, 'date_paid': timezone.localdate().isoformat(), 'reference': 'B'})
        self.assertEqual(HandymanPayout.objects.count(), 1)

    def test_statement_page_shows_lines_and_bank_details(self):
        p = self.pay(self.make_job())
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(reverse('payments:batch_detail', args=[p.batch_id])), 'not provided')
        self.client.post(reverse('payments:bank_details'), {'bank_name': 'MCB', 'account_holder': 'Hand One',
                                                            'account_number': '000123456789'})
        page = self.client.get(reverse('payments:batch_detail', args=[p.batch_id]))
        self.assertContains(page, 'MCB')
        self.assertNotContains(page, '000123456789')                        # only the last digits are shown
        self.assertContains(page, '6789')


class EarningsDisplayTests(PayoutBase):
    def test_held_upcoming_and_reimbursement_figures(self):
        ready = self.make_job()
        held = self.make_job()
        Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=held, subject='x',
                                 description='y', disputed_amount=Decimal('1000.00'))
        e = handyman_earnings(self.handyman)
        self.assertEqual(e['held'], Decimal('1000.00'))
        self.assertEqual(e['upcoming'], Decimal('12900.00') + Decimal('11900.00'))
        self.assertEqual(e['upcoming_reimbursement'], Decimal('1700.00'))
        self.assertIsNotNone(e['next_payout_date'])
        self.pay(ready)
        self.assertEqual(handyman_earnings(self.handyman)['reimbursed_total'], Decimal('850.00'))

    def test_earnings_page_shows_the_new_cards_and_bank_notice(self):
        self.make_job()
        self.client.force_login(self.handyman)
        page = self.client.get(reverse('payments:my_earnings'))
        self.assertContains(page, 'Held (disputed)')
        self.assertContains(page, 'Upcoming payout')
        self.assertContains(page, 'Bank details not provided')

    def test_blocked_jobs_are_listed_with_their_reason(self):
        job = self.make_job(reviewed=False)
        row = [r for r in payout_queue() if r['job'] == job][0]
        self.assertIn('not reviewed', row['problem'])
        self.assertTrue(row['can_review'])
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('payments:payout_list')), 'Review job and expenses')


class CancelUnpaidInvoicesTests(PayoutBase):
    def test_unpaid_invoices_are_cancelled_but_money_is_never_touched(self):
        unpaid = self.make_job(pay_invoice=False)
        invoice = Invoice.objects.get(request_id=unpaid.service_request_id)
        cancelled, kept = cancel_unpaid_invoices(unpaid.service_request)
        invoice.refresh_from_db()
        self.assertEqual((cancelled, kept, invoice.status), ([invoice], [], Invoice.CANCELLED))

        paid = self.make_job()
        paid_invoice = Invoice.objects.get(request_id=paid.service_request_id)
        self.assertEqual(cancel_unpaid_invoices(paid.service_request), ([], []))   # already paid: not awaiting payment
        paid_invoice.refresh_from_db()
        self.assertEqual(paid_invoice.status, Invoice.PAID)

    def test_a_reported_transfer_keeps_the_invoice_and_tells_the_admin(self):
        self.admin.is_staff = True
        self.admin.save()
        job = self.make_job(pay_invoice=False)
        invoice = Invoice.objects.get(request_id=job.service_request_id)
        InvoicePayment.objects.create(invoice=invoice, amount=Decimal('100.00'), date_received=timezone.localdate(),
                                      status=InvoicePayment.PENDING)
        cancelled, kept = cancel_unpaid_invoices(job.service_request)
        self.assertEqual((cancelled, kept), ([], [invoice]))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.ISSUED)
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__contains='Check the money').exists())


class MaterialsInTheLimitTests(PayoutBase):
    """The customer paid 12000 labour + 900 materials. Extra-materials invoices add to what the handyman can get
    back; money refunded for unused materials takes away from it."""

    def job_invoice(self, job):
        return Invoice.objects.get(request_id=job.service_request_id, invoice_type=Invoice.JOB)

    def add_extra_invoice(self, job, amount='250.00', status=Invoice.PAID):
        return Invoice.objects.create(
            request_id=job.service_request_id, invoice_type=Invoice.ADDITIONAL, number='ADD-TEST-0001',
            labour_amount=Decimal('0'), materials_amount=Decimal(amount), total_amount=Decimal(amount),
            due_date=timezone.localdate(), status=status)

    def test_a_paid_higher_material_cost_is_paid_back_to_the_handyman(self):
        job = self.make_job()
        self.add_extra_invoice(job)                                # materials 900 + 250 = 1150
        self.assertEqual(ceiling(self.job_invoice(job)), Decimal('13150.00'))
        self.assertEqual(payable_limit(job), Decimal('13150.00'))
        self.assertEqual(self.pay(job, labour_amount=Decimal('12000.00'), materials_amount=Decimal('1150.00')).amount,
                         Decimal('13150.00'))

    def test_an_unpaid_extra_invoice_does_not_count(self):
        job = self.make_job()
        self.add_extra_invoice(job, status=Invoice.ISSUED)
        self.assertEqual(payable_limit(job), Decimal('12900.00'))


    def test_money_refunded_for_unused_materials_is_not_payable(self):
        job = self.make_job()
        Refund.objects.create(invoice=self.job_invoice(job), reason=Refund.UNUSED_MATERIALS, amount=Decimal('150.00'),
                              status=Refund.COMPLETED)
        self.assertEqual(payable_limit(job), Decimal('12750.00'))
        with self.assertRaises(ValidationError):
            self.pay(job, labour_amount=Decimal('12000.00'), materials_amount=Decimal('900.00'))
        self.pay(job, labour_amount=Decimal('12000.00'), materials_amount=Decimal('750.00'))

    def test_a_cancelled_refund_does_not_reduce_the_limit(self):
        job = self.make_job()
        Refund.objects.create(invoice=self.job_invoice(job), reason=Refund.UNUSED_MATERIALS, amount=Decimal('150.00'),
                              status=Refund.CANCELLED)
        self.assertEqual(payable_limit(job), Decimal('12900.00'))

    def test_earnings_use_the_same_limit(self):
        job = self.make_job()
        self.add_extra_invoice(job)
        Refund.objects.create(invoice=self.job_invoice(job), reason=Refund.UNUSED_MATERIALS, amount=Decimal('150.00'),
                              status=Refund.COMPLETED)
        self.assertEqual(handyman_earnings(self.handyman)['upcoming'], Decimal('13000.00'))   # 12000 + 900 + 250 - 150

    def test_the_cycle_is_not_paid_silently_when_the_amounts_do_not_fit(self):
        job = self.make_job()
        MaterialReceipt.objects.update(amount_spent=Decimal('5000.00'))    # receipts far above what the customer paid for
        self.assertIn('customer paid for only', amounts_warning(job))
        self.assertTrue([r for r in payout_queue() if r['job'] == job][0]['warning'])
        self.client.force_login(self.admin)
        with override_settings(PAYOUT_CUTOFF_DAYS=0):
            r = self.client.post(reverse('payments:payout_cycle_pay'), {
                'handyman': self.handyman.pk, 'date_paid': timezone.localdate().isoformat(), 'reference': 'B'},
                follow=True)
        self.assertEqual(HandymanPayout.objects.count(), 0)               # nothing was paid
        self.assertContains(r, 'Not paid, record these one by one')
        self.assertContains(r, job.reference)
        page = self.client.get(reverse('payments:payout_record', args=[job.pk]))
        self.assertContains(page, 'customer paid for only')                # the single form says it too

    def test_no_warning_when_the_amounts_fit(self):
        self.assertEqual(amounts_warning(self.make_job()), '')


class HandymanLayoutTests(PayoutBase):
    def test_bank_details_and_statement_use_the_handyman_layout(self):
        payout = self.pay(self.make_job())
        self.client.force_login(self.handyman)
        self.assertTemplateUsed(self.client.get(reverse('payments:bank_details')), 'dashboard/handyman_base.html')
        self.assertTemplateUsed(self.client.get(reverse('payments:batch_detail', args=[payout.batch_id])),
                                'dashboard/handyman_base.html')
        self.client.force_login(self.admin)
        self.assertTemplateUsed(self.client.get(reverse('payments:batch_detail', args=[payout.batch_id])),
                                'base_admin.html')

    def test_single_payout_page_uses_the_handyman_layout(self):
        payout = self.pay(self.make_job())
        self.client.force_login(self.handyman)
        self.assertTemplateUsed(self.client.get(reverse('payments:payout_detail', args=[payout.pk])),
                                'dashboard/handyman_base.html')
        self.client.force_login(self.admin)
        self.assertTemplateUsed(self.client.get(reverse('payments:payout_detail', args=[payout.pk])),
                                'base_admin.html')

    def test_the_bank_details_form_saves_and_shows_errors(self):
        self.client.force_login(self.handyman)
        bad = self.client.post(reverse('payments:bank_details'), {'bank_name': 'MCB', 'account_holder': 'H',
                                                                  'account_number': '12'})
        self.assertContains(bad, 'at least 6')
        self.client.post(reverse('payments:bank_details'), {'bank_name': 'MCB', 'account_holder': 'H One',
                                                            'account_number': '000123456789'})
        page = self.client.get(reverse('payments:bank_details'))
        self.assertContains(page, 'MCB')
