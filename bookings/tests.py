from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile, User
from jobs.models import Job
from notifications.models import Notification
from payments.models import Invoice, Payment, Quotation
from payments.subscriptions import HandymanSubscription
from services.models import ServiceArea, ServiceCategory

from .models import Appointment, AppointmentEvent, InspectionRequest, ServiceRequest, ServiceRequestAssignment
from .services import (
    can_choose_another, cancel_appointment, confirm_appointment, create_appointment_proposal, send_request,
    decline_request, forward_request, propose_reschedule, respond_to_appointment,
    respond_to_assignment, service_payment_readiness,
)


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class BookingWorkflowTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user('customer', password='pw', role='customer', email='customer@example.com')
        self.other_customer = User.objects.create_user('other', password='pw', role='customer')
        self.handyman = User.objects.create_user('handyman', password='pw', role='handyman')
        self.other_handyman = User.objects.create_user('handyman2', password='pw', role='handyman')
        self.admin = User.objects.create_user('admin', password='pw', role='admin', is_staff=True)
        self.request = self.make_request()

    def make_eligible(self, *handymen):
        category = ServiceCategory.objects.get_or_create(name='Plumbing')[0]
        area = ServiceArea.objects.get_or_create(name='Moka')[0]
        for handyman in handymen:
            profile = HandymanProfile.objects.create(user=handyman, status=HandymanProfile.STATUS_ACTIVE)
            profile.categories.add(category)
            profile.service_areas.add(area)
            HandymanSubscription.objects.create(handyman=handyman, expires_on=timezone.localdate() + timedelta(days=30))

    def make_request(self, **overrides):
        values = {
            'customer': self.customer,
            'chosen_handyman': self.handyman,
            'service_category': 'Plumbing',
            'problem_description': 'Repair a leaking sink',
            'service_address': '1 Main Street',
            'contact_name': 'Customer',
            'contact_phone': '555-0100',
            'contact_email': 'customer@example.com',
            'status': ServiceRequest.STATUS_SUBMITTED,
        }
        values.update(overrides)
        return ServiceRequest.objects.create(**values)

    def accepted_assignment(self, service_request=None, handyman=None):
        return ServiceRequestAssignment.objects.create(
            service_request=service_request or self.request,
            handyman=handyman or self.handyman,
            status=ServiceRequestAssignment.STATUS_ACCEPTED,
            sent_by=self.admin,
        )

    def accepted_inspection(self, service_request=None):
        """The handyman asked for an inspection and the customer accepted it."""
        return InspectionRequest.objects.create(service_request=service_request or self.request, handyman=self.handyman,
                                                reason='Site visit', status=InspectionRequest.ACCEPTED)

    def pay_inspection_fee(self, service_request):
        fee = Invoice.objects.get(request=service_request, invoice_type=Invoice.INSPECTION, status=Invoice.ISSUED)
        fee.record_payment(self.admin, amount=fee.total_amount, date_received=timezone.localdate(),
                           method='bank_transfer', clear=True)

    def paid_labour_quote(self, service_request=None):
        sr = service_request or self.request
        quote = Quotation.objects.create(
            request=sr, quotation_type=Quotation.LABOUR,
            work_description='Labour', total_amount=Decimal('100.00'),
            status=Quotation.ACCEPTED, created_by=self.admin,
        )
        Payment.objects.create(
            quotation=quote, amount=quote.total_amount,
            date_received=timezone.localdate(), method='bank_transfer', recorded_by=self.admin,
        )
        return quote

    def test_customer_can_submit_and_only_see_own_requests(self):
        self.make_eligible(self.handyman)
        self.client.force_login(self.customer)
        response = self.client.post(reverse('bookings:create_request'), {
            'service_category': 'Electrical',
            'problem_description': 'A socket is broken',
            'service_address': '2 Main Street',
            'contact_name': 'Customer',
            'contact_phone': '555-0100',
            'contact_email': 'customer@example.com',
            'chosen_handyman': self.handyman.pk,
        })
        created = ServiceRequest.objects.get(service_category='Electrical')
        self.assertRedirects(response, reverse('customer_portal:request_submitted', args=[created.pk]) + '?sent=1')
        self.assertEqual(created.customer, self.customer)
        self.assertTrue(created.reference.startswith('SR-'))
        self.assertEqual(created.status, ServiceRequest.STATUS_SUBMITTED)

        private_request = self.make_request(customer=self.other_customer)
        self.assertEqual(self.client.get(reverse('bookings:my_request_detail', args=[private_request.pk])).status_code, 404)

    def test_roles_are_required_for_customer_and_handyman_pages(self):
        self.client.force_login(self.handyman)
        self.assertEqual(self.client.get(reverse('bookings:my_requests')).status_code, 403)
        # Appointment notifications link here, so the handyman lands on a page of their own portal
        self.assertRedirects(self.client.get(reverse('bookings:my_appointments')), reverse('dashboard:assigned_jobs'))
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse('bookings:handyman_requests')).status_code, 403)

    def test_forward_and_handyman_response_update_request_and_notify(self):
        assignment = forward_request(self.request, self.admin)
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, ServiceRequest.STATUS_ASSIGNED)
        self.assertEqual(assignment.status, ServiceRequestAssignment.STATUS_SENT)
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, notification_type='service_request').exists())

        respond_to_assignment(assignment, self.handyman, True, 'I can take this job')
        self.request.refresh_from_db()
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, ServiceRequestAssignment.STATUS_ACCEPTED)
        self.assertEqual(assignment.response_note, 'I can take this job')
        self.assertEqual(self.request.status, ServiceRequest.STATUS_ASSIGNED)
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title__contains='accepted').exists())
        with self.assertRaises(ValidationError):
            respond_to_assignment(assignment, self.handyman, False)

    def test_decline_allows_customer_to_choose_a_different_handyman(self):
        self.make_eligible(self.handyman, self.other_handyman)
        assignment = forward_request(self.request, self.admin)
        respond_to_assignment(assignment, self.handyman, False, 'Unavailable')
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title='Choose another handyman').exists())
        self.client.force_login(self.customer)
        url = reverse('customer_portal:request_submitted', args=[self.request.pk])
        self.assertRedirects(self.client.get(reverse('bookings:my_request_detail', args=[self.request.pk])), url)
        self.assertContains(self.client.get(url), 'handyman declined your request')
        self.assertEqual([c['name'] for c in self.client.get(url).context['handymen']], ['handyman2'])
        response = self.client.post(reverse('bookings:choose_handyman', args=[self.request.pk]), {
            'handyman': self.other_handyman.pk, 'region': 'Moka',
        })
        self.assertRedirects(response, url + '#choose')
        self.request.refresh_from_db()
        self.assertEqual(self.request.chosen_handyman, self.other_handyman)
        self.assertEqual(self.request.status, ServiceRequest.STATUS_SUBMITTED)
        offer = ServiceRequestAssignment.objects.get(service_request=self.request, handyman=self.other_handyman)
        self.assertEqual(offer.status, ServiceRequestAssignment.STATUS_SENT)
        self.assertIsNone(offer.sent_by)

    def test_unanswered_offer_can_be_replaced_only_after_24_hours(self):
        self.make_eligible(self.handyman, self.other_handyman)
        first = send_request(self.request)
        self.client.force_login(self.customer)
        choose = reverse('bookings:choose_handyman', args=[self.request.pk])
        data = {'handyman': self.other_handyman.pk, 'region': 'Moka'}
        self.assertFalse(can_choose_another(self.request))
        self.client.post(choose, data)
        self.assertEqual(ServiceRequestAssignment.objects.count(), 1)

        ServiceRequestAssignment.objects.filter(pk=first.pk).update(sent_at=timezone.now() - timedelta(hours=25))
        self.assertTrue(can_choose_another(self.request))
        listing = self.client.get(reverse('customer_portal:requests'))
        self.assertContains(listing, 'Choose another handyman')
        self.client.post(choose, data)
        first.refresh_from_db()
        self.assertEqual(first.status, ServiceRequestAssignment.STATUS_WITHDRAWN)
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title='Request withdrawn').exists())
        self.assertEqual(ServiceRequestAssignment.objects.get(handyman=self.other_handyman).status,
                         ServiceRequestAssignment.STATUS_SENT)
        with self.assertRaises(ValidationError):
            respond_to_assignment(first, self.handyman, True)

    def test_sidebar_job_requests_page_lists_and_answers_real_requests(self):
        self.make_eligible(self.handyman)
        offer = send_request(self.request)
        note = Notification.objects.get(recipient=self.handyman, title='New service request')
        self.assertEqual(note.url, reverse('dashboard:job_requests'))
        self.client.force_login(self.handyman)
        self.assertRedirects(self.client.get(reverse('bookings:handyman_requests')), reverse('dashboard:job_requests'))
        page = self.client.get(reverse('dashboard:job_requests'))
        self.assertEqual([a.service_request.reference for a in page.context['new']], [self.request.reference])
        self.assertContains(page, 'Job Requests')
        response = self.client.post(reverse('bookings:handyman_respond', args=[offer.pk]), {'action': 'accept'})
        self.assertRedirects(response, reverse('dashboard:job_requests'))
        page = self.client.get(reverse('dashboard:job_requests'))
        self.assertEqual(page.context['new'], [])
        self.assertEqual(page.context['answered'][0].status, ServiceRequestAssignment.STATUS_ACCEPTED)

    def test_customer_request_page_follows_the_handyman_answer(self):
        self.make_eligible(self.handyman)
        offer = send_request(self.request)
        url = reverse('customer_portal:request_submitted', args=[self.request.pk])
        self.client.force_login(self.customer)
        page = self.client.get(url)
        self.assertEqual(page.context['req']['status_label'], 'Submitted')              # request stage
        self.assertNotContains(page, 'Request submitted successfully')
        self.assertContains(self.client.get(url + '?sent=1'), 'Request submitted successfully')
        respond_to_assignment(offer, self.handyman, True)
        note = Notification.objects.get(recipient=self.customer, title='Handyman accepted your request')
        self.assertEqual(note.url, url)
        page = self.client.get(url)
        self.assertEqual(page.context['req']['status_label'], 'Assigned')
        self.assertEqual(page.context['banner']['title'], 'handyman accepted your request')
        self.assertEqual(page.context['steps'][1]['state'], 'done')
        self.assertContains(self.client.get(reverse('customer_portal:requests')), 'Assigned')

    def test_customer_request_page_follows_the_quotation(self):
        self.make_eligible(self.handyman)
        respond_to_assignment(send_request(self.request), self.handyman, True)
        quote = Quotation.objects.create(
            request=self.request, quotation_type=Quotation.LABOUR, work_description='Labour',
            total_amount=Decimal('100.00'), status=Quotation.SENT, sent_at=timezone.now(), created_by=self.admin,
        )
        url = reverse('customer_portal:request_submitted', args=[self.request.pk])
        self.client.force_login(self.customer)
        page = self.client.get(url)
        self.assertEqual(page.context['banner']['title'], 'Your quotation is ready')
        self.assertContains(page, reverse('payments:quotation_detail', args=[quote.pk]))
        Quotation.objects.filter(pk=quote.pk).update(status=Quotation.ACCEPTED)
        self.assertEqual(self.client.get(url).context['banner']['title'], 'Quotation accepted')

    def test_cancelled_and_declined_requests_change_heading_and_timeline(self):
        self.make_eligible(self.handyman, self.other_handyman)
        respond_to_assignment(send_request(self.request), self.handyman, False, 'Busy')
        url = reverse('customer_portal:request_submitted', args=[self.request.pk])
        self.client.force_login(self.customer)
        page = self.client.get(url)
        self.assertEqual(page.context['heading'], 'This handyman declined your request.')
        self.assertContains(page, 'Pick your region to see other Plumbing handymen')
        ServiceRequest.objects.filter(pk=self.request.pk).update(status=ServiceRequest.STATUS_CANCELLED)
        page = self.client.get(url)
        self.assertEqual(page.context['heading'], 'This request was cancelled.')
        steps = page.context['steps']
        self.assertEqual(steps[-1]['title'], 'Request cancelled')
        self.assertFalse([s for s in steps if s['state'] in ('now', 'todo')])
        self.assertNotContains(page, 'Confirm your appointment')

    def test_accepted_requests_appear_on_assigned_jobs_with_next_step(self):
        from payments.models import LabourEstimate
        self.make_eligible(self.handyman)
        offer = send_request(self.request)
        self.client.force_login(self.handyman)
        url = reverse('dashboard:assigned_jobs')
        self.assertEqual(self.client.get(url).context['works'], [])
        respond_to_assignment(offer, self.handyman, True)
        work = self.client.get(url).context['works'][0]
        self.assertEqual((work.sr, work.stage[0], work.step[0]), (self.request, 'Assigned', 'Send your quotation'))
        LabourEstimate.objects.create(request=self.request, handyman=self.handyman, amount=1000,
                                      breakdown='Fix leak')
        work = self.client.get(url).context['works'][0]
        self.assertEqual((work.stage[0], work.step[0]), ('Quoting', 'Estimate with the admin'))

    def test_send_refuses_an_ineligible_handyman(self):
        with self.assertRaises(ValidationError):
            send_request(self.request)
        self.assertFalse(ServiceRequestAssignment.objects.exists())

    def test_ineligible_handyman_can_decline_but_not_accept(self):
        assignment = forward_request(self.request, self.admin)
        self.client.force_login(self.handyman)
        respond = reverse('bookings:handyman_respond', args=[assignment.pk])
        self.client.post(respond, {'action': 'accept'})
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, ServiceRequestAssignment.STATUS_SENT)
        self.client.post(respond, {'action': 'reject'})
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, ServiceRequestAssignment.STATUS_REJECTED)

    def test_only_admin_can_forward_and_duplicate_forward_is_rejected(self):
        with self.assertRaises(ValidationError):
            forward_request(self.request, self.customer)
        assignment = forward_request(self.request, self.admin)
        with self.assertRaises(ValidationError):
            forward_request(self.request, self.admin)
        self.assertEqual(ServiceRequestAssignment.objects.filter(service_request=self.request).count(), 1)

    def test_admin_declines_request_before_a_handyman_has_it(self):
        with self.assertRaises(ValidationError):
            decline_request(self.request, self.customer)
        self.client.force_login(self.admin)
        response = self.client.post(reverse('bookings:admin_decline_request', args=[self.request.pk]),
                                    {'reason': 'Outside our service area'})
        self.assertRedirects(response, reverse('bookings:admin_request_detail', args=[self.request.pk]))
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, ServiceRequest.STATUS_CANCELLED)
        note = Notification.objects.get(recipient=self.customer, title='Request declined')
        self.assertIn('Outside our service area', note.message)
        # still allowed while the handyman has not answered; the offer is withdrawn
        sent = self.make_request()
        offer = forward_request(sent, self.admin)
        self.assertTrue(self.client.get(reverse('bookings:admin_request_detail', args=[sent.pk])).context['page']['decline_url'])
        decline_request(sent, self.admin)
        offer.refresh_from_db()
        self.assertEqual(offer.status, ServiceRequestAssignment.STATUS_WITHDRAWN)
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title='Request withdrawn').exists())
        # not once the handyman has accepted
        taken = self.make_request()
        self.accepted_assignment(taken)
        with self.assertRaises(ValidationError):
            decline_request(taken, self.admin)

    def test_admin_declines_after_handyman_rejects(self):
        assignment = forward_request(self.request, self.admin)
        respond_to_assignment(assignment, self.handyman, accept=False, note='Fully booked')
        self.client.force_login(self.admin)
        page = self.client.get(reverse('bookings:admin_request_detail', args=[self.request.pk])).context['page']
        self.assertTrue(page['decline_url'])
        decline_request(self.request, self.admin)
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, ServiceRequest.STATUS_CANCELLED)
        page = self.client.get(reverse('bookings:admin_request_detail', args=[self.request.pk])).context['page']
        self.assertEqual(page['response']['label'], 'Cancelled')
        self.assertEqual(page['response']['details'], 'The request was cancelled.')
        self.assertFalse(page['decline_url'])

    def test_decline_withdraws_a_stale_sent_assignment(self):
        assignment = forward_request(self.request, self.admin)
        # The request now points at another handyman while the first one still has it open
        ServiceRequest.objects.filter(pk=self.request.pk).update(
            chosen_handyman=self.other_handyman, status=ServiceRequest.STATUS_REVIEWING)
        decline_request(self.request, self.admin)
        assignment.refresh_from_db()
        self.assertEqual(assignment.status, ServiceRequestAssignment.STATUS_WITHDRAWN)
        with self.assertRaises(ValidationError):
            respond_to_assignment(assignment, self.handyman, accept=True)
        self.request.refresh_from_db()
        self.assertEqual(self.request.status, ServiceRequest.STATUS_CANCELLED)

    def test_appointment_proposal_requires_accepted_handyman_and_paid_quotes_for_service(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        with self.assertRaises(ValidationError):
            create_appointment_proposal(service_request=self.request, handyman=self.handyman,
                appointment_type=Appointment.TYPE_INSPECTION, day=tomorrow, slot='morning', notes='', actor=self.admin)
        self.accepted_assignment()
        with self.assertRaises(ValidationError):
            create_appointment_proposal(service_request=self.request, handyman=self.handyman,
                appointment_type=Appointment.TYPE_SERVICE, day=tomorrow, slot='morning', notes='', actor=self.admin)

        self.accepted_inspection()
        inspection = create_appointment_proposal(service_request=self.request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_INSPECTION, day=tomorrow, slot='morning', notes='', actor=self.admin)
        self.assertEqual(inspection.status, Appointment.STATUS_PENDING)
        self.assertTrue(inspection.events.filter(event_type=AppointmentEvent.CREATED).exists())
        self.paid_labour_quote()
        self.assertTrue(service_payment_readiness(self.request)['ready'])
        service = create_appointment_proposal(service_request=self.request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_SERVICE, day=tomorrow + timedelta(days=1), slot='afternoon', notes='', actor=self.admin)
        self.assertEqual(service.status, Appointment.STATUS_PENDING)

    def test_customer_response_is_owner_scoped_and_confirmation_creates_job(self):
        self.accepted_assignment()
        self.paid_labour_quote()
        appointment = create_appointment_proposal(service_request=self.request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_SERVICE, day=timezone.localdate() + timedelta(days=2),
            slot='morning', notes='Bring parts', actor=self.admin)
        with self.assertRaises(ValidationError):
            respond_to_appointment(appointment, self.other_customer, True)
        respond_to_appointment(appointment, self.customer, True)   # confirmed automatically
        appointment.refresh_from_db()
        self.assertIsNone(appointment.confirmed_by)
        self.request.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.STATUS_CONFIRMED)
        self.assertEqual(self.request.status, ServiceRequest.STATUS_BOOKED)
        job = Job.objects.get(service_request=self.request)
        self.assertEqual(job.customer, self.customer)
        self.assertEqual(job.handyman, self.handyman)
        self.assertEqual(job.due_date, appointment.appointment_date)
        self.assertTrue(appointment.events.filter(event_type=AppointmentEvent.CONFIRMED).exists())

    def test_admin_schedule_customer_accept_admin_confirm_routes(self):
        self.accepted_assignment()
        self.accepted_inspection()
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('accounts_admin:appointment_schedule', args=[Appointment.TYPE_INSPECTION]),
            {
                'request': self.request.pk,
                'handyman': self.handyman.pk,
                'date': (timezone.localdate() + timedelta(days=2)).isoformat(),
                'slot': 'morning',
                'notes': 'Inspect the leak',
            },
        )
        appointment = Appointment.objects.get(service_request=self.request)
        self.assertRedirects(response, reverse('accounts_admin:appointment_detail', args=[appointment.pk]))

        self.client.force_login(self.customer)
        response = self.client.post(reverse('bookings:appointment_respond', args=[appointment.pk]), {'action': 'accept'})
        self.assertRedirects(response, reverse('bookings:my_appointments'))

        # An inspection is confirmed only once its fee is paid (payments team's rule)
        fee = Invoice.objects.get(request=self.request, invoice_type=Invoice.INSPECTION)
        fee.record_payment(self.admin, amount=fee.total_amount, date_received=timezone.localdate(), method='bank_transfer', clear=True)
        self.client.force_login(self.admin)
        response = self.client.post(reverse('accounts_admin:appointment_confirm', args=[appointment.pk]))
        self.assertRedirects(response, reverse('accounts_admin:appointment_detail', args=[appointment.pk]) + '?confirmed=1')
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.STATUS_CONFIRMED)

    def test_a_slot_that_is_over_today_cannot_be_proposed(self):
        import datetime as dt
        from unittest import mock
        self.paid_request_for_handyman()
        evening = timezone.make_aware(dt.datetime.combine(timezone.localdate(), dt.time(19, 0)))
        with mock.patch('bookings.services.timezone.localtime', return_value=evening):
            with self.assertRaises(ValidationError):
                create_appointment_proposal(
                    service_request=self.request, handyman=self.handyman,
                    appointment_type=Appointment.TYPE_SERVICE, day=timezone.localdate(),
                    slot='afternoon', notes='', actor=self.handyman)

    def test_a_date_that_has_passed_cannot_be_accepted(self):
        self.paid_request_for_handyman()
        appointment = self.propose_as_handyman()
        Appointment.objects.filter(pk=appointment.pk).update(
            appointment_date=timezone.localdate() - timedelta(days=1))
        with self.assertRaises(ValidationError):
            respond_to_appointment(appointment, self.customer, True)
        appointment.refresh_from_db()
        self.assertEqual(appointment.customer_response, Appointment.CUSTOMER_PENDING)

    def paid_request_for_handyman(self):
        self.accepted_assignment()
        self.paid_labour_quote()

    def propose_as_handyman(self, days=2, slot='morning', handyman=None, **kw):
        return create_appointment_proposal(
            service_request=self.request, handyman=handyman or self.handyman,
            appointment_type=kw.pop('appointment_type', Appointment.TYPE_SERVICE),
            day=timezone.localdate() + timedelta(days=days), slot=slot, notes='', actor=handyman or self.handyman)

    def test_handyman_can_propose_the_service_date_once_paid(self):
        self.paid_request_for_handyman()
        appointment = self.propose_as_handyman()
        self.assertEqual(appointment.status, Appointment.STATUS_PENDING)
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title='Appointment proposal').exists())

    def test_handyman_proposal_is_limited_to_own_paid_service_appointment(self):
        self.accepted_assignment()
        with self.assertRaises(ValidationError):      # not paid yet
            self.propose_as_handyman()
        self.paid_labour_quote()
        with self.assertRaises(ValidationError):      # inspection stays with admin
            self.propose_as_handyman(appointment_type=Appointment.TYPE_INSPECTION)
        with self.assertRaises(ValidationError):      # another handyman
            self.propose_as_handyman(handyman=self.other_handyman)
        with self.assertRaises(ValidationError):      # the customer cannot propose
            create_appointment_proposal(service_request=self.request, handyman=self.handyman,
                appointment_type=Appointment.TYPE_SERVICE, day=timezone.localdate() + timedelta(days=2),
                slot='morning', notes='', actor=self.customer)

    def test_customer_accepting_books_the_job_without_admin(self):
        self.paid_request_for_handyman()
        appointment = self.propose_as_handyman()
        respond_to_appointment(appointment, self.customer, True)
        appointment.refresh_from_db()
        self.request.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.STATUS_CONFIRMED)
        self.assertEqual(self.request.status, ServiceRequest.STATUS_BOOKED)
        self.assertTrue(Job.objects.filter(service_request=self.request, handyman=self.handyman).exists())

    def test_clash_leaves_the_appointment_for_the_admin(self):
        self.paid_request_for_handyman()
        appointment = self.propose_as_handyman()
        other_request = self.make_request(customer=self.other_customer)
        Appointment.objects.create(
            service_request=other_request, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=appointment.appointment_date, time_slot=appointment.time_slot,
            status=Appointment.STATUS_CONFIRMED, customer_response=Appointment.CUSTOMER_ACCEPTED)
        respond_to_appointment(appointment, self.customer, True)
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.STATUS_PENDING)
        self.assertFalse(Job.objects.filter(service_request=self.request).exists())

    def test_inspection_is_not_confirmed_automatically(self):
        self.accepted_assignment()
        self.accepted_inspection()
        inspection = create_appointment_proposal(service_request=self.request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_INSPECTION, day=timezone.localdate() + timedelta(days=2),
            slot='morning', notes='', actor=self.admin)
        respond_to_appointment(inspection, self.customer, True)
        inspection.refresh_from_db()
        self.assertEqual(inspection.status, Appointment.STATUS_PENDING)

    def test_declined_date_can_be_replaced_by_the_handyman(self):
        self.paid_request_for_handyman()
        first = self.propose_as_handyman(days=2)
        respond_to_appointment(first, self.customer, False)
        second = self.propose_as_handyman(days=3, slot='afternoon')
        first.refresh_from_db()
        self.assertEqual(first.status, Appointment.STATUS_CANCELLED)
        respond_to_appointment(second, self.customer, True)
        second.refresh_from_db()
        self.assertEqual(second.status, Appointment.STATUS_CONFIRMED)

    def test_closed_requests_get_no_new_date(self):
        self.paid_request_for_handyman()
        for status in (ServiceRequest.STATUS_COMPLETED, ServiceRequest.STATUS_CANCELLED):
            ServiceRequest.objects.filter(pk=self.request.pk).update(status=status)
            with self.assertRaises(ValidationError):
                self.propose_as_handyman()

    def test_history_shows_the_active_appointment_not_the_cancelled_one(self):
        self.paid_request_for_handyman()
        first = self.propose_as_handyman(days=30)
        respond_to_appointment(first, self.customer, False)
        second = self.propose_as_handyman(days=10, slot='afternoon')
        respond_to_appointment(second, self.customer, True)
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_portal:history'))
        self.assertContains(page, second.reference)
        self.assertNotContains(page, first.reference)

    def test_handyman_and_customer_pages_for_the_date(self):
        self.paid_request_for_handyman()
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(reverse('dashboard:assigned_jobs')), 'Propose a date')
        day = (timezone.localdate() + timedelta(days=2)).isoformat()
        self.client.post(reverse('dashboard:propose_date', args=[self.request.pk]),
                         {'date': day, 'slot': 'morning', 'notes': 'Bring a ladder'})
        appointment = Appointment.objects.get(service_request=self.request)
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_portal:appointments'))
        self.assertContains(page, 'Accept date')
        self.assertContains(page, 'is-primary')
        self.assertContains(page, 'Bring a ladder')
        self.assertContains(page, appointment.reference)
        self.client.post(reverse('customer_portal:appointment_respond', args=[appointment.pk]), {'action': 'accept'})
        appointment.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.STATUS_CONFIRMED)
        
    def test_handyman_cannot_propose_a_slot_he_is_already_booked_in(self):
        self.paid_request_for_handyman()
        day = timezone.localdate() + timedelta(days=2)
        other_request = self.make_request(customer=self.other_customer)
        Appointment.objects.create(
            service_request=other_request, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=day, time_slot='morning',
            status=Appointment.STATUS_CONFIRMED, customer_response=Appointment.CUSTOMER_ACCEPTED)
        with self.assertRaisesMessage(ValidationError, 'You already have a booking in this slot.'):
            self.propose_as_handyman(days=2, slot='morning')
        self.assertTrue(self.propose_as_handyman(days=2, slot='afternoon').pk)

    def test_pending_proposal_for_another_request_also_blocks_the_slot(self):
        self.paid_request_for_handyman()
        day = timezone.localdate() + timedelta(days=2)
        other_request = self.make_request(customer=self.other_customer)
        Appointment.objects.create(
            service_request=other_request, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=day, time_slot='morning',
            status=Appointment.STATUS_PENDING, customer_response=Appointment.CUSTOMER_PENDING)
        with self.assertRaisesMessage(ValidationError, 'You already have a booking in this slot.'):
            self.propose_as_handyman(days=2, slot='morning')
        Appointment.objects.filter(service_request=other_request).update(
            customer_response=Appointment.CUSTOMER_REJECTED)
        self.assertTrue(self.propose_as_handyman(days=2, slot='morning').pk)

    def test_date_must_be_within_three_months(self):
        self.paid_request_for_handyman()
        with self.assertRaisesMessage(ValidationError, 'within the next 3 months'):
            self.propose_as_handyman(days=400)

    def test_reschedule_notification_opens_the_right_page_for_each_role(self):
        self.paid_request_for_handyman()
        appointment = self.propose_as_handyman()
        respond_to_appointment(appointment, self.customer, True)
        propose_reschedule(appointment, day=timezone.localdate() + timedelta(days=5), slot='afternoon',
                           notes='', actor=self.admin)
        note = Notification.objects.get(recipient=self.handyman, title='Appointment time changed')
        self.assertEqual(note.url, reverse('dashboard:assigned_jobs'))
        note = Notification.objects.get(recipient=self.customer, title='Appointment time changed')
        self.assertEqual(note.url, reverse('customer_portal:appointments'))

    def test_other_customer_cannot_answer_the_date(self):
        self.paid_request_for_handyman()
        appointment = self.propose_as_handyman()
        self.client.force_login(self.other_customer)
        response = self.client.post(reverse('customer_portal:appointment_respond', args=[appointment.pk]),
                                    {'action': 'accept'})
        self.assertEqual(response.status_code, 404)

    def test_service_confirmation_requires_paid_labour_and_material_quotes(self):
        self.accepted_assignment()
        quote = Quotation.objects.create(
            request=self.request, quotation_type=Quotation.LABOUR,
            work_description='Labour', total_amount=Decimal('100.00'),
            status=Quotation.ACCEPTED, created_by=self.admin,
        )
        appointment = Appointment.objects.create(
            service_request=self.request, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=timezone.localdate() + timedelta(days=2), time_slot='morning',
            customer_response=Appointment.CUSTOMER_ACCEPTED,
        )
        with self.assertRaises(ValidationError):
            confirm_appointment(appointment, self.admin)
        Payment.objects.create(quotation=quote, amount=quote.total_amount,
            date_received=timezone.localdate(), method='bank_transfer', recorded_by=self.admin)
        material = Quotation.objects.create(
            request=self.request, quotation_type=Quotation.MATERIAL,
            work_description='Materials', total_amount=Decimal('50.00'),
            status=Quotation.ACCEPTED, created_by=self.admin,
        )
        with self.assertRaises(ValidationError):
            confirm_appointment(appointment, self.admin)
        Payment.objects.create(quotation=material, amount=material.total_amount,
            date_received=timezone.localdate(), method='bank_transfer', recorded_by=self.admin)
        confirm_appointment(appointment, self.admin)

    def test_confirm_rejects_unaccepted_customer_response_and_slot_conflict(self):
        self.accepted_assignment()
        self.accepted_inspection()
        day = timezone.localdate() + timedelta(days=3)
        first = create_appointment_proposal(service_request=self.request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_INSPECTION, day=day, slot='morning', notes='', actor=self.admin)
        with self.assertRaises(ValidationError):
            confirm_appointment(first, self.admin)
        respond_to_appointment(first, self.customer, True)
        self.pay_inspection_fee(self.request)
        confirm_appointment(first, self.admin)

        second_request = self.make_request(customer=self.other_customer, chosen_handyman=self.handyman)
        self.accepted_assignment(second_request)
        self.accepted_inspection(second_request)
        second = create_appointment_proposal(service_request=second_request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_INSPECTION, day=day, slot='morning', notes='', actor=self.admin)
        respond_to_appointment(second, self.other_customer, True)
        self.pay_inspection_fee(second_request)          # so only the slot clash stops it
        with self.assertRaises(ValidationError):
            confirm_appointment(second, self.admin)

    def test_on_hold_job_prevents_appointment_cancellation_and_rescheduling(self):
        appointment = Appointment.objects.create(
            service_request=self.request, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=timezone.localdate() + timedelta(days=2), time_slot='morning',
            status=Appointment.STATUS_CONFIRMED, customer_response=Appointment.CUSTOMER_ACCEPTED)
        job = Job.objects.create(service_request=self.request, customer=self.customer, handyman=self.handyman,
                                 status=Job.ON_HOLD, waiting_on='customer_decision')
        with self.assertRaises(ValidationError):
            cancel_appointment(appointment, self.admin, 'Change of plan')
        with self.assertRaises(ValidationError):
            propose_reschedule(appointment, day=timezone.localdate() + timedelta(days=3),
                               slot='afternoon', notes='', actor=self.admin)
        appointment.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(appointment.status, Appointment.STATUS_CONFIRMED)
        self.assertEqual(job.status, Job.ON_HOLD)

    def test_cancellation_requires_reason_and_reschedule_requires_future_slot(self):
        self.accepted_assignment()
        self.accepted_inspection()
        appointment = create_appointment_proposal(service_request=self.request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_INSPECTION, day=timezone.localdate() + timedelta(days=4),
            slot='morning', notes='', actor=self.admin)
        with self.assertRaises(ValidationError):
            cancel_appointment(appointment, self.admin, '')
        cancelled = cancel_appointment(appointment, self.admin, 'Customer requested cancellation')
        self.assertEqual(cancelled.status, Appointment.STATUS_CANCELLED)
        self.assertEqual(cancelled.cancellation_reason, 'Customer requested cancellation')

        replacement = create_appointment_proposal(service_request=self.request, handyman=self.handyman,
            appointment_type=Appointment.TYPE_INSPECTION, day=timezone.localdate() + timedelta(days=5),
            slot='afternoon', notes='', actor=self.admin)
        with self.assertRaises(ValidationError):
            propose_reschedule(replacement, day=timezone.localdate() - timedelta(days=1),
                slot='morning', notes='', actor=self.admin)


