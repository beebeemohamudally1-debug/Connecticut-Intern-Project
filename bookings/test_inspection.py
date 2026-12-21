from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from payments.models import Invoice, Refund, inspection_fee
from payments.test_service_quotation import ServiceFlowBase

from .models import Appointment, InspectionRequest, ServiceRequest, ServiceRequestAssignment
from .services import (
    INSPECTION_REASON_MAX, answer_inspection, cancel_appointment, close_inspection, complete_inspection,
    confirm_appointment, create_appointment_proposal, propose_reschedule, request_inspection, respond_to_appointment)
from .stages import ASSIGNED, stage_of, timeline_of

User = get_user_model()


class InspectionBase(ServiceFlowBase):
    """The base gives admin, customer, handyman and a request the handyman accepted."""

    def setUp(self):
        super().setUp()
        self.req.status = ServiceRequest.STATUS_ASSIGNED
        self.req.save(update_fields=['status'])
        self.assignment = ServiceRequestAssignment.objects.get(service_request=self.req, handyman=self.handyman)
        self.url = reverse('bookings:handyman_request_inspection', args=[self.assignment.pk])


class ServiceTests(InspectionBase):
    def test_creates_request_and_tells_admin_and_customer(self):
        inspection = request_inspection(self.req, self.handyman, '  Pipe is behind the wall ')
        self.assertEqual((inspection.reason, inspection.status), ('Pipe is behind the wall', 'requested'))
        admin_note = Notification.objects.get(recipient=self.admin, title='Inspection requested')
        self.assertEqual(admin_note.url, reverse('bookings:admin_request_detail', args=[self.req.pk]))
        self.assertTrue(Notification.objects.filter(recipient=self.customer,
                                                    title='The handyman needs to inspect your job').exists())

        self.assertEqual(inspection.fee, inspection_fee())
        note = Notification.objects.get(recipient=self.customer, title='The handyman needs to inspect your job')
        self.assertEqual(note.url, reverse('customer_portal:request_submitted', args=[self.req.pk]) + '#inspection')

    def test_blank_reason_rejected(self):
        for reason in ('', '   ', None):
            with self.assertRaises(ValidationError):
                request_inspection(self.req, self.handyman, reason)
        self.assertFalse(InspectionRequest.objects.exists())

    def test_too_long_reason_rejected_not_cut(self):
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'x' * (INSPECTION_REASON_MAX + 1))
        request_inspection(self.req, self.handyman, 'x' * INSPECTION_REASON_MAX)
        self.assertEqual(len(InspectionRequest.objects.get().reason), INSPECTION_REASON_MAX)

    def test_handyman_who_did_not_accept_rejected(self):
        other = User.objects.create_user('h2', password='x', role='handyman')
        ServiceRequestAssignment.objects.create(service_request=self.req, handyman=other, status='rejected')
        for who in (other, User.objects.create_user('h3', password='x', role='handyman')):
            with self.assertRaises(ValidationError):
                request_inspection(self.req, who, 'Need to see it')
        self.assignment.status = 'sent'
        self.assignment.save()
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Need to see it')
        self.assertFalse(InspectionRequest.objects.exists())

    def test_duplicate_rejected(self):
        request_inspection(self.req, self.handyman, 'First')
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Second')
        self.assertEqual(InspectionRequest.objects.count(), 1)

    def test_request_with_a_quotation_rejected(self):
        self.submit()
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Need to see it')

    def test_request_not_assigned_rejected(self):
        self.req.status = ServiceRequest.STATUS_BOOKED
        self.req.save(update_fields=['status'])
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Need to see it')


class ViewTests(InspectionBase):
    def test_handyman_posts_and_goes_back_to_the_same_page(self):
        self.client.force_login(self.handyman)
        r = self.client.post(self.url, {'reason': 'Pipe is behind the wall',
                                        'next': reverse('dashboard:job_requests') + '?answered_page=2'})
        self.assertRedirects(r, reverse('dashboard:job_requests') + '?answered_page=2')
        self.assertEqual(InspectionRequest.objects.get().handyman, self.handyman)

    def test_outside_next_is_ignored(self):
        self.client.force_login(self.handyman)
        r = self.client.post(self.url, {'reason': 'Pipe', 'next': 'https://evil.example/'})
        self.assertRedirects(r, reverse('dashboard:job_requests'))

    def test_blank_reason_shows_error_and_saves_nothing(self):
        self.client.force_login(self.handyman)
        r = self.client.post(self.url, {'reason': ' '}, follow=True)
        self.assertContains(r, 'Say why you need to inspect the job.')
        self.assertFalse(InspectionRequest.objects.exists())

    def test_another_handymans_assignment_is_404(self):
        other = User.objects.create_user('h2', password='x', role='handyman')
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.url, {'reason': 'Pipe'}).status_code, 404)
        self.assertFalse(InspectionRequest.objects.exists())

    def test_non_handyman_cannot_post(self):
        for user in (self.customer, self.admin):
            self.client.force_login(user)
            self.client.post(self.url, {'reason': 'Pipe'})
            self.assertFalse(InspectionRequest.objects.exists())

    def test_get_not_allowed(self):
        self.client.force_login(self.handyman)
        self.assertEqual(self.client.get(self.url).status_code, 405)


class PageTests(InspectionBase):
    def test_job_requests_shows_only_my_inspection(self):
        page = reverse('dashboard:job_requests')
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(page), 'Request inspection')
        # another handyman's request on the same job must not show as mine
        other = User.objects.create_user('h2', password='x', role='handyman')
        InspectionRequest.objects.create(service_request=self.req, handyman=other, reason='Theirs')
        self.assertContains(self.client.get(page), 'Request inspection')
        self.client.post(self.url, {'reason': 'Mine'})
        self.assertContains(self.client.get(page), 'Inspection: Waiting for customer')

    def test_no_button_once_a_quotation_exists(self):
        self.submit()
        self.client.force_login(self.handyman)
        self.assertNotContains(self.client.get(reverse('dashboard:job_requests')), 'Request inspection')

    def test_admin_request_page_lists_the_inspection(self):
        request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        self.client.force_login(self.admin)
        r = self.client.get(reverse('bookings:admin_request_detail', args=[self.req.pk]))
        self.assertContains(r, '<h2>Inspection Request</h2>', count=1)
        self.assertContains(r, 'Pipe is behind the wall', count=1)
        self.assertContains(r, '<dd>Waiting for customer</dd>', count=1)


class AnswerTests(InspectionBase):
    """The customer accepts or declines the inspection and its fee."""

    def setUp(self):
        super().setUp()
        self.inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        self.answer_url = reverse('bookings:customer_answer_inspection', args=[self.inspection.pk])
        self.page = reverse('customer_portal:request_submitted', args=[self.req.pk])

    def answer(self, action, user=None):
        self.client.force_login(user or self.customer)
        return self.client.post(self.answer_url, {'action': action}, follow=True)

    def status(self):
        self.inspection.refresh_from_db()
        return self.inspection.status

    def test_page_shows_reason_fee_and_buttons(self):
        self.client.force_login(self.customer)
        r = self.client.get(self.page)
        for text in ('Pipe is behind the wall', 'MUR 500.00', 'Accept inspection', 'asks for an inspection visit'):
            self.assertContains(r, text)
        self.assertContains(self.client.get(reverse('customer_portal:requests')), 'Answer inspection')

    def test_accept_tells_handyman_and_admin(self):
        self.assertContains(self.answer('accept'), 'You accepted this visit and its fee.')
        self.assertEqual(self.status(), InspectionRequest.ACCEPTED)
        self.assertIsNotNone(self.inspection.responded_at)
        for user in (self.handyman, self.admin):
            self.assertEqual(Notification.objects.filter(
                recipient=user, title='Customer accepted the inspection').count(), 1)
        self.assertFalse(self.req.invoices.exists())           # the fee is billed when the visit is scheduled

    def test_decline_tells_both_and_the_handyman_can_still_quote(self):
        self.assertContains(self.answer('decline'), 'You declined this visit.')
        self.assertEqual(self.status(), InspectionRequest.DECLINED)
        for user in (self.handyman, self.admin):
            self.assertTrue(Notification.objects.filter(recipient=user, title='Customer declined the inspection').exists())
        self.submit()
        self.assertEqual(self.status(), InspectionRequest.DECLINED)      # the answer is kept
        with self.assertRaises(ValidationError):
            request_inspection(self.req, self.handyman, 'Asking again')

    def test_second_answer_is_refused(self):
        self.answer('accept')
        self.assertContains(self.answer('decline'), 'You already answered this inspection request.')
        self.assertEqual(self.status(), InspectionRequest.ACCEPTED)
        self.assertEqual(Notification.objects.filter(recipient=self.handyman).filter(
            title__startswith='Customer declined').count(), 0)

    def test_wrong_action_and_get_change_nothing(self):
        self.assertContains(self.answer('maybe'), 'Choose accept or decline.')
        self.assertEqual(self.client.get(self.answer_url).status_code, 405)
        self.assertEqual(self.status(), InspectionRequest.REQUESTED)

    def test_only_the_customer_of_the_request_can_answer(self):
        other = User.objects.create_user('c2', password='x', role='customer')
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.answer_url, {'action': 'accept'}).status_code, 404)
        for user in (self.handyman, self.admin, None):
            self.client.logout()
            if user:
                self.client.force_login(user)
            self.client.post(self.answer_url, {'action': 'accept'})
        self.assertEqual(self.status(), InspectionRequest.REQUESTED)
        with self.assertRaises(ValidationError):
            answer_inspection(self.inspection, other, True)

    def test_cancelled_request_cannot_be_answered(self):
        ServiceRequest.objects.filter(pk=self.req.pk).update(status='cancelled')
        self.assertNotContains(self.answer('accept'), 'Accept inspection')
        self.assertEqual(self.status(), InspectionRequest.REQUESTED)

    def test_quotation_before_the_answer_closes_it(self):
        self.submit()
        self.assertEqual(self.status(), InspectionRequest.CLOSED)
        self.assertContains(self.answer('accept'), 'no longer waiting for an answer')
        self.assertEqual(self.status(), InspectionRequest.CLOSED)

    def test_quotation_after_accepting_closes_it_unless_scheduled(self):
        answer_inspection(self.inspection, self.customer, True)
        create_appointment_proposal(service_request=self.req, handyman=self.handyman, appointment_type='inspection',
                                    day=timezone.localdate() + timedelta(days=2), slot='morning', notes='', actor=self.admin)
        close_inspection(self.req, self.handyman)
        self.assertEqual(self.status(), InspectionRequest.ACCEPTED)
        self.req.appointments.update(status='cancelled')
        self.submit()
        self.assertEqual(self.status(), InspectionRequest.CLOSED)

    def test_fee_stays_as_shown_when_settings_change(self):
        with self.settings(INSPECTION_FEE='900.00'):
            self.answer('accept')
        self.inspection.refresh_from_db()
        self.assertEqual(str(self.inspection.fee), '500.00')

    def test_older_inspection_without_a_saved_fee(self):
        InspectionRequest.objects.update(fee=None)
        self.assertContains(self.answer('accept'), 'MUR 500.00')
        self.inspection.refresh_from_db()
        self.assertEqual(str(self.inspection.fee), '500.00')

    def test_another_handymans_inspection_is_not_shown(self):
        ServiceRequestAssignment.objects.filter(pk=self.assignment.pk).update(status='withdrawn')
        self.client.force_login(self.customer)
        self.assertNotContains(self.client.get(self.page), 'Accept inspection')

    def test_timeline(self):
        self.answer('accept')
        self.assertIn('Inspection accepted by the customer', str(timeline_of(ServiceRequest.objects.get(pk=self.req.pk))))


class ScheduleTests(InspectionBase):
    """Admin schedules an accepted inspection; the fee invoice follows the visit."""

    def setUp(self):
        super().setUp()
        self.inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        self.url = reverse('accounts_admin:appointment_schedule', args=['inspection'])
        self.today = timezone.localdate()

    def accept(self):
        answer_inspection(self.inspection, self.customer, True)

    def schedule(self, days=2, slot='morning'):
        return create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=self.today + timedelta(days=days), slot=slot, notes='', actor=self.admin)

    def invoices(self):
        return list(Invoice.objects.filter(request=self.req, invoice_type=Invoice.INSPECTION).order_by('pk'))

    def pay(self, invoice, clear=True):
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=self.today,
                               method='bank_transfer', clear=clear)

    def test_not_before_the_customer_accepts(self):
        with self.assertRaises(ValidationError):
            self.schedule()
        answer_inspection(self.inspection, self.customer, False)
        with self.assertRaises(ValidationError):
            self.schedule()
        self.assertEqual((self.invoices(), self.req.appointments.count()), ([], 0))

    def test_scheduling_issues_the_agreed_fee(self):
        InspectionRequest.objects.update(fee=650)
        self.accept()
        self.schedule(days=2)
        invoice, = self.invoices()
        self.assertEqual((str(invoice.total_amount), invoice.reason, invoice.issued_by), ('650.00', 'Pipe is behind the wall', None))
        self.assertEqual(invoice.due_date, self.today + timedelta(days=2))       # never after the visit
        note = Notification.objects.get(recipient=self.customer, title='Inspection fee ready to pay')
        self.assertEqual(note.url, reverse('payments:invoice_detail', args=[invoice.pk]))

    def test_far_visit_keeps_the_usual_deadline_and_today_works(self):
        self.accept()
        visit = self.schedule(days=20)
        self.assertEqual(self.invoices()[0].due_date, self.today + timedelta(days=5))
        cancel_appointment(visit, self.admin, 'Changed')
        self.schedule(days=0)
        self.assertEqual(self.invoices()[1].due_date, self.today)

    def test_reschedule_keeps_one_invoice_and_moves_the_deadline(self):
        self.accept()
        visit = self.schedule(days=1)
        propose_reschedule(visit, day=self.today + timedelta(days=4), slot='afternoon', notes='', actor=self.admin)
        invoice, = self.invoices()
        self.assertEqual(invoice.due_date, self.today + timedelta(days=4))

    def test_cancel_unpaid_visit_cancels_the_invoice_then_a_new_visit_gets_a_new_one(self):
        self.accept()
        cancel_appointment(self.schedule(), self.admin, 'Customer away')
        self.assertEqual(self.invoices()[0].status, Invoice.CANCELLED)
        self.assertIn('nothing to pay', Notification.objects.get(recipient=self.customer, title='Appointment cancelled').message)
        self.assertNotIn('Invoice', Notification.objects.get(recipient=self.handyman, title='Appointment cancelled').message)
        self.schedule(days=3)
        self.assertEqual([i.status for i in self.invoices()], [Invoice.CANCELLED, Invoice.ISSUED])

    def test_cancel_paid_visit_keeps_the_money_for_the_next_visit(self):
        self.accept()
        visit = self.schedule()
        self.pay(self.invoices()[0])
        cancel_appointment(visit, self.admin, 'Customer away')
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title='Inspection cancelled after payment').exists())
        self.schedule(days=3)
        invoice, = self.invoices()
        self.assertEqual(invoice.status, Invoice.PAID)

    def test_reported_transfer_is_not_cancelled(self):
        self.accept()
        visit = self.schedule()
        self.pay(self.invoices()[0], clear=False)
        cancel_appointment(visit, self.admin, 'Customer away')
        self.assertEqual(self.invoices()[0].status, Invoice.ISSUED)
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title='Inspection cancelled after payment').exists())

    def test_no_free_visit_after_a_refund(self):
        self.accept()
        visit = self.schedule()
        invoice = self.invoices()[0]
        self.pay(invoice)
        cancel_appointment(visit, self.admin, 'Customer away')
        Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0], amount=invoice.total_amount)
        with self.assertRaises(ValidationError):
            self.schedule(days=3)
        self.assertEqual(self.req.appointments.exclude(status='cancelled').count(), 0)     # nothing half saved

    def test_schedule_page(self):
        self.client.force_login(self.admin)
        data = {'request': self.req.pk, 'handyman': self.handyman.pk, 'slot': 'morning', 'notes': '',
                'date': (self.today + timedelta(days=2)).isoformat()}
        page = self.client.get(self.url, {'request': self.req.pk})
        self.assertContains(page, 'Waiting for the customer to accept or decline the inspection.')
        self.assertEqual(page.context['page']['requests'], [])
        self.client.post(self.url, data)
        self.assertEqual(self.req.appointments.count(), 0)
        self.accept()
        page = self.client.get(self.url, {'request': self.req.pk})
        self.assertEqual(len(page.context['page']['requests']), 1)
        self.assertNotContains(page, 'Issue Inspection Invoice')
        r = self.client.post(self.url, data, follow=True)
        self.assertContains(r, self.invoices()[0].number)
        self.assertNotContains(r, 'Issue Inspection Invoice')
        self.client.post(self.url, data)                                                    # sent twice
        self.assertEqual((self.req.appointments.count(), len(self.invoices())), (1, 1))

    def test_request_page_next_action_follows_the_answer(self):
        self.client.force_login(self.admin)
        page = reverse('bookings:admin_request_detail', args=[self.req.pk])
        self.assertNotContains(self.client.get(page), 'Schedule Inspection')
        self.accept()
        self.assertContains(self.client.get(page), 'Schedule Inspection')

    def test_invoice_by_hand_needs_a_visit_and_uses_the_agreed_fee(self):
        InspectionRequest.objects.update(fee=650)
        self.accept()
        self.client.force_login(self.admin)
        page = reverse('payments:inspection_invoice_issue', args=[self.req.pk])
        data = {'reason': 'Pipe', 'due_date': self.today.isoformat()}
        self.assertContains(self.client.post(page, data), 'Schedule the inspection first')
        self.schedule()
        self.invoices()[0].cancel(self.admin)
        self.client.post(page, data)
        self.assertEqual(str(self.invoices()[1].total_amount), '650.00')


class VisitDoneTests(InspectionBase):
    """The visit is marked as done, then the handyman quotes."""

    def setUp(self):
        super().setUp()
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(inspection, self.customer, True)
        self.visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate(), slot='morning', notes='', actor=self.admin)
        self.url = reverse('bookings:handyman_inspection_done', args=[self.visit.pk])
        self.jobs = reverse('dashboard:job_requests')

    def confirm(self, days=0):
        respond_to_appointment(self.visit, self.customer, True)
        confirm_appointment(self.visit, self.admin)
        Appointment.objects.filter(pk=self.visit.pk).update(appointment_date=timezone.localdate() + timedelta(days=days))

    def status(self):
        self.visit.refresh_from_db()
        return self.visit.status

    def test_handyman_marks_it_done_then_quotes(self):
        with self.assertRaises(ValidationError):
            self.submit()                                     # not while the visit is scheduled
        self.confirm()
        with self.assertRaises(ValidationError):
            self.submit()
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(self.jobs), 'Visit done')
        page = self.client.post(self.url, {'next': self.jobs}, follow=True)
        self.assertContains(page, 'Inspection done: you can send your quotation')
        self.assertEqual(self.status(), Appointment.STATUS_COMPLETED)
        for user in (self.customer, self.admin):
            self.assertEqual(Notification.objects.filter(recipient=user, title='Inspection visit done').count(), 1)
        self.client.post(self.url)                            # clicked twice
        self.assertEqual(Notification.objects.filter(recipient=self.customer, title='Inspection visit done').count(), 1)
        self.assertEqual(stage_of(ServiceRequest.objects.get(pk=self.req.pk)).key, ASSIGNED)
        self.submit()
        self.assertEqual(InspectionRequest.objects.get().status, InspectionRequest.ACCEPTED)

    def test_not_before_confirmation_or_its_date(self):
        self.client.force_login(self.handyman)
        self.assertNotContains(self.client.get(self.jobs), 'Visit done')
        self.client.post(self.url)
        self.assertEqual(self.status(), Appointment.STATUS_PENDING)
        self.confirm(days=1)
        self.assertNotContains(self.client.get(self.jobs), 'Visit done')
        self.assertContains(self.client.post(self.url, follow=True), 'from its date on')
        self.assertEqual(self.status(), Appointment.STATUS_CONFIRMED)

    def test_past_visit_can_still_be_marked(self):
        self.confirm(days=-3)
        complete_inspection(self.visit, self.handyman)
        self.assertEqual(self.status(), Appointment.STATUS_COMPLETED)

    def test_admin_can_mark_it_done(self):
        self.confirm()
        self.client.force_login(self.admin)
        page = reverse('accounts_admin:appointment_detail', args=[self.visit.pk])
        self.assertContains(self.client.get(page), 'Mark Visit Done')
        r = self.client.post(reverse('accounts_admin:appointment_done', args=[self.visit.pk]), follow=True)
        self.assertNotContains(r, 'Mark Visit Done')
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title='Inspection visit done').exists())

    def test_nobody_else_can(self):
        self.confirm()
        other = User.objects.create_user('h2', password='x', role='handyman')
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.client.force_login(self.customer)
        self.client.post(self.url)
        self.client.post(reverse('accounts_admin:appointment_done', args=[self.visit.pk]))
        for user in (other, self.customer):
            with self.assertRaises(ValidationError):
                complete_inspection(self.visit, user)
        self.assertEqual(self.status(), Appointment.STATUS_CONFIRMED)

    def test_service_appointment_and_cancelled_request_are_refused(self):
        self.confirm()
        ServiceRequest.objects.filter(pk=self.req.pk).update(status='cancelled')
        with self.assertRaises(ValidationError):
            complete_inspection(self.visit, self.handyman)
        ServiceRequest.objects.filter(pk=self.req.pk).update(status='assigned')
        Appointment.objects.filter(pk=self.visit.pk).update(appointment_type='service')
        with self.assertRaises(ValidationError):
            complete_inspection(self.visit, self.admin)

    def test_cancelled_visit_lets_the_handyman_quote(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.submit()
        self.assertEqual(InspectionRequest.objects.get().status, InspectionRequest.CLOSED)

    def test_assigned_jobs_says_the_visit_comes_first(self):
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(reverse('dashboard:assigned_jobs')), 'The inspection visit comes first.')


class AssignedJobsLineTests(InspectionBase):
    """The Inspection line on the handyman's Assigned Jobs page."""

    def line(self):
        self.client.force_login(self.handyman)
        return self.client.get(reverse('dashboard:assigned_jobs')).context['current'].inspection_text

    def test_line_follows_the_inspection(self):
        self.assertEqual(self.line(), '')
        self.assertNotContains(self.client.get(reverse('dashboard:assigned_jobs')), '<dt>Inspection</dt>')
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        self.assertEqual(self.line(), 'Waiting for customer')
        answer_inspection(inspection, self.customer, True)
        self.assertEqual(self.line(), 'Accepted, waiting for a date')
        self.assertContains(self.client.get(reverse('dashboard:assigned_jobs')), '<dt>Inspection</dt>')
        visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate(), slot='morning', notes='', actor=self.admin)
        self.assertIn('(not confirmed yet)', self.line())
        respond_to_appointment(visit, self.customer, False)
        self.assertIn('(date declined by customer)', self.line())
        propose_reschedule(visit, day=timezone.localdate(), slot='afternoon', notes='', actor=self.admin)
        respond_to_appointment(visit, self.customer, True)
        confirm_appointment(visit, self.admin)
        self.assertIn('(confirmed)', self.line())
        complete_inspection(visit, self.handyman)
        self.assertIn('(done)', self.line())

    def test_declined_and_cancelled_visit(self):
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(inspection, self.customer, False)
        self.assertEqual(self.line(), 'Declined by customer')
        InspectionRequest.objects.update(status=InspectionRequest.ACCEPTED)
        visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate(), slot='morning', notes='', actor=self.admin)
        cancel_appointment(visit, self.admin, 'Customer away')
        self.assertEqual(self.line(), 'Accepted, waiting for a date')
