from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils import timezone

from jobs.models import Job

from .completion import JobCompletion
from .models import Invoice, Quotation, Refund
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