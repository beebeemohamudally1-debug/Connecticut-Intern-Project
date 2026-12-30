from datetime import datetime, time, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification
from payments.models import Invoice, Refund, inspection_fee
from payments.test_service_quotation import ServiceFlowBase

from .models import Appointment, InspectionRequest, ServiceRequest, ServiceRequestAssignment
from .services import (
    INSPECTION_REASON_MAX, answer_inspection, can_complete_inspection, cancel_appointment, close_inspection, complete_inspection,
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


def pay_fee(service_request, admin, clear=True):
    invoice = Invoice.objects.get(request=service_request, invoice_type=Invoice.INSPECTION,
                                  status__in=[Invoice.ISSUED, Invoice.PAID])
    invoice.record_payment(admin, amount=invoice.total_amount, date_received=timezone.localdate(),
                           method='bank_transfer', clear=clear)
    return invoice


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

    def confirm(self, days=-1):
        respond_to_appointment(self.visit, self.customer, True)
        pay_fee(self.req, self.admin)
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
        self.assertContains(self.client.post(self.url, follow=True), 'can be marked as done from 09:00')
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
        pay_fee(self.req, self.admin)
        confirm_appointment(visit, self.admin)
        Appointment.objects.filter(pk=visit.pk).update(appointment_date=timezone.localdate() - timedelta(days=1))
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


class AssignedJobsButtonTests(InspectionBase):
    """Asking for a visit and "Visit done" where the quotation is written (specification v6, 11.3 item 3)."""

    def setUp(self):
        super().setUp()
        self.page_url = reverse('dashboard:assigned_jobs') + f'?job=r{self.req.pk}'
        self.client.force_login(self.handyman)

    def page(self):
        return self.client.get(self.page_url)

    def visit(self, day=0, confirmed=True):
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(inspection, self.customer, True)
        visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate(), slot='morning', notes='', actor=self.admin)
        if confirmed:
            respond_to_appointment(visit, self.customer, True)
            pay_fee(self.req, self.admin)
            confirm_appointment(visit, self.admin)
        Appointment.objects.filter(pk=visit.pk).update(appointment_date=timezone.localdate() + timedelta(days=day))
        return visit

    def test_both_choices_stand_together_and_the_form_comes_back(self):
        page = self.page()
        self.assertContains(page, 'Create quotation')
        self.assertContains(page, 'Request an inspection first')
        self.assertContains(page, self.url)
        done = self.client.post(self.url, {'reason': 'Pipe is behind the wall', 'next': self.page_url})
        self.assertRedirects(done, self.page_url)
        page = self.page()
        self.assertNotContains(page, 'Request an inspection first')
        self.assertContains(page, 'Waiting for the customer to accept or decline it.')

    def test_the_answer_of_the_customer(self):
        for accept, text in ((True, 'The administrator will schedule the visit.'), (False, 'You can still quote from the description')):
            with self.subTest(accept=accept):
                InspectionRequest.objects.all().delete()
                answer_inspection(request_inspection(self.req, self.handyman, 'Pipe is behind the wall'), self.customer, accept)
                page = self.page()
                self.assertContains(page, text)
                self.assertContains(page, 'Create quotation')
                self.assertTrue(Notification.objects.filter(recipient=self.handyman, url=self.page_url).exists())

    def test_visit_with_its_fee(self):
        self.visit(confirmed=False)
        page = self.page()
        self.assertContains(page, 'Inspection fee: not paid yet.')
        self.assertNotContains(page, 'Visit done')
        self.assertNotContains(page, 'Create quotation')

    def test_visit_done_only_once_its_time_has_come(self):
        visit = self.visit(day=2)
        page = self.page()
        self.assertContains(page, 'Inspection fee: paid.')
        self.assertNotContains(page, '>Visit done<')
        Appointment.objects.filter(pk=visit.pk).update(appointment_date=timezone.localdate() - timedelta(days=1))
        self.assertContains(self.page(), '>Visit done<')
        done = self.client.post(reverse('bookings:handyman_inspection_done', args=[visit.pk]), {'next': self.page_url})
        self.assertRedirects(done, self.page_url)
        page = self.page()
        self.assertContains(page, 'Create quotation')
        self.assertNotContains(page, '>Visit done<')

    def test_no_button_when_the_server_would_refuse(self):
        self.visit()                                             # an earlier handyman visited
        InspectionRequest.objects.all().delete()
        other = User.objects.create_user('uh9', 'uh9@e.com', 'x12345678', role='handyman')
        Appointment.objects.update(handyman=other, status=Appointment.STATUS_COMPLETED)
        self.assertNotContains(self.page(), 'Request an inspection first')
        with self.assertRaisesMessage(ValidationError, 'already took place'):
            request_inspection(self.req, self.handyman, 'Again')

    def test_both_pages_agree(self):
        jobs = reverse('dashboard:job_requests')
        self.assertContains(self.client.get(jobs), 'Request inspection')
        request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        self.assertNotContains(self.client.get(jobs), 'Request inspection')
        self.assertNotContains(self.page(), 'Request an inspection first')


class ReviewFixTests(InspectionBase):
    """Points from the first review: fee check on confirm, slot start, partial refunds, refund when not needed,
    who acts next, manual invoice deadline, customer told, fee after the migration."""

    def setUp(self):
        super().setUp()
        self.inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(self.inspection, self.customer, True)
        self.visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate() + timedelta(days=1), slot='afternoon', notes='', actor=self.admin)

    def fresh(self):
        self.visit.refresh_from_db()
        return self.visit

    def stage(self):
        return stage_of(ServiceRequest.objects.get(pk=self.req.pk))

    def at(self, day, hour, minute=0):
        """Pretend it is this local time."""
        return mock.patch('django.utils.timezone.now', return_value=timezone.make_aware(datetime.combine(day, time(hour, minute))))

    def test_confirm_refuses_an_unpaid_fee_even_outside_the_admin_page(self):
        respond_to_appointment(self.visit, self.customer, True)
        with self.assertRaisesMessage(ValidationError, 'paid in full'):
            confirm_appointment(self.visit, self.admin)
        pay_fee(self.req, self.admin, clear=False)              # reported only
        with self.assertRaises(ValidationError):
            confirm_appointment(self.visit, self.admin)
        self.assertEqual(self.fresh().status, Appointment.STATUS_PENDING)
        self.req.invoices.get().payments.update(status='cleared')
        Invoice.objects.filter(request=self.req).update(status=Invoice.PAID)
        confirm_appointment(self.visit, self.admin)
        self.assertEqual(self.fresh().status, Appointment.STATUS_CONFIRMED)

    def test_visit_done_only_from_the_slot_start(self):
        respond_to_appointment(self.visit, self.customer, True)
        pay_fee(self.req, self.admin)
        confirm_appointment(self.visit, self.admin)
        day = self.visit.appointment_date
        for hour, minute in ((9, 11), (12, 59)):
            with self.at(day, hour, minute):
                self.assertFalse(can_complete_inspection(self.fresh()))
                with self.assertRaisesMessage(ValidationError, '13:00'):
                    complete_inspection(self.visit, self.handyman)
                with self.assertRaises(ValidationError):
                    complete_inspection(self.visit, self.admin)
        with self.at(day, 13, 0):
            complete_inspection(self.visit, self.handyman)
        self.assertEqual(self.fresh().status, Appointment.STATUS_COMPLETED)

    def test_morning_slot_starts_at_nine(self):
        # bookings/slots.py: the morning slot starts at 09:00, as customers are told (decision D16)
        Appointment.objects.filter(pk=self.visit.pk).update(time_slot='morning', status='confirmed')
        day = self.visit.appointment_date
        with self.at(day, 8, 59):
            self.assertFalse(can_complete_inspection(self.fresh()))
        with self.at(day, 9, 0):
            self.assertTrue(can_complete_inspection(self.fresh()))

    def test_partly_refunded_fee_does_not_count_as_paid(self):
        respond_to_appointment(self.visit, self.customer, True)
        invoice = pay_fee(self.req, self.admin)
        Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0], amount=100)
        with self.assertRaises(ValidationError):
            confirm_appointment(self.visit, self.admin)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('accounts_admin:appointment_detail', args=[self.visit.pk]))
        self.assertContains(page, 'partly refunded')
        self.assertEqual(self.stage().waiting_on, 'Admin')
        cancel_appointment(self.visit, self.admin, 'Customer away')
        with self.assertRaisesMessage(ValidationError, 'refunded'):
            create_appointment_proposal(service_request=self.req, handyman=self.handyman, appointment_type='inspection',
                                        day=timezone.localdate() + timedelta(days=3), slot='morning', notes='', actor=self.admin)
        Refund.objects.update(status=Refund.CANCELLED)                 # refund recorded by mistake
        create_appointment_proposal(service_request=self.req, handyman=self.handyman, appointment_type='inspection',
                                    day=timezone.localdate() + timedelta(days=3), slot='morning', notes='', actor=self.admin)

    def test_paid_visit_cancelled_then_quote_asks_for_a_refund(self):
        respond_to_appointment(self.visit, self.customer, True)
        pay_fee(self.req, self.admin)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.submit()
        self.assertEqual(InspectionRequest.objects.get().status, InspectionRequest.CLOSED)
        self.assertEqual(Notification.objects.filter(recipient=self.admin, title='Refund the inspection fee').count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.customer, title='Inspection fee refund').count(), 1)
        self.assertFalse(Notification.objects.filter(recipient=self.customer, title='Inspection not needed').exists())

    def test_reported_transfer_also_asks_for_a_refund(self):
        respond_to_appointment(self.visit, self.customer, True)
        pay_fee(self.req, self.admin, clear=False)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.submit()
        note = Notification.objects.get(recipient=self.admin, title='Check the inspection fee transfer')
        report = self.req.invoices.get().payments.get()
        self.assertEqual(note.url, reverse('payments:invoice_record_payment', args=[report.invoice_id]) + f'?submission={report.pk}')
        self.assertFalse(Notification.objects.filter(title='Refund the inspection fee').exists())
        told = Notification.objects.get(recipient=self.customer, title='Inspection fee transfer').message
        self.assertIn('once it is confirmed', told)
        self.assertNotIn('will be refunded.', told.split('once it is confirmed')[0])
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(note.url).status_code, 200)

    def test_refunded_fee_needs_no_new_refund(self):
        respond_to_appointment(self.visit, self.customer, True)
        invoice = pay_fee(self.req, self.admin)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0], amount=invoice.total_amount)
        self.submit()
        self.assertFalse(Notification.objects.filter(title='Refund the inspection fee').exists())

    def test_unpaid_cancelled_visit_then_quote_tells_customer_not_needed(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.submit()
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title='Inspection not needed').exists())
        self.assertFalse(Notification.objects.filter(title='Refund the inspection fee').exists())

    def test_waiting_on_follows_each_step(self):
        self.assertEqual(self.stage().waiting_on, 'Customer')          # answer the date
        respond_to_appointment(self.visit, self.customer, False)
        self.assertEqual(self.stage().waiting_on, 'Admin')             # propose another date
        propose_reschedule(self.visit, day=self.visit.appointment_date, slot='afternoon', notes='', actor=self.admin)
        respond_to_appointment(self.fresh(), self.customer, True)
        self.assertEqual(self.stage().waiting_on, 'Customer')          # pay
        pay_fee(self.req, self.admin, clear=False)
        self.assertEqual(self.stage().waiting_on, 'Admin')             # check the transfer
        Invoice.objects.filter(request=self.req).update(status=Invoice.PAID)
        self.req.invoices.get().payments.update(status='cleared')
        self.assertEqual(self.stage().waiting_on, 'Admin')             # confirm
        confirm_appointment(self.fresh(), self.admin)
        self.assertEqual(self.stage().waiting_on, 'Handyman')          # visit, then mark done

    def test_manual_invoice_deadline_not_after_the_visit(self):
        self.req.invoices.get().cancel(self.admin)
        self.client.force_login(self.admin)
        url = reverse('payments:inspection_invoice_issue', args=[self.req.pk])
        late = (self.visit.appointment_date + timedelta(days=1)).isoformat()
        self.assertContains(self.client.post(url, {'reason': 'Pipe', 'due_date': late}), 'cannot be after the visit')
        self.client.post(url, {'reason': 'Pipe', 'due_date': self.visit.appointment_date.isoformat()})
        self.assertEqual(self.req.invoices.exclude(status=Invoice.CANCELLED).count(), 1)

    def test_migration_copies_the_fee_from_the_invoice(self):
        from importlib import import_module
        from django.apps import apps
        migration = import_module('bookings.migrations.0011_inspection_customer_answer')
        Invoice.objects.filter(request=self.req).update(total_amount=650)
        InspectionRequest.objects.update(fee=None)
        migration.fee_from_invoice(apps, None)
        self.assertEqual(str(InspectionRequest.objects.get().fee), '650.00')


class RefundFollowUpTests(InspectionBase):
    """Second review: the admin's refund link, and what the customer's invoice page says after a cancelled visit."""

    def setUp(self):
        super().setUp()
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(inspection, self.customer, True)
        self.visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate() + timedelta(days=1), slot='morning', notes='', actor=self.admin)
        respond_to_appointment(self.visit, self.customer, True)
        self.invoice = pay_fee(self.req, self.admin)
        self.page = reverse('payments:invoice_detail', args=[self.invoice.pk])

    def says(self):
        self.client.force_login(self.customer)
        return self.client.get(self.page)

    def refund(self, status='pending', amount=None):
        return Refund.objects.create(invoice=self.invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0],
                                     amount=amount or self.invoice.total_amount, status=status)

    def test_admin_link_opens_the_refund_page_and_customers_cannot(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.submit()
        note = Notification.objects.get(recipient=self.admin, title='Refund the inspection fee')
        self.assertEqual(note.url, reverse('payments:refund_create', args=[self.invoice.pk]))
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(note.url).status_code, 200)
        self.client.force_login(self.customer)
        self.assertNotEqual(self.client.get(note.url).status_code, 200)
        told = Notification.objects.get(recipient=self.customer, title='Inspection fee refund')
        self.assertEqual(self.client.get(told.url).status_code, 200)

    def test_page_while_the_visit_is_on(self):
        self.assertContains(self.says(), 'The visit is confirmed once the date is agreed.')
        confirm_appointment(self.visit, self.admin)
        self.assertContains(self.says(), 'Paid. The visit is confirmed.')

    def test_page_after_the_visit(self):
        confirm_appointment(self.visit, self.admin)
        Appointment.objects.filter(pk=self.visit.pk).update(appointment_date=timezone.localdate() - timedelta(days=1))
        complete_inspection(self.visit, self.handyman)
        self.assertContains(self.says(), 'Paid. The visit is done.')

    def test_cancelled_visit_kept_for_a_new_one(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        r = self.says()
        self.assertContains(r, 'Your payment is kept for a new visit')
        self.assertNotContains(r, 'The visit is confirmed')

    def test_cancelled_visit_not_needed_then_refunded(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.submit()
        self.assertContains(self.says(), 'your payment will be refunded')
        self.assertContains(self.says(), 'Refund due')
        refund = self.refund()
        self.assertContains(self.says(), 'Your refund is being processed.')
        Refund.objects.filter(pk=refund.pk).update(status=Refund.COMPLETED)
        self.assertContains(self.says(), 'Your payment was refunded.')

    def test_partly_refunded(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.refund(status='completed', amount=100)
        self.assertContains(self.says(), 'Part of your payment was refunded.')

    def test_cancelled_refund_does_not_count(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.refund(status='cancelled')
        self.assertContains(self.says(), 'Your payment is kept for a new visit')

    def test_new_visit_reuses_the_payment(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate() + timedelta(days=4), slot='morning', notes='', actor=self.admin)
        self.assertEqual(visit.service_request_id, self.req.pk)
        self.assertContains(self.says(), 'The visit is confirmed once the date is agreed.')


class StuckStateTests(InspectionBase):
    """Own check after the second review: refunded fee, cancelled visit with a reported transfer, old links."""

    def setUp(self):
        super().setUp()
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(inspection, self.customer, True)
        self.visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate() + timedelta(days=2), slot='morning', notes='', actor=self.admin)
        respond_to_appointment(self.visit, self.customer, True)

    def refunded(self):
        invoice = pay_fee(self.req, self.admin)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0],
                              amount=invoice.total_amount, status=Refund.COMPLETED)
        return invoice

    def test_refunded_fee_is_not_offered_for_scheduling(self):
        self.refunded()
        self.client.force_login(self.admin)
        page = self.client.get(reverse('bookings:admin_request_detail', args=[self.req.pk]))
        self.assertNotContains(page, 'Schedule Inspection')
        self.assertContains(page, 'The inspection fee was refunded')
        url = reverse('accounts_admin:appointment_schedule', args=['inspection'])
        self.assertEqual(self.client.get(url).context['page']['requests'], [])
        self.assertContains(self.client.get(url, {'request': self.req.pk}), 'The inspection fee was refunded')
        stage = stage_of(ServiceRequest.objects.get(pk=self.req.pk))
        self.assertEqual((stage.key, stage.waiting_on), (ASSIGNED, 'Handyman'))

    def test_refunded_fee_on_the_handyman_and_customer_pages(self):
        self.refunded()
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(reverse('dashboard:job_requests')), 'The fee was refunded, so there will be no visit.')
        self.assertEqual(self.client.get(reverse('dashboard:assigned_jobs')).context['current'].inspection_text,
                         'Not needed (fee refunded)')
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('customer_portal:request_submitted', args=[self.req.pk])),
                            'The fee was refunded, so there will be no visit.')
        self.submit()                                           # the handyman can still quote
        self.assertTrue(self.req.quotations.exists())

    def test_partly_refunded_fee_is_not_offered_either(self):
        invoice = pay_fee(self.req, self.admin)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0], amount=100)
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(reverse('bookings:admin_request_detail', args=[self.req.pk])),
                               'Schedule Inspection')

    def test_paid_fee_without_a_refund_can_still_be_scheduled(self):
        pay_fee(self.req, self.admin)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('bookings:admin_request_detail', args=[self.req.pk])),
                            'Schedule Inspection')

    def test_cancelled_visit_with_a_reported_transfer(self):
        pay_fee(self.req, self.admin, clear=False)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        invoice = Invoice.objects.get(request=self.req)
        self.client.force_login(self.customer)
        url = reverse('payments:invoice_detail', args=[invoice.pk])
        page = self.client.get(url)
        self.assertContains(page, 'We are checking the transfer you reported')
        self.assertNotContains(page, 'The visit is confirmed once')
        self.assertIsNone(page.context['form'])
        self.client.post(url, {'amount': '500', 'date_sent': timezone.localdate().isoformat(), 'reference': 'AGAIN'})
        self.assertEqual(invoice.payments.count(), 1)               # no second report saved

    def test_open_visit_still_takes_a_transfer_report(self):
        invoice = Invoice.objects.get(request=self.req)
        self.client.force_login(self.customer)
        self.assertIsNotNone(self.client.get(reverse('payments:invoice_detail', args=[invoice.pk])).context['form'])

    def test_old_link_to_a_cancelled_fee_goes_to_the_request(self):
        cancel_appointment(self.visit, self.admin, 'Customer away')
        note = Notification.objects.get(recipient=self.customer, title='Inspection fee ready to pay')
        self.client.force_login(self.customer)
        r = self.client.get(note.url, follow=True)
        self.assertEqual(r.redirect_chain[-1][0], reverse('customer_portal:request_submitted', args=[self.req.pk]))
        self.assertContains(r, 'was cancelled with its visit')
        other = User.objects.create_user('c9', password='x', role='customer')
        self.client.force_login(other)
        self.assertEqual(self.client.get(note.url).status_code, 404)    # still only the customer's own


class PaymentBoxTests(InspectionBase):
    """After the merge review: How to pay only while the fee is still to be paid for an open visit."""

    def setUp(self):
        super().setUp()
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(inspection, self.customer, True)
        self.visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate() + timedelta(days=2), slot='morning', notes='', actor=self.admin)
        self.invoice = Invoice.objects.get(request=self.req)
        self.page = reverse('payments:invoice_detail', args=[self.invoice.pk])

    def open(self):
        self.client.force_login(self.customer)
        return self.client.get(self.page)

    def refund(self, status, amount=None):
        Refund.objects.create(invoice=self.invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0],
                              amount=amount or self.invoice.total_amount, status=status)

    def test_how_to_pay_while_unpaid(self):
        r = self.open()
        self.assertContains(r, 'How to pay')
        self.assertContains(r, 'Pay before')

    def test_paid_shows_payment_not_how_to_pay(self):
        pay_fee(self.req, self.admin)
        r = self.open()
        self.assertNotContains(r, 'How to pay')
        self.assertNotContains(r, 'Pay before')
        self.assertContains(r, '<h2>Payment</h2>', html=False)

    def test_refund_in_progress_then_done(self):
        pay_fee(self.req, self.admin)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.refund(Refund.PENDING)
        r = self.open()
        self.assertNotContains(r, 'How to pay')
        self.assertContains(r, '<h2>Refund</h2>', html=False)
        self.assertContains(r, 'Refund being processed')
        Refund.objects.update(status=Refund.COMPLETED)
        r = self.open()
        self.assertContains(r, 'Refunded')
        self.assertNotContains(r, 'Refund being processed')

    def test_refund_due_and_part_refund(self):
        pay_fee(self.req, self.admin)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        self.submit()
        r = self.open()
        self.assertContains(r, '<h2>Refund</h2>', html=False)
        self.assertNotContains(r, 'Pay before')
        self.refund(Refund.COMPLETED, amount=100)
        self.assertContains(self.open(), 'MUR 100.00')

    def test_transfer_being_checked_after_cancel(self):
        pay_fee(self.req, self.admin, clear=False)
        cancel_appointment(self.visit, self.admin, 'Customer away')
        r = self.open()
        self.assertNotContains(r, 'How to pay')
        self.assertContains(r, 'Transfer being checked')


class InspectionListBadgeTests(InspectionBase):
    """The customer's invoice list shows the inspection fee's real state."""

    def test_refunded_inspection_fee_in_the_list(self):
        inspection = request_inspection(self.req, self.handyman, 'Pipe is behind the wall')
        answer_inspection(inspection, self.customer, True)
        visit = create_appointment_proposal(
            service_request=self.req, handyman=self.handyman, appointment_type='inspection',
            day=timezone.localdate() + timedelta(days=2), slot='morning', notes='', actor=self.admin)
        self.client.force_login(self.customer)
        listing = reverse('payments:my_invoices')
        self.assertContains(self.client.get(listing), 'due ')
        invoice = pay_fee(self.req, self.admin)
        page = self.client.get(listing).content.decode()
        self.assertNotIn('due ', page)
        cancel_appointment(visit, self.admin, 'Customer away')
        Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.REASON_CHOICES[0][0],
                              amount=invoice.total_amount, status=Refund.COMPLETED)
        page = self.client.get(listing).content.decode()
        self.assertIn('>Refunded<', page)
        self.assertNotIn('>Paid<', page)
