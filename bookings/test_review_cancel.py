"""Review of 23 Dec, point 3: the inspection fee follows Visit Done, a cancellation rechecks everything under locks,
the preview notices any change, the stage tells a refund due from money kept or still to decide, the job page offers
a cancellation ticket, and the preview says "To be refunded"."""
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from jobs.models import TimeLog
from payments.models import Invoice, InvoicePayment, Refund

from . import cancellation, stages
from .cancellation import PlanChanged, cancel_plan
from .test_cancellation import Base


class InspectionFeeTests(Base):
    def fee(self):
        fee = Invoice.issue_inspection(self.admin, self.sr, timezone.localdate(), 'Look first')
        self.pay(fee)
        return fee

    def test_a_past_visit_nobody_marked_done_goes_to_the_admin(self):
        fee = self.fee()
        visit = self.inspection(days=-1)                                 # confirmed, its time has passed
        plan = cancel_plan(self.sr)
        self.assertEqual((plan.refunds, plan.kept), ([], []))
        self.assertIn('not marked as done', plan.to_check[0][0])
        self.cancel()
        visit.refresh_from_db()
        self.assertEqual(visit.status, 'confirmed')                      # still open: it can be marked done later
        self.assertFalse(Refund.objects.exists())
        stage = stages.stage_of(self.sr)
        self.assertEqual((stage.money, stage.waiting_on), ('decide', 'Admin'))
        self.assertIn(f'MUR {fee.total_amount:,.2f}', stage.note)

    def test_marked_done_the_fee_is_kept(self):
        fee = self.fee()
        self.inspection(days=-1, status='completed')
        self.cancel()
        stage = stages.stage_of(self.sr)
        self.assertEqual((stage.money, stage.waiting_on, stage.short), ('kept', 'Nobody', 'Cancelled'))
        self.assertIn('inspection fee kept', stage.note)
        self.assertEqual(cancellation.inspection_visit(self.sr).status, 'completed')

    def test_a_visit_still_to_come_is_refunded(self):
        fee = self.fee()
        self.inspection(days=2)
        self.cancel()
        self.assertEqual(Refund.objects.get().invoice, fee)
        stage = stages.stage_of(self.sr)
        self.assertEqual((stage.money, stage.short), ('refund', 'Cancelled · refund due'))
        self.assertIn('To be refunded', stage.note)


class RecheckTests(Base):
    def test_a_clock_in_after_the_preview_blocks_the_cancellation(self):
        self.paid()
        job = self.book()
        key = cancel_plan(self.sr).key
        TimeLog.objects.create(job=job, arrived_at=timezone.now())       # the handyman arrives meanwhile
        with self.assertRaisesMessage(ValidationError, 'Work has already started'):
            self.cancel(seen=key)
        self.assertFalse(Refund.objects.exists())
        job.refresh_from_db()
        self.assertNotEqual(job.status, 'cancelled')

    def test_a_refund_recorded_after_the_preview_is_not_made_twice(self):
        _, invoice = self.paid()
        key = cancel_plan(self.sr).key
        invoice.record_refund(self.admin, amount=invoice.total_amount, kind=Refund.REFUND, reason=Refund.OTHER)
        with self.assertRaises(PlanChanged):
            self.cancel(seen=key)
        self.assertEqual(Refund.objects.count(), 1)
        plan = self.cancel(seen=cancel_plan(self.sr).key)
        self.assertEqual((plan.refunds, Refund.objects.count()), ([], 1))

    def test_any_change_to_a_payment_or_refund_changes_the_key(self):
        _, invoice = self.paid()
        first = cancel_plan(self.sr).key
        self.assertEqual(first, cancel_plan(self.sr).key)                 # nothing changed
        refund = Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.OTHER, amount=1,
                                       status=Refund.CANCELLED)          # same totals, but a new record
        second = cancel_plan(self.sr).key
        self.assertNotEqual(first, second)
        Refund.objects.filter(pk=refund.pk).update(amount=2)
        self.assertNotEqual(second, cancel_plan(self.sr).key)
        InvoicePayment.objects.filter(invoice=invoice).update(reference='OTHER')
        self.assertEqual(len({first, second, cancel_plan(self.sr).key}), 3)

    def test_withdrawing_after_a_clock_in_is_refused(self):
        self.paid()
        job = self.book()
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        with self.assertRaises(ValidationError):
            self.withdraw()


class PageTests(Base):
    def test_to_be_refunded(self):
        self.paid()
        page = self.page(self.customer, 'bookings:cancel_request', self.sr.pk)
        self.assertContains(page, 'To be refunded')
        self.assertContains(page, 'to be refunded</strong>')
        self.assertNotContains(page, 'You get back')
        self.assertContains(self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk), 'to be refunded to the customer')

    def test_after_work_started_the_customer_gets_a_cancellation_ticket(self):
        self.paid()
        job = self.book()
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        ticket = f"{reverse('helpdesk:new')}?category=cancellation&amp;job={job.pk}"
        self.assertContains(self.page(self.customer, 'jobs:detail', job.pk), ticket)
        request_page = self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk)
        self.assertContains(request_page, ticket)
        new = self.client.get(ticket.replace('&amp;', '&'))
        self.assertEqual((new.context['form'].initial['category'], new.context['form'].initial['job']), ('cancellation', job.pk))
        self.assertTemplateUsed(new, 'helpdesk/new.html')
