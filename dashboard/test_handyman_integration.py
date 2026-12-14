"""Handyman pages: location capture on the clock forms, and Assigned Jobs with the Service Quotation."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from bookings.models import ServiceRequest, ServiceRequestAssignment
from jobs.models import Job, TimeLog
from payments import quotations as service_quotes
from payments.models import LabourEstimate, Quotation

User = get_user_model()
SCRIPT = 'jobs/js/geolocation.js'


class HandymanPageTests(TestCase):
    def setUp(self):
        self.handyman = User.objects.create_user('hm', password='x', role='handyman')
        self.customer = User.objects.create_user('cu', password='x', role='customer')
        self.sr = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(
            service_request=self.sr, handyman=self.handyman, status=ServiceRequestAssignment.STATUS_ACCEPTED)
        self.client.force_login(self.handyman)

    def page(self, name):
        return self.client.get(reverse(f'dashboard:{name}'))

    def make_job(self, status):
        return Job.objects.create(service_request=self.sr, handyman=self.handyman, customer=self.customer,
                                  status=status)

    def send_quotation(self, materials=()):
        return service_quotes.submit_service_quotation(
            self.handyman, self.sr, work_to_do='Replace the leaking kitchen tap and test it',
            parts_or_areas='Kitchen sink', labour_amount='1000', materials=materials)

    def test_clock_in_form_captures_location(self):
        self.make_job(Job.ASSIGNED)
        response = self.page('assigned_jobs')
        self.assertContains(response, 'data-capture-location')
        self.assertContains(response, SCRIPT)

    def test_clock_out_and_completion_capture_location_while_clocked_in(self):
        job = self.make_job(Job.IN_PROGRESS)
        TimeLog.objects.create(job=job, arrived_at=job.created_at)
        response = self.page('job_in_progress')
        self.assertContains(response, ' data-capture-location>', count=2)       # clock out and completion
        self.assertContains(response, SCRIPT)

    def test_completion_needs_no_location_when_not_clocked_in(self):
        self.make_job(Job.IN_PROGRESS)
        response = self.page('job_in_progress')
        self.assertContains(response, ' data-capture-location>', count=1)       # clock in only

    def test_new_request_offers_one_quotation_and_no_separate_material_request(self):
        response = self.page('assigned_jobs')
        self.assertContains(response, reverse('payments:estimate_submit', args=[self.sr.pk]))
        self.assertNotContains(response, reverse('payments:material_request_submit', args=[self.sr.pk]))
        self.assertNotContains(response, 'Labour estimate')
        self.assertContains(response, 'My Quotations')

    def test_sent_quotation_is_shown_with_its_total(self):
        quotation = self.send_quotation()
        response = self.page('assigned_jobs')
        work = response.context['works'][0]
        self.assertEqual(work.service_quotation, quotation)
        self.assertIsNone(work.estimate)      # the quotation's own estimate is not an earlier estimate
        self.assertContains(response, reverse('payments:handyman_quotation_detail', args=[quotation.pk]))
        self.assertNotContains(response, reverse('payments:estimate_submit', args=[self.sr.pk]))

    def test_changes_asked_offers_edit_and_resend(self):
        quotation = self.send_quotation()
        Quotation.objects.filter(pk=quotation.pk).update(status=Quotation.REVISION_REQUESTED)
        revise = reverse('payments:handyman_quotation_revise', args=[quotation.pk])
        self.assertContains(self.page('assigned_jobs'), revise)
        self.page('handyman_dashboard')       # first visit goes to the subscription page
        self.assertContains(self.page('handyman_dashboard'), revise)

    def test_earlier_estimate_requests_keep_the_old_section(self):
        LabourEstimate.objects.create(request=self.sr, handyman=self.handyman, amount=Decimal('1000'),
                                      breakdown='Fix leak', status=LabourEstimate.REVISION_REQUESTED)
        response = self.page('assigned_jobs')
        self.assertContains(response, 'Labour estimate')
        self.assertContains(response, 'Revise estimate')

    def test_job_booked_without_a_quotation_can_still_request_materials(self):
        self.make_job(Job.ASSIGNED)
        response = self.page('assigned_jobs')
        self.assertContains(response, reverse('payments:material_request_submit', args=[self.sr.pk]))
        self.assertNotContains(response, 'id="quo-h"')
