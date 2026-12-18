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
from payments.test_payouts import PayoutBase

TODAY = timezone.localdate()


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

    def appointment(self, sr, kind=Appointment.TYPE_SERVICE, status=Appointment.STATUS_CONFIRMED):
        return Appointment.objects.create(service_request=sr, handyman=self.handyman, appointment_type=kind,
                                          appointment_date=TODAY + timedelta(days=3), time_slot='morning', status=status,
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
        sr, _ = self.paid_request()
        ServiceRequest.objects.filter(pk=sr.pk).update(status='cancelled')
        stage = self.stage(sr)
        self.assertEqual((stage.key, stage.waiting_on, stage.tone), (stages.CANCELLED, 'Nobody', 'bad'))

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
        self.assertEqual((stats['all'], stats['admin'], stats['hold'], stats['done']), (3, 2, 0, 1))
        self.assertEqual([r['ref'] for r in self.rows(stage='quotation_held').context['page']['rows']],
                         [self.held.reference])
        self.assertEqual(self.rows(stage='closed').context['page']['rows'], [])
        self.assertEqual(len(self.rows(q='held').context['page']['rows']), 1)        # search finds the stage name

    def test_handyman_filter(self):
        other = self.request('submitted')
        ServiceRequest.objects.filter(pk=other.pk).update(chosen_handyman=self.other_handyman)
        name = self.other_handyman.get_full_name() or self.other_handyman.username
        self.assertEqual([r['ref'] for r in self.rows(handyman=name).context['page']['rows']], [other.reference])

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
