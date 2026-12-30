"""Request stages (bookings/stages.py): each stage of the spec, and the edge cases between them."""
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone

from accounts.models import HandymanProfile
from bookings import stages
from bookings.models import Appointment, InspectionRequest, ServiceRequest, ServiceRequestAssignment
from complaints.models import Complaint
from jobs.models import Job, TimeLog
from payments.completion import JobCompletion
from payments.models import Invoice, LabourEstimate, Quotation
from payments.payouts import HandymanPayout
from payments.quotations import (answer_higher_cost, approve_held, confirm_customer_materials, resolve_declined_materials,
                                 return_held)
from payments.test_final_material_quotation import image
from payments import test_site_duty
from payments.test_payouts import PayoutBase

TODAY = timezone.localdate()


class SiteDutyBase(test_site_duty.HigherCostBase):
    """A paid quotation with materials and a job in progress, as in payments/test_site_duty.py."""
    def setUp(self):
        super().setUp()
        self.pay(Invoice.issue_job_if_ready(self.req) or self.req.invoices.get(invoice_type=Invoice.JOB))
        self.purchase.refresh_from_db()
        self.job = Job.objects.create(service_request=self.req, customer=self.customer, handyman=self.handyman,
                                      service_name='Plumbing', description='Leak', address='1 Main St',
                                      status=Job.IN_PROGRESS)

    send_on_site = test_site_duty.SiteDutyTests.send_on_site


class StageBase(PayoutBase):
    def setUp(self):
        super().setUp()
        HandymanProfile.objects.update_or_create(user=self.handyman, defaults={'status': HandymanProfile.STATUS_ACTIVE})

    def stage(self, sr):
        sr.refresh_from_db()
        return stages.stage_of(sr)

    def request(self, status='submitted', answer=None):
        sr = ServiceRequest.objects.create(customer=self.customer, chosen_handyman=self.handyman, status=status,
                                           service_category='Plumbing')
        if answer:
            ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, status=answer,
                                                    responded_at=timezone.now() if answer != 'sent' else None)
        return sr

    def quotation(self, sr, status, kind=Quotation.SERVICE, **extra):
        return Quotation.objects.create(request=sr, quotation_type=kind, work_description='Fix leak',
                                        total_amount=Decimal('1000.00'), labour_amount=Decimal('1000.00'),
                                        created_by=self.handyman, status=status,
                                        sent_at=timezone.now() if status != Quotation.DRAFT else None, **extra)

    def appointment(self, sr, kind=Appointment.TYPE_SERVICE, status=Appointment.STATUS_CONFIRMED, **extra):
        extra.setdefault('appointment_date', TODAY + timedelta(days=3))
        return Appointment.objects.create(service_request=sr, handyman=self.handyman, appointment_type=kind, **extra,
                                          time_slot='morning', status=status,
                                          confirmed_at=timezone.now() if status == Appointment.STATUS_CONFIRMED else None)

    def job(self, sr, status=Job.ASSIGNED):
        return Job.objects.create(service_request=sr, customer=self.customer, handyman=self.handyman,
                                  service_name='Plumbing', description='Leak', address='1 Main St', status=status,
                                  completed_at=timezone.now() if status == Job.COMPLETED else None)

    def paid_request(self):
        """Accepted Service Quotation with its job invoice fully paid."""
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY, clear=True)
        return sr, invoice


class EarlyStageTests(StageBase):
    def test_submitted(self):
        sr = self.request('submitted', 'sent')
        self.assertEqual(self.stage(sr).key, stages.SUBMITTED)
        self.assertEqual(self.stage(sr).waiting_on, 'Handyman')

    def test_submitted_not_sent_yet(self):
        sr = self.request('requested')
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.SUBMITTED, 'Admin'))

    def test_handyman_declined(self):
        self.assertEqual(self.stage(self.request('reviewing', 'rejected')).key, stages.DECLINED)
        self.assertEqual(self.stage(self.request('assigned', 'rejected')).key, stages.DECLINED)

    def test_declined_then_another_handyman_accepts(self):
        sr = self.request('reviewing', 'rejected')
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.other_handyman, status='accepted',
                                                responded_at=timezone.now())
        ServiceRequest.objects.filter(pk=sr.pk).update(status='assigned')
        self.assertEqual(self.stage(sr).key, stages.ASSIGNED)

    def test_assigned(self):
        stage = self.stage(self.request('assigned', 'accepted'))
        self.assertEqual((stage.key, stage.waiting_on, stage.number), (stages.ASSIGNED, 'Handyman', 3))

    def test_inspection_requested_then_scheduled_then_done(self):
        sr = self.request('assigned', 'accepted')
        InspectionRequest.objects.create(service_request=sr, handyman=self.handyman, reason='Need to see the roof')
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.INSPECTION, 'Customer'))
        InspectionRequest.objects.update(status=InspectionRequest.DECLINED)
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.ASSIGNED, 'Handyman'))
        self.assertIn('declined the inspection', self.stage(sr).note)
        InspectionRequest.objects.update(status=InspectionRequest.ACCEPTED)
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.INSPECTION, 'Admin'))
        visit = self.appointment(sr, Appointment.TYPE_INSPECTION, Appointment.STATUS_PENDING)
        self.assertEqual(self.stage(sr).key, stages.INSPECTION)
        Appointment.objects.filter(pk=visit.pk).update(status=Appointment.STATUS_COMPLETED)
        stage = self.stage(sr)
        self.assertEqual(stage.key, stages.ASSIGNED)
        self.assertIn('inspection is done', stage.note)

    def test_cancelled_inspection_is_ignored(self):
        sr = self.request('assigned', 'accepted')
        self.appointment(sr, Appointment.TYPE_INSPECTION, Appointment.STATUS_CANCELLED)
        self.assertEqual(self.stage(sr).key, stages.ASSIGNED)

    def test_quoting_from_the_estimate(self):
        sr = self.request('assigned', 'accepted')
        estimate = LabourEstimate.objects.create(request=sr, handyman=self.handyman, amount=Decimal('500.00'))
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.QUOTING, 'Admin'))
        LabourEstimate.objects.filter(pk=estimate.pk).update(status=LabourEstimate.APPROVED)
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.QUOTING, 'Handyman'))

    def test_quotation_draft_returned_and_changes_asked(self):
        sr = self.request('assigned', 'accepted')
        quote = self.quotation(sr, Quotation.DRAFT)
        self.assertEqual(self.stage(sr).key, stages.QUOTING)
        for status in (Quotation.RETURNED, Quotation.REVISION_REQUESTED):
            Quotation.objects.filter(pk=quote.pk).update(status=status)
            self.assertEqual(self.stage(sr).key, stages.QUOTING)

    def test_quotation_held_and_sent(self):
        sr = self.request('assigned', 'accepted')
        quote = self.quotation(sr, Quotation.HELD)
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.QUOTATION_HELD, 'Admin'))
        Quotation.objects.filter(pk=quote.pk).update(status=Quotation.SENT)
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.QUOTATION_SENT, 'Customer'))

    def test_declined_quotation(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.DECLINED)
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.QUOTING, 'Admin'))
        self.assertIn('declined', stage.note)

    def test_the_newest_version_counts(self):
        sr = self.request('assigned', 'accepted')
        old = self.quotation(sr, Quotation.REPLACED)
        self.quotation(sr, Quotation.SENT, previous=old, revision_number=2)
        self.assertEqual(self.stage(sr).key, stages.QUOTATION_SENT)


class PaymentAndBookingTests(StageBase):
    def test_awaiting_payment_then_partly_paid(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        self.assertEqual(self.stage(sr).key, stages.AWAITING_PAYMENT)
        invoice.record_payment(self.admin, amount=Decimal('100.00'), date_received=TODAY, clear=True)
        stage = self.stage(sr)
        self.assertEqual(stage.key, stages.AWAITING_PAYMENT)
        self.assertIn('Part of the payment', stage.note)

    def test_refund_on_a_partly_paid_invoice_waits_on_the_admin(self):
        from payments.models import Refund
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        invoice.record_payment(self.admin, amount=Decimal('100.00'), date_received=TODAY, clear=True)
        refund = Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0],
                                       amount=Decimal('100.00'))
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.AWAITING_PAYMENT, 'Admin'))
        self.assertIn('A refund was recorded', stage.note)
        Refund.objects.filter(pk=refund.pk).update(status=Refund.CANCELLED)
        self.assertIn('Part of the payment', self.stage(sr).note)

    def test_unchecked_transfer_is_still_awaiting_payment(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY)      # not cleared
        self.assertEqual(self.stage(sr).key, stages.AWAITING_PAYMENT)

    def test_higher_material_cost_before_buying(self):
        sr = self.request('assigned', 'accepted')
        quote = self.quotation(sr, Quotation.ACCEPTED)
        self.quotation(sr, Quotation.SENT, kind=Quotation.EXTRA, extra_for=quote)
        stage = self.stage(sr)
        self.assertEqual(stage.key, stages.QUOTATION_SENT)
        self.assertIn('cost more', stage.note)

    def test_ready_to_schedule_and_booked(self):
        sr, _ = self.paid_request()
        self.assertEqual(self.stage(sr).key, stages.READY_TO_SCHEDULE)
        visit = self.appointment(sr, status=Appointment.STATUS_PENDING)
        self.assertIn('proposed', self.stage(sr).note)
        Appointment.objects.filter(pk=visit.pk).update(status=Appointment.STATUS_CONFIRMED)
        self.assertEqual((self.stage(sr).key, self.stage(sr).waiting_on), (stages.BOOKED, 'Work day'))
        self.job(sr)
        self.assertEqual(self.stage(sr).key, stages.BOOKED)

    def test_a_job_without_a_confirmed_booking_is_not_booked(self):
        sr, _ = self.paid_request()
        self.job(sr)
        self.assertEqual(self.stage(sr).key, stages.READY_TO_SCHEDULE)

    def test_cancelled_booking_goes_back_to_ready_to_schedule(self):
        sr, _ = self.paid_request()
        self.appointment(sr, status=Appointment.STATUS_CANCELLED)
        self.assertEqual(self.stage(sr).key, stages.READY_TO_SCHEDULE)


class JobStageTests(StageBase):
    def booked_job(self, status=Job.ASSIGNED):
        sr, _ = self.paid_request()
        self.appointment(sr)
        return sr, self.job(sr, status)

    def test_in_progress(self):
        sr, _ = self.booked_job(Job.IN_PROGRESS)
        self.assertEqual(self.stage(sr).key, stages.IN_PROGRESS)

    def test_on_hold_for_extra_materials(self):
        sr, _ = self.booked_job(Job.IN_PROGRESS)
        quote = sr.quotations.get(quotation_type=Quotation.SERVICE)
        extra = self.quotation(sr, Quotation.SENT, kind=Quotation.EXTRA, extra_for=quote)
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.ON_HOLD, 'Customer'))
        Quotation.objects.filter(pk=extra.pk).update(status=Quotation.ACCEPTED)
        self.assertEqual(self.stage(sr).key, stages.IN_PROGRESS)

    def test_on_hold_for_a_complaint_until_resolved(self):
        sr, job = self.booked_job(Job.IN_PROGRESS)
        complaint = Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=job,
                                             subject='Late', description='Came late')
        self.assertEqual(self.stage(sr).key, stages.ON_HOLD)
        Complaint.objects.filter(pk=complaint.pk).update(status=Complaint.RESOLVED)
        self.assertEqual(self.stage(sr).key, stages.IN_PROGRESS)

    def test_completed_waiting_for_customer_then_admin(self):
        sr, job = self.booked_job(Job.COMPLETED)
        completion = JobCompletion.objects.create(job=job, deadline=timezone.now() + timedelta(days=3))
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.COMPLETED, 'Customer'))
        JobCompletion.objects.filter(pk=completion.pk).update(status=JobCompletion.CONFIRMED, responded_at=timezone.now())
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.COMPLETED, 'Admin'))
        JobCompletion.objects.filter(pk=completion.pk).update(reviewed_at=timezone.now(), reviewed_by=self.admin)
        self.assertEqual(self.stage(sr).key, stages.AWAITING_PAYOUT)

    def test_problem_reported_is_on_hold(self):
        sr, job = self.booked_job(Job.COMPLETED)
        JobCompletion.objects.create(job=job, deadline=timezone.now(), status=JobCompletion.PROBLEM)
        self.assertEqual(self.stage(sr).key, stages.ON_HOLD)

    def test_payout_then_closed(self):
        job = self.make_job()                                   # completed, confirmed and reviewed
        sr = job.service_request
        self.assertEqual(self.stage(sr).key, stages.AWAITING_PAYOUT)
        payout = self.pay(job)
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.AWAITING_PAYOUT, 'Handyman'))
        payout.confirm(self.handyman)
        self.assertEqual(self.stage(sr).key, stages.CLOSED)

    def test_complaint_after_completion_holds_the_payout(self):
        job = self.make_job()
        Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=job, subject='Leak', description='Still leaks')
        self.assertEqual(self.stage(job.service_request).key, stages.ON_HOLD)

    def test_cancelled_job_is_ignored(self):
        sr, job = self.booked_job()
        Job.objects.filter(pk=job.pk).update(status=Job.CANCELLED)
        self.assertEqual(self.stage(sr).key, stages.BOOKED)            # the confirmed appointment still stands


class OtherTests(StageBase):
    def test_cancelled_at_any_point(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.SENT)
        ServiceRequest.objects.filter(pk=sr.pk).update(status='cancelled')
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on, stage.tone, stage.note), (stages.CANCELLED, 'Nobody', 'bad', ''))

    def test_every_stage_has_a_label_and_order(self):
        self.assertEqual(len(stages.STAGE_CHOICES), 17)
        self.assertEqual([n for n, _, _ in stages.STAGES.values()], list(range(1, 18)))

    def test_timeline(self):
        job = self.make_job()
        payout = self.pay(job)
        payout.confirm(self.handyman)
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        texts = [e['text'] for e in stages.timeline_of(job.service_request)]
        self.assertTrue(texts[0].startswith('Request '))
        for expected in ('Sent to', 'Quotation', 'Invoice', 'Payment cleared', 'Work started', 'Reviewed by the administrator',
                         'Payout', 'Payout confirmed by the handyman'):
            self.assertTrue(any(expected in t for t in texts), expected)
        whens = [e['when'] for e in stages.timeline_of(job.service_request)]
        self.assertEqual(whens, sorted(whens))


class PageTests(StageBase):
    def setUp(self):
        super().setUp()
        self.admin.is_staff = True
        self.admin.save()
        self.submitted = self.request('requested')                       # not sent: waiting on the admin
        self.held = self.request('assigned', 'accepted')
        self.quotation(self.held, Quotation.HELD)
        self.cancelled = self.request('cancelled')

    def rows(self, **filters):
        from django.urls import reverse
        self.client.force_login(self.admin)
        return self.client.get(reverse('bookings:admin_requests'), filters)

    def test_request_history_list(self):
        page = self.rows()
        self.assertContains(page, 'Request History')
        self.assertContains(page, 'Quotation held')
        stats = page.context['page']['stats']
        self.assertEqual((stats['all'], stats['admin'], stats['hold'], stats['closed']), (3, 2, 0, 0))
        self.assertEqual([r['ref'] for r in self.rows(stage='quotation_held').context['page']['rows']],
                         [self.held.reference])
        self.assertEqual(self.rows(stage='closed').context['page']['rows'], [])
        self.assertEqual(len(self.rows(q='held').context['page']['rows']), 1)        # search finds the stage name

    def test_handyman_filter(self):
        other = self.request('submitted')
        ServiceRequest.objects.filter(pk=other.pk).update(chosen_handyman=self.other_handyman)
        self.assertEqual([r['ref'] for r in self.rows(handyman=str(self.other_handyman.pk)).context['page']['rows']],
                         [other.reference])

    def test_details_show_the_stage_and_timeline(self):
        from django.urls import reverse
        self.client.force_login(self.admin)
        page = self.client.get(reverse('bookings:admin_request_detail', args=[self.held.pk]))
        self.assertEqual(page.context['page']['stage'].key, stages.QUOTATION_HELD)
        self.assertContains(page, 'View Timeline')
        self.assertContains(page, f'Request {self.held.reference} submitted')

    def test_customer_never_sees_held(self):
        from django.urls import reverse
        self.assertEqual(stages.customer_stage(self.held).key, stages.QUOTING)
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_portal:requests'))
        self.assertNotContains(page, 'Quotation held')
        self.assertNotIn('quotation_held', [k for k, _ in page.context['status_choices']])
        rows = self.client.get(reverse('customer_portal:requests'), {'status': 'quoting'}).context['requests']
        self.assertEqual([r['reference'] for r in rows], [self.held.reference])
        rows = self.client.get(reverse('customer_portal:requests'), {'status': 'cancelled'}).context['requests']
        self.assertEqual([r['reference'] for r in rows], [self.cancelled.reference])

    def test_only_admins_see_request_history(self):
        from django.urls import reverse
        self.client.force_login(self.customer)
        self.assertNotEqual(self.client.get(reverse('bookings:admin_requests')).status_code, 200)


class ReviewFixTests(StageBase):
    """The points from the first review of this PR."""

    def booked_job(self, status=Job.IN_PROGRESS):
        return self.booked_job_on(TODAY + timedelta(days=3), status)

    def booked_job_on(self, day, status=Job.IN_PROGRESS):
        sr, _ = self.paid_request()
        self.appointment(sr, appointment_date=day)
        return sr, self.job(sr, status)

    # 1. A transfer waiting for a check
    def test_awaiting_payment_waits_on_admin_when_a_transfer_needs_checking(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        self.assertEqual(self.stage(sr).waiting_on, 'Customer')
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY)      # not checked yet
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.AWAITING_PAYMENT, 'Admin'))
        self.assertIn('waiting to be checked', stage.note)

    # 2. Help Centre tickets and the job's On hold status
    def test_an_open_ticket_does_not_hold_the_work_by_itself(self):
        from helpdesk.models import Ticket
        sr, job = self.booked_job()
        for category, _ in Ticket.CATEGORY_CHOICES:
            Ticket.objects.create(opened_by=self.customer, category=category, subject='Problem', job=job)
        self.assertEqual(self.stage(sr).key, stages.IN_PROGRESS)
        texts = [e['text'] for e in stages.timeline_of(sr)]
        self.assertTrue(any(t.startswith('Help Centre ticket') for t in texts))     # the admin still sees them

    def test_the_job_on_hold_status_holds_the_work(self):
        sr, job = self.booked_job()
        Job.objects.filter(pk=job.pk).update(status=Job.ON_HOLD)
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.note, stage.waiting_on), (stages.ON_HOLD, 'The job is on hold.', 'Admin'))
        Job.objects.filter(pk=job.pk).update(hold_reason='Wrong connector on site.')
        self.assertEqual(self.stage(sr).note, 'Wrong connector on site.')
        Job.objects.filter(pk=job.pk).update(status=Job.IN_PROGRESS)
        self.assertEqual(self.stage(sr).key, stages.IN_PROGRESS)

    def test_closing_a_ticket_does_not_release_a_hold(self):
        from helpdesk.models import Ticket
        sr, job = self.booked_job()
        ticket = Ticket.objects.create(opened_by=self.customer, category='job', subject='Materials', job=job)
        Job.objects.filter(pk=job.pk).update(status=Job.ON_HOLD)
        Ticket.objects.filter(pk=ticket.pk).update(status=Ticket.CLOSED)
        self.assertEqual(self.stage(sr).key, stages.ON_HOLD)
        sr2, job2 = self.booked_job_on(TODAY + timedelta(days=20))
        quote = sr2.quotations.get(quotation_type=Quotation.SERVICE)
        self.quotation(sr2, Quotation.SENT, kind=Quotation.EXTRA, extra_for=quote)       # extra materials waiting
        ticket2 = Ticket.objects.create(opened_by=self.customer, category='job', subject='Materials', job=job2)
        Ticket.objects.filter(pk=ticket2.pk).update(status=Ticket.CLOSED)
        self.assertEqual(self.stage(sr2).key, stages.ON_HOLD)

    # 3. Paid, then cancelled: the refund
    def test_cancelled_after_paying_waits_for_the_refund(self):
        from payments.models import Refund
        sr, invoice = self.paid_request()
        ServiceRequest.objects.filter(pk=sr.pk).update(status='cancelled')
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on), (stages.CANCELLED, 'Admin'))
        # Review 23 Dec: paid money with no refund recorded is for the administrator to decide, not a refund due
        self.assertEqual((stage.money, stage.short), ('decide', 'Cancelled · to decide'))
        self.assertIn(f'decides what happens to MUR {invoice.total_amount:,.2f}', stage.note)
        refund = Refund.objects.create(invoice=invoice, reason=Refund.OTHER, amount=invoice.total_amount)
        stage = self.stage(sr)                                                    # recorded, not sent yet
        self.assertEqual((stage.waiting_on, stage.money, stage.short), ('Admin', 'refund', 'Cancelled · refund due'))
        self.assertIn(f'To be refunded: MUR {invoice.total_amount:,.2f}', stage.note)
        Refund.objects.filter(pk=refund.pk).update(status=Refund.COMPLETED, completed_at=timezone.now())
        stage = self.stage(sr)
        self.assertEqual((stage.waiting_on, stage.note), ('Nobody', ''))

    def test_part_refund_leaves_the_rest_to_send(self):
        from payments.models import Refund
        sr, invoice = self.paid_request()
        ServiceRequest.objects.filter(pk=sr.pk).update(status='cancelled')
        Refund.objects.create(invoice=invoice, reason=Refund.OTHER, amount=Decimal('100.00'), status=Refund.COMPLETED,
                              completed_at=timezone.now())
        self.assertIn(f'MUR {invoice.total_amount - Decimal("100.00"):,.2f}', self.stage(sr).note)

    def test_cancelled_refund_record_does_not_count(self):
        from payments.models import Refund
        sr, invoice = self.paid_request()
        ServiceRequest.objects.filter(pk=sr.pk).update(status='cancelled')
        Refund.objects.create(invoice=invoice, reason=Refund.OTHER, amount=invoice.total_amount, status=Refund.CANCELLED)
        self.assertEqual(self.stage(sr).waiting_on, 'Admin')

    # 4. Booked needs a confirmed service appointment, also for older requests
    def test_old_booked_status_without_an_appointment_is_not_booked(self):
        sr = self.request('booked', 'accepted')
        self.assertEqual(self.stage(sr).key, stages.ASSIGNED)
        sr2, _ = self.paid_request()
        ServiceRequest.objects.filter(pk=sr2.pk).update(status='booked')
        self.assertEqual(self.stage(sr2).key, stages.READY_TO_SCHEDULE)
        self.appointment(sr2, Appointment.TYPE_INSPECTION)                       # an inspection is not a booking
        self.assertEqual(self.stage(sr2).key, stages.READY_TO_SCHEDULE)

    # 5. Who answers a proposed date
    def test_proposed_date_waits_on_the_right_person(self):
        sr, _ = self.paid_request()
        visit = self.appointment(sr, status=Appointment.STATUS_PENDING)
        self.assertEqual(self.stage(sr).waiting_on, 'Customer')
        Appointment.objects.filter(pk=visit.pk).update(customer_response=Appointment.CUSTOMER_REJECTED)
        self.assertEqual(self.stage(sr).waiting_on, 'Handyman')
        Appointment.objects.filter(pk=visit.pk).update(customer_response=Appointment.CUSTOMER_ACCEPTED)
        self.assertEqual(self.stage(sr).waiting_on, 'Admin')
        Appointment.objects.filter(pk=visit.pk).update(status=Appointment.STATUS_CONFIRMED)
        self.assertEqual(self.stage(sr).key, stages.BOOKED)

    # 6. The same answer as the payments helper
    def test_payment_state_matches_the_payments_helper(self):
        from payments.models import request_payment_state
        from bookings.stages import _Records
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        checks = [sr]
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        invoice.record_payment(self.admin, amount=Decimal('100.00'), date_received=TODAY, clear=True)
        paid, _ = self.paid_request()
        for request in checks + [paid]:
            request.refresh_from_db()
            self.assertEqual(_Records(request).payment_state(), request_payment_state(request))


class ListTests(StageBase):
    def setUp(self):
        super().setUp()
        self.admin.is_staff = True
        self.admin.save()

    def admin_rows(self, **filters):
        from django.urls import reverse
        self.client.force_login(self.admin)
        return self.client.get(reverse('bookings:admin_requests'), filters).context['page']

    # 7. Handyman filter by id
    def test_two_handymen_with_the_same_name_do_not_mix(self):
        for user in (self.handyman, self.other_handyman):
            user.first_name, user.last_name = 'Sam', 'Lee'
            user.save()
        mine = self.request('submitted', 'sent')
        theirs = self.request('submitted')
        ServiceRequestAssignment.objects.create(service_request=theirs, handyman=self.other_handyman, status='sent')
        ServiceRequest.objects.filter(pk=theirs.pk).update(chosen_handyman=self.other_handyman)
        page = self.admin_rows()
        self.assertEqual(len(page['handymen']), 2)
        self.assertEqual([r['ref'] for r in self.admin_rows(handyman=str(self.other_handyman.pk))['rows']],
                         [theirs.reference])
        self.assertEqual([r['ref'] for r in self.admin_rows(handyman=str(self.handyman.pk))['rows']], [mine.reference])
        self.assertEqual(self.admin_rows(handyman='Sam Lee')['rows'], [])

    # 8. The Closed card
    def test_closed_card_counts_only_closed_requests(self):
        job = self.make_job()
        payout = self.pay(job)
        payout.confirm(self.handyman)
        self.request('cancelled')
        stats = self.admin_rows()['stats']
        self.assertEqual(stats['closed'], 1)

    # 9. Database queries
    def test_the_list_needs_the_same_number_of_queries_for_more_requests(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count():
            with CaptureQueriesContext(connection) as queries:
                for sr in stages.with_records(ServiceRequest.objects.all()):
                    stages.stage_of(sr)
            return len(queries)
        first, _ = self.paid_request()
        self.appointment(first, appointment_date=TODAY + timedelta(days=9))     # one of each kind of record
        self.make_job()
        few = count()
        for day in range(4):
            sr, _ = self.paid_request()
            self.appointment(sr, appointment_date=TODAY + timedelta(days=10 + day))
            self.job(sr, Job.IN_PROGRESS)
        self.assertEqual(count(), few)

    # 10. Same stage in all three portals
    def test_the_three_portals_show_the_same_stage(self):
        from django.urls import reverse
        from dashboard.handyman_work import work_for
        made = [self.request('assigned', 'accepted')]
        sent = self.request('assigned', 'accepted')
        self.quotation(sent, Quotation.SENT)
        made.append(sent)
        paid, _ = self.paid_request()
        made.append(paid)
        admin = {r['ref']: r['stage_label'] for r in self.admin_rows()['rows']}
        self.client.force_login(self.customer)
        customer = {r['reference']: r['status_label'] for r in
                    self.client.get(reverse('customer_portal:requests')).context['requests']}
        handyman = {w.sr.reference: w.stage[0] for w in work_for(self.handyman, statuses={'none', 'assigned'}) if w.sr}
        for sr in made:
            self.assertEqual(admin[sr.reference], customer[sr.reference], sr.reference)
            self.assertEqual(admin[sr.reference], handyman[sr.reference], sr.reference)


class TimelineHistoryTests(StageBase):
    # 11. The timeline keeps earlier events when statuses change later
    def test_accepted_then_cancelled_quotation_stays_in_the_timeline(self):
        sr = self.request('assigned', 'accepted')
        quote = self.quotation(sr, Quotation.ACCEPTED, responded_at=timezone.now())
        Quotation.objects.filter(pk=quote.pk).update(status=Quotation.CANCELLED)
        texts = [e['text'] for e in stages.timeline_of(sr)]
        self.assertIn(f'Quotation {quote.number} sent', texts)
        self.assertIn(f'Quotation {quote.number} answered by the customer', texts)

    def test_changes_asked_then_new_version(self):
        sr = self.request('assigned', 'accepted')
        old = self.quotation(sr, Quotation.REPLACED, responded_at=timezone.now())
        self.quotation(sr, Quotation.SENT, previous=old, revision_number=2)
        texts = [e['text'] for e in stages.timeline_of(sr)]
        self.assertIn(f'Customer asked for changes on {old.number}', texts)

    def test_date_proposals_and_answers(self):
        from bookings.models import AppointmentEvent
        sr, _ = self.paid_request()
        visit = self.appointment(sr, status=Appointment.STATUS_PENDING)
        for kind in (AppointmentEvent.CREATED, AppointmentEvent.CUSTOMER_REJECTED, AppointmentEvent.RESCHEDULED,
                     AppointmentEvent.CUSTOMER_ACCEPTED, AppointmentEvent.CONFIRMED):
            AppointmentEvent.objects.create(appointment=visit, event_type=kind)
        texts = [e['text'] for e in stages.timeline_of(sr)]
        for expected in ('Service date proposed for', 'Service date declined by the customer', 'Service moved to',
                         'Service date accepted by the customer', 'Service booked for'):
            self.assertTrue(any(t.startswith(expected) for t in texts), expected)
        self.assertEqual(sum(t.startswith('Service booked for') for t in texts), 1)      # not twice

    def test_refund_and_complaint_in_the_timeline(self):
        from payments.models import Refund
        job = self.make_job()
        Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=job, subject='Leak', description='x')
        invoice = Invoice.objects.filter(request=job.service_request).first()
        Refund.objects.create(invoice=invoice, reason=Refund.OTHER, amount=Decimal('50.00'), status=Refund.COMPLETED,
                              completed_at=timezone.now())
        texts = [e['text'] for e in stages.timeline_of(job.service_request)]
        self.assertTrue(any(t.startswith('Complaint ') and t.endswith('opened') for t in texts))
        self.assertIn('Refund of MUR 50.00 sent', texts)


class WaitingOnTests(StageBase):
    """Who an unpaid request waits on: the administrator issues the invoice before the customer can pay."""

    def waiting(self, sr):
        stage = self.stage(sr)
        return stage.key, stage.waiting_on

    def test_no_invoice_yet_waits_on_the_admin(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        self.assertEqual(self.waiting(sr), (stages.AWAITING_PAYMENT, 'Admin'))
        self.assertIn('invoice has not been issued', self.stage(sr).note)
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        self.assertEqual(self.waiting(sr), (stages.AWAITING_PAYMENT, 'Customer'))
        invoice.record_payment(self.admin, amount=Decimal('100.00'), date_received=TODAY, clear=True)
        self.assertEqual(self.waiting(sr), (stages.AWAITING_PAYMENT, 'Customer'))        # the rest is due

    def test_cancelled_invoice_waits_on_the_admin_again(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        invoice = Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        Invoice.objects.filter(pk=invoice.pk).update(status=Invoice.CANCELLED)
        self.assertEqual(self.waiting(sr), (stages.AWAITING_PAYMENT, 'Admin'))

    def extra_invoice(self, sr):
        quote = sr.quotations.get(quotation_type=Quotation.SERVICE)
        extra = self.quotation(sr, Quotation.ACCEPTED, kind=Quotation.EXTRA, extra_for=quote)
        return Invoice.issue_additional(self.admin, extra, TODAY + timedelta(days=5))

    def test_an_extra_materials_invoice_does_not_replace_the_main_one(self):
        sr = self.request('assigned', 'accepted')
        self.quotation(sr, Quotation.ACCEPTED)
        self.extra_invoice(sr)
        self.assertEqual(self.waiting(sr), (stages.AWAITING_PAYMENT, 'Admin'))
        Invoice.issue_job(self.admin, sr, TODAY + timedelta(days=5))
        self.assertEqual(self.waiting(sr), (stages.AWAITING_PAYMENT, 'Customer'))

    def test_main_invoice_paid_and_extra_unpaid_waits_on_the_customer(self):
        sr, _ = self.paid_request()
        invoice = self.extra_invoice(sr)
        self.assertEqual(self.waiting(sr), (stages.AWAITING_PAYMENT, 'Customer'))
        self.appointment(sr)
        self.job(sr, Job.IN_PROGRESS)
        self.assertEqual(self.waiting(sr), (stages.ON_HOLD, 'Customer'))
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY)      # not checked yet
        self.assertEqual(self.waiting(sr), (stages.ON_HOLD, 'Admin'))

    def test_higher_cost_waits_on_whoever_acts_next(self):
        sr, _ = self.paid_request()
        quote = sr.quotations.get(quotation_type=Quotation.SERVICE)
        extra = self.quotation(sr, Quotation.REVISION_REQUESTED, kind=Quotation.EXTRA, extra_for=quote)
        self.assertEqual(self.waiting(sr), (stages.QUOTATION_SENT, 'Handyman'))
        self.appointment(sr)
        self.job(sr, Job.IN_PROGRESS)
        for status, who in ((Quotation.REVISION_REQUESTED, 'Handyman'), (Quotation.SENT, 'Customer'),
                            (Quotation.HELD, 'Admin')):
            Quotation.objects.filter(pk=extra.pk).update(status=status)
            self.assertEqual(self.waiting(sr), (stages.ON_HOLD, who))


class TimelineDateTests(StageBase):
    def texts(self, sr):
        return [e['text'] for e in stages.timeline_of(sr) if e['text'].startswith('Service ')]

    def test_earlier_dates_stay_after_rescheduling(self):
        from bookings import services
        self.admin.is_staff = True
        self.admin.save()
        sr, _ = self.paid_request()
        ServiceRequest.objects.filter(pk=sr.pk).update(service_address='1 Main St', problem_description='Leak')
        d1, d2, d3 = (TODAY + timedelta(days=n) for n in (3, 8, 12))
        visit = services.create_appointment_proposal(service_request=sr, handyman=self.handyman, day=d1, slot='morning',
                                                     notes='', appointment_type=Appointment.TYPE_SERVICE, actor=self.admin)
        services.respond_to_appointment(visit, self.customer, True)
        services.propose_reschedule(visit, day=d2, slot='afternoon', notes=f'Not {d1:%Y-%m-%d} morning', actor=self.admin)
        services.respond_to_appointment(visit, self.customer, False)
        services.propose_reschedule(visit, day=d3, slot='morning', notes='', actor=self.admin)
        services.respond_to_appointment(visit, self.customer, True)
        f = '%d %b %Y'
        self.assertEqual(self.texts(sr), [
            f'Service date proposed for {d1:{f}}', 'Service date accepted by the customer', f'Service booked for {d1:{f}}',
            f'Service moved to {d2:{f}}', 'Service date declined by the customer',
            f'Service moved to {d3:{f}}', 'Service date accepted by the customer', f'Service booked for {d3:{f}}'])

    def test_older_events_without_a_saved_date(self):
        from bookings.models import AppointmentEvent as Event
        sr, _ = self.paid_request()
        visit = self.appointment(sr, status=Appointment.STATUS_PENDING, appointment_date=date(2026, 12, 5))
        for kind, detail in ((Event.CONFIRMED, ''), (Event.RESCHEDULED, '2026-12-01 morning -> 2026-12-05 afternoon.'),
                             (Event.CONFIRMED, '2026-99-99 morning')):
            Event.objects.create(appointment=visit, event_type=kind, detail=detail)
        self.assertEqual(self.texts(sr), ['Service booked for 01 Dec 2026', 'Service moved to 05 Dec 2026',
                                          'Service booked for 05 Dec 2026'])


class DemoTimelineTests(StageBase):
    def test_demo_requests_have_a_possible_order(self):
        from io import StringIO
        from django.core.management import call_command
        call_command('seed_demo', stdout=StringIO())
        for sr in ServiceRequest.objects.filter(customer__username__startswith='demo_'):
            texts = [e['text'] for e in stages.timeline_of(sr)]
            self.assertTrue(texts[0].endswith('submitted'), (sr.reference, texts))
            for i, text in enumerate(texts):
                if text.startswith(('Accepted by', 'Declined by')):
                    self.assertTrue(any(t.startswith('Sent to') for t in texts[:i]), (sr.reference, texts))


class ArchivedStageTests(StageBase):
    def test_archived_only_for_the_portal_that_archived_it(self):
        from django.urls import reverse
        from archive.services import archive
        self.admin.is_staff = True
        self.admin.save()
        sr = self.request('cancelled')
        details, history = reverse('bookings:admin_request_detail', args=[sr.pk]), reverse('bookings:admin_requests')
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(details).context['page']['stage'].key, stages.CANCELLED)
        archive('requests', sr, self.customer)
        self.assertEqual(self.client.get(details).context['page']['stage'].key, stages.CANCELLED)
        self.assertEqual(len(self.client.get(history).context['page']['rows']), 1)
        archive('requests', sr, self.admin)
        self.assertEqual(self.client.get(details).context['page']['stage'].key, stages.ARCHIVED)
        page = self.client.get(history).context['page']
        self.assertEqual(page['rows'], [])                                       # on the Archive page instead
        self.assertNotIn(stages.ARCHIVED, dict(page['stages']))


class SiteDutyStageTests(SiteDutyBase):
    """The stage during a Site Duty hold, through the real steps of payments/quotations.py."""

    def check(self, key, who, step=None):
        from dashboard.handyman_work import work_for
        sr = ServiceRequest.objects.get(pk=self.req.pk)
        stage = stages.stage_of(sr)
        self.assertEqual((stage.key, stage.waiting_on), (key, who))
        if step:
            work = next(w for w in work_for(self.handyman) if w.sr.pk == sr.pk)
            self.assertEqual((work.stage[0], work.materials_step), (stage.short, step))
        return stage

    def ready(self):
        extra = self.send_on_site()
        if extra.status == Quotation.HELD:
            self.check(stages.ON_HOLD, 'Admin', 1)
            approve_held(self.admin, extra)
        extra.refresh_from_db()
        return extra

    def test_paid_by_the_customer(self):
        self.check(stages.IN_PROGRESS, 'Handyman', 3)
        extra = self.ready()
        self.assertIn('existing connector is damaged', self.check(stages.ON_HOLD, 'Customer', 1).note)
        answer_higher_cost(self.customer, extra, 'accept')
        self.check(stages.ON_HOLD, 'Customer', 1)
        invoice = Invoice.objects.get(material_quotation=extra)
        payment = invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY)
        self.check(stages.ON_HOLD, 'Admin', 1)                                   # a transfer to check
        invoice.confirm_payment(self.admin, amount=payment.amount, date_received=TODAY, reference=payment.reference,
                                submission=payment)
        self.check(stages.IN_PROGRESS, 'Handyman', 3)
        texts = [e['text'] for e in stages.timeline_of(self.req)]
        self.assertTrue(any(t.startswith('Additional materials ') and t.endswith('accepted') for t in texts), texts)

    def test_receipts_already_in_when_more_materials_are_needed(self):
        self.upload('800')
        self.check(stages.IN_PROGRESS, 'Handyman', 4)
        self.ready()
        self.check(stages.ON_HOLD, 'Customer', 1)

    def test_customer_supplies_the_materials(self):
        extra = self.ready()
        answer_higher_cost(self.customer, extra, 'self_supply', photos=[image()])
        self.check(stages.ON_HOLD, 'Handyman')
        confirm_customer_materials(self.handyman, extra)
        self.check(stages.IN_PROGRESS, 'Handyman')

    def test_customer_declines_the_materials(self):
        extra = self.ready()
        answer_higher_cost(self.customer, extra, 'decline', note='Go on without it.')
        self.check(stages.ON_HOLD, 'Admin', 1)
        resolve_declined_materials(self.admin, self.job, 'Go on with less work.')
        self.check(stages.IN_PROGRESS, 'Handyman')

    def test_quotation_returned_to_the_handyman(self):
        extra = self.send_on_site()
        Quotation.objects.filter(pk=extra.pk).update(status=Quotation.HELD)
        Job.objects.filter(pk=self.job.pk).update(waiting_on='quotation_review')
        extra.refresh_from_db()
        return_held(self.admin, extra, 'Check the price.')
        self.check(stages.ON_HOLD, 'Handyman', 1)
