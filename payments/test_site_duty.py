from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.urls import reverse

from jobs.models import Job

from .completion import JobCompletion
from .models import Invoice, MaterialReceipt, Quotation, Refund
from .quotations import (
    answer_higher_cost,
    final_waiting_for,
    send_final_if_ready,
)
from .test_higher_material_cost import HigherCostBase
from .test_final_material_quotation import image


class SiteDutyTests(HigherCostBase):

    def setUp(self):
        super().setUp()

        self.invoice = Invoice.issue_job_if_ready(self.req)

        if self.invoice is None:
            self.invoice = Invoice.objects.get(
                request=self.req,
                invoice_type=Invoice.JOB,
            )

        self.pay(self.invoice)
        self.q.refresh_from_db()
        self.purchase.refresh_from_db()

        self.job = Job.objects.create(
            service_request=self.req,
            customer=self.customer,
            handyman=self.handyman,
            service_name='Repair leaking tap',
            description='Repair and test the tap',
            address='Test address',
            status=Job.IN_PROGRESS,
        )

    def send_on_site(self):
        self.purchase.refresh_from_db()

        return self.send(
            materials=[
                {
                    'description': 'Additional connector',
                    'quantity': '1',
                    'unit_price': '100',
                },
            ],
            reason='An additional connector is required.',
            report='The existing connector is damaged.',
            photos=[image()],
        )

    def complete_work(self):
        self.job.status = Job.COMPLETED
        self.job.completed_at = timezone.now()

        self.job.save(update_fields=[
            'status',
            'completed_at',
        ])

        return JobCompletion.start(self.job)

    def test_additional_request_requires_evidence(self):
        with self.assertRaises(ValidationError):
            self.send(
                materials=[
                    {
                        'description': 'Connector',
                        'quantity': '1',
                        'unit_price': '100',
                    },
                ],
            )

    def test_additional_request_places_job_on_hold(self):
        extra = self.send_on_site()

        self.job.refresh_from_db()

        self.assertTrue(extra.on_site)
        self.assertEqual(extra.extra_for_id, self.q.pk)
        self.assertEqual(extra.total_amount, Decimal('100'))
        self.assertEqual(extra.on_site_evidence.count(), 1)
        self.assertEqual(self.job.status, Job.ON_HOLD)

        self.assertIn(
            self.job.waiting_on,
            ['quotation_review', 'customer_decision'],
        )

    def test_second_request_is_blocked_while_on_hold(self):
        self.send_on_site()

        with self.assertRaises(ValidationError):
            self.send_on_site()

    def test_final_quotation_waits_for_customer_confirmation(self):
        receipt = self.upload('800')
        receipt.approve(self.admin)

        completion = self.complete_work()

        self.purchase.refresh_from_db()
        self.purchase.receipts_done_at = timezone.now()
        self.purchase.save(update_fields=['receipts_done_at'])

        self.assertTrue(final_waiting_for(self.purchase))
        self.assertIsNone(send_final_if_ready(self.purchase))

        completion.confirm(self.customer)

        self.purchase.refresh_from_db()

        final = send_final_if_ready(self.purchase)

        self.assertIsNotNone(final)
        self.assertEqual(final.total_amount, Decimal('800'))
        self.assertEqual(final.quotation_type, Quotation.FINAL)

    def test_no_material_expenditure_generates_refund(self):
        completion = self.complete_work()

        self.purchase.refresh_from_db()
        self.purchase.no_materials_purchased = True
        self.purchase.receipts_done_at = timezone.now()

        self.purchase.save(update_fields=[
            'no_materials_purchased',
            'receipts_done_at',
        ])

        self.assertIsNone(send_final_if_ready(self.purchase))

        completion.confirm(self.customer)
        completion.review(self.admin)

        final = Quotation.objects.get(
            based_on=self.q,
            quotation_type=Quotation.FINAL,
        )

        self.assertEqual(final.total_amount, Decimal('0'))
        self.assertEqual(final.materials_amount, Decimal('0'))

        refund = Refund.objects.get(
            invoice=self.invoice,
            reason=Refund.UNUSED_MATERIALS,
        )

        self.assertEqual(refund.amount, Decimal('900'))
        self.assertEqual(refund.status, Refund.PENDING)

    def customer_ready_extra(self):
        from .quotations import approve_held

        extra = self.send_on_site()

        if extra.status == Quotation.HELD:
            approve_held(self.admin, extra)

        extra.refresh_from_db()
        return extra

    def test_approved_extra_payment_releases_hold(self):
        extra = self.customer_ready_extra()

        answer_higher_cost(
            self.customer,
            extra,
            'accept',
        )

        self.job.refresh_from_db()

        self.assertEqual(self.job.status, Job.ON_HOLD)
        self.assertEqual(
            self.job.waiting_on,
            'additional_payment',
        )

        invoice = Invoice.objects.get(
            material_quotation=extra,
            invoice_type=Invoice.ADDITIONAL,
        )

        self.assertEqual(
            invoice.total_amount,
            Decimal('100'),
        )

        self.pay(invoice)

        self.job.refresh_from_db()

        self.assertEqual(self.job.status, Job.IN_PROGRESS)
        self.assertEqual(self.job.hold_reason, '')
        self.assertEqual(self.job.waiting_on, '')

    def test_customer_supplies_additional_materials(self):
        from .quotations import confirm_customer_materials

        extra = self.customer_ready_extra()

        answer_higher_cost(
            self.customer,
            extra,
            'self_supply',
            photos=[image()],
        )

        self.job.refresh_from_db()
        extra.refresh_from_db()

        self.assertEqual(self.job.status, Job.ON_HOLD)
        self.assertEqual(
            self.job.waiting_on,
            'material_confirmation',
        )

        self.assertFalse(
            Invoice.objects.filter(
                material_quotation=extra,
                invoice_type=Invoice.ADDITIONAL,
            ).exists()
        )

        confirm_customer_materials(self.handyman, extra)

        self.job.refresh_from_db()
        extra.refresh_from_db()

        self.assertEqual(self.job.status, Job.IN_PROGRESS)
        self.assertIsNotNone(extra.materials_confirmed_at)

    def test_declined_extra_requires_admin_resolution(self):
        from .quotations import resolve_declined_materials

        extra = self.customer_ready_extra()

        answer_higher_cost(
            self.customer,
            extra,
            'decline',
            note='Proceed without the additional connector.',
        )

        self.job.refresh_from_db()

        self.assertEqual(self.job.status, Job.ON_HOLD)
        self.assertEqual(
            self.job.waiting_on,
            'admin_decision',
        )

        resolve_declined_materials(
            self.admin,
            self.job,
            'Proceed with the reduced scope of work.',
        )

        self.job.refresh_from_db()
        extra.refresh_from_db()

        self.assertEqual(self.job.status, Job.IN_PROGRESS)
        self.assertIsNotNone(extra.hold_resolved_at)
        self.assertEqual(extra.hold_resolved_by, self.admin)
    def test_held_extra_can_be_approved_by_admin_from_service_page(self):
        from unittest.mock import patch
        from django.urls import reverse
        with patch('payments.quotations.check_quotation', return_value=['Report too short']):
            extra = self.send_on_site()
        self.assertEqual(extra.status, Quotation.HELD)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('payments:quotation_detail_admin', args=[self.q.pk]))
        self.assertContains(page, reverse('payments:quotation_check', args=[extra.pk]))
        self.assertContains(page, 'Report too short')
        self.assertContains(page, 'Return to Handyman')
        self.client.post(reverse('payments:quotation_check', args=[extra.pk]), {'action': 'approve'})
        extra.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(extra.status, Quotation.SENT)
        self.assertEqual(self.job.waiting_on, 'customer_decision')

    def test_held_extra_can_be_returned_by_admin(self):
        from unittest.mock import patch
        from django.urls import reverse
        with patch('payments.quotations.check_quotation', return_value=['Report too short']):
            extra = self.send_on_site()
        self.client.force_login(self.admin)
        self.client.post(reverse('payments:quotation_check', args=[extra.pk]),
                         {'action': 'return', 'note': 'Please expand the report.'})
        extra.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(extra.status, Quotation.RETURNED)
        self.assertEqual(self.job.waiting_on, 'quotation_correction')

    def test_cancelled_extra_quotation_hold_can_be_resolved(self):
        from .quotations import resolve_declined_materials
        extra = self.customer_ready_extra()
        extra.cancel(self.admin)
        self.job.refresh_from_db()
        self.assertEqual(self.job.waiting_on, 'admin_decision')
        resolve_declined_materials(self.admin, self.job, 'Proceed without the connector.')
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.IN_PROGRESS)

    def test_cancelled_extra_invoice_restores_budget_and_releases_hold(self):
        from .quotations import resolve_declined_materials
        extra = self.customer_ready_extra()
        answer_higher_cost(self.customer, extra, 'accept')
        invoice = Invoice.objects.get(material_quotation=extra, invoice_type=Invoice.ADDITIONAL)
        invoice.cancel(self.admin)
        self.job.refresh_from_db()
        extra.refresh_from_db()
        self.assertEqual(extra.status, Quotation.CANCELLED)
        self.assertEqual(self.job.waiting_on, 'admin_decision')
        resolve_declined_materials(self.admin, self.job, 'Proceed without the connector.')
        self.purchase.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.IN_PROGRESS)
        self.assertEqual(self.purchase.estimated_cost, Decimal('900'))
        self.assertNotIn('Additional connector', self.purchase.items)

    def test_paid_extra_reopens_receipt_uploads(self):
        receipt = self.upload('900')
        receipt.approve(self.admin)
        self.purchase.receipts_done_at = timezone.now()
        self.purchase.save(update_fields=['receipts_done_at'])
        self.assertIsNone(send_final_if_ready(self.purchase))
        extra = self.customer_ready_extra()
        answer_higher_cost(self.customer, extra, 'accept')
        invoice = Invoice.objects.get(material_quotation=extra, invoice_type=Invoice.ADDITIONAL)
        self.pay(invoice)
        self.purchase.refresh_from_db()
        self.assertIsNone(self.purchase.receipts_done_at)
        self.assertEqual(self.purchase.upload_issue, '')
        self.upload('100')
        self.assertEqual(self.purchase.receipts.count(), 2)

    def test_receipt_rejected_before_completion_can_be_replaced_after(self):
        receipt = self.upload('800')
        receipt.reject(self.admin, 'Please upload a clearer receipt.')
        completion = self.complete_work()
        completion.confirm(self.customer)
        self.purchase.receipts_done_at = timezone.now()
        self.purchase.save(update_fields=['receipts_done_at'])
        self.assertEqual(self.purchase.replacements_needed, 1)
        self.assertIsNone(send_final_if_ready(self.purchase))
        replacement = self.upload('800')
        self.assertEqual(self.purchase.replacements_needed, 0)
        self.assertTrue(self.purchase.upload_issue)
        replacement.approve(self.admin)
        self.assertEqual(send_final_if_ready(self.purchase).total_amount, Decimal('800'))

    def test_duplicate_receipt_can_be_closed_without_replacement(self):
        valid = self.upload('800')
        duplicate = self.upload('800')
        valid.approve(self.admin)
        duplicate.reject(self.admin, 'Duplicate of the valid receipt.')
        completion = self.complete_work()
        completion.confirm(self.customer)
        self.purchase.receipts_done_at = timezone.now()
        self.purchase.save(update_fields=['receipts_done_at'])
        self.assertEqual(self.purchase.replacements_needed, 1)
        with self.assertRaises(ValidationError):
            completion.review(self.admin)
        with self.assertRaises(ValidationError):
            duplicate.close_without_replacement(self.handyman, 'Duplicate')
        with self.assertRaises(ValidationError):
            duplicate.close_without_replacement(self.admin, '  ')
        with self.assertRaises(ValidationError):
            valid.close_without_replacement(self.admin, 'Not rejected')

        self.client.force_login(self.admin)
        page = self.client.get(reverse('accounts_admin:payment_status', args=[self.req.pk]))
        self.assertContains(page, 'No replacement needed')
        response = self.client.post(reverse('payments:receipt_action', args=[duplicate.pk]), {
            'action': 'close_rejected', 'note': 'Confirmed duplicate of the approved receipt.',
        })
        self.assertEqual(response.status_code, 302)
        duplicate.refresh_from_db()
        self.assertEqual(duplicate.status, MaterialReceipt.REJECTED)
        self.assertFalse(duplicate.replacement_required)
        self.assertIn('Confirmed duplicate', duplicate.admin_note)
        self.assertIn('Duplicate of the valid receipt.', duplicate.admin_note)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.replacements_needed, 0)
        completion.review(self.admin)
        self.assertTrue(completion.is_reviewed)
        final = Quotation.objects.get(based_on=self.q, quotation_type=Quotation.FINAL)
        self.assertEqual(final.materials_amount, Decimal('800'))
        self.assertEqual(final.total_amount, Decimal('800'))
        refund = Refund.objects.get(invoice=self.invoice, reason=Refund.UNUSED_MATERIALS)
        self.assertEqual(refund.amount, Decimal('100'))

    def test_only_rejected_receipt_cannot_be_closed_without_replacement(self):
        receipt = self.upload('800')
        receipt.reject(self.admin, 'Please upload a clearer receipt.')
        completion = self.complete_work()
        completion.confirm(self.customer)
        self.purchase.receipts_done_at = timezone.now()
        self.purchase.save(update_fields=['receipts_done_at'])

        self.client.force_login(self.admin)
        page = self.client.get(reverse('accounts_admin:payment_status', args=[self.req.pk]))
        self.assertNotContains(page, '>No replacement needed</button>')
        with self.assertRaisesMessage(ValidationError, 'At least one approved receipt'):
            receipt.close_without_replacement(self.admin, 'No replacement.')
        # A crafted POST must be rejected as well as hiding the button.
        self.client.post(reverse('payments:receipt_action', args=[receipt.pk]), {
            'action': 'close_rejected', 'note': 'No replacement.',
        })
        receipt.refresh_from_db()
        self.assertTrue(receipt.replacement_required)
        self.assertEqual(receipt.admin_note, 'Please upload a clearer receipt.')
        self.assertEqual(self.purchase.replacements_needed, 1)
        self.assertEqual(self.purchase.upload_issue, '')

        replacement = self.upload('800')
        replacement.approve(self.admin)
        self.assertEqual(self.purchase.replacements_needed, 0)
        completion.review(self.admin)
        self.assertTrue(completion.is_reviewed)
        self.assertEqual(Quotation.objects.get(
            based_on=self.q, quotation_type=Quotation.FINAL,
        ).materials_amount, Decimal('800'))

    def test_only_outstanding_rejection_can_be_closed(self):
        approved = self.upload('400')
        first = self.upload('400')
        second = self.upload('400')
        approved.approve(self.admin)
        first.reject(self.admin, 'Please replace this receipt.')
        second.reject(self.admin, 'Duplicate receipt.')
        completion = self.complete_work()
        completion.confirm(self.customer)
        self.purchase.receipts_done_at = timezone.now()
        self.purchase.save(update_fields=['receipts_done_at'])

        # An upload replaces the oldest outstanding rejection, not every one.
        replacement = self.upload('400')
        self.assertEqual(self.purchase.unreplaced_receipt_ids, {second.pk})
        self.assertEqual(self.purchase.replacements_needed, 1)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('accounts_admin:payment_status', args=[self.req.pk]))
        self.assertContains(page, '>No replacement needed</button>', count=1)
        self.assertContains(page, 'data-open="modal-close-rejected" data-receipt="' +
                            reverse('payments:receipt_action', args=[second.pk]) + '"')
        with self.assertRaisesMessage(ValidationError, 'already been replaced'):
            first.close_without_replacement(self.admin, 'No replacement needed.')
        self.client.post(reverse('payments:receipt_action', args=[first.pk]), {
            'action': 'close_rejected', 'note': 'No replacement.',
        })
        first.refresh_from_db()
        self.assertTrue(first.replacement_required)
        self.assertEqual(self.purchase.unreplaced_receipt_ids, {second.pk})

        second.close_without_replacement(self.admin, 'Confirmed duplicate.')
        self.assertEqual(self.purchase.replacements_needed, 0)
        self.assertIsNone(send_final_if_ready(self.purchase))
        replacement.approve(self.admin)
        completion.review(self.admin)
        self.assertTrue(completion.is_reviewed)
        self.assertEqual(Quotation.objects.get(
            based_on=self.q, quotation_type=Quotation.FINAL,
        ).materials_amount, Decimal('800'))

    def test_extra_invoice_refund_reduces_payout_ceiling(self):
        from .payouts import ceiling
        extra = self.customer_ready_extra()
        answer_higher_cost(self.customer, extra, 'accept')
        invoice = Invoice.objects.get(material_quotation=extra, invoice_type=Invoice.ADDITIONAL)
        self.pay(invoice)
        Refund.objects.create(invoice=self.invoice, reason=Refund.UNUSED_MATERIALS, amount=Decimal('50'))
        Refund.objects.create(invoice=invoice, reason=Refund.UNUSED_MATERIALS, amount=Decimal('25'))
        self.assertEqual(ceiling(self.invoice), Decimal('1925'))
