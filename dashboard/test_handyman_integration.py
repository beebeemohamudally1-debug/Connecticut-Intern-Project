"""Handyman pages: location capture on the clock forms, and Assigned Jobs with the Service Quotation."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequest, ServiceRequestAssignment
from jobs.models import Job, TimeLog
from payments import quotations as service_quotes
from payments import auto_invoice
from payments import test_higher_material_cost as higher_cost_tests
from payments.models import LabourEstimate, MaterialPurchaseRequest, Quotation
from payments.quotations import answer_higher_cost

User = get_user_model()
SCRIPT = 'jobs/js/geolocation.js'


class HandymanPageTests(TestCase):
    def setUp(self):
        self.handyman = User.objects.create_user('hm', password='x', role='handyman')
        self.customer = User.objects.create_user('cu', password='x', role='customer')
        self.sr = ServiceRequest.objects.create(customer=self.customer, materials_confirmed_at=timezone.now())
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

    def test_dashboard_links_on_hold_job_to_work_in_progress(self):
        quote = self.send_quotation(materials=[{'description': 'Tap', 'quantity': 1, 'unit_price': 100}])
        quote.accept(self.customer)
        job = self.make_job(Job.ON_HOLD)
        self.page('handyman_dashboard')  # first visit may redirect to subscriptions
        response = self.page('handyman_dashboard')
        self.assertContains(response, reverse('dashboard:job_in_progress') + f'?job=j{job.pk}')
        self.assertContains(self.page('job_in_progress'), job.reference)

    def test_clock_in_form_captures_location(self):
        self.make_job(Job.ASSIGNED)
        response = self.page('assigned_jobs')
        self.assertContains(response, 'data-capture-location')
        self.assertContains(response, SCRIPT)

    def test_clock_out_and_completion_capture_location_while_clocked_in(self):
        job = self.make_job(Job.IN_PROGRESS)
        TimeLog.objects.create(job=job, arrived_at=job.created_at)
        response = self.page('job_in_progress')
        self.assertContains(response, 'data-capture-location', count=2)  # clock out and completion
        self.assertContains(response, 'data-location-action="clock_out"', count=1)
        self.assertContains(response, 'data-location-action="complete"', count=1)
        self.assertNotContains(response, 'data-location-action="absence"')
        self.assertContains(response, SCRIPT)

    def test_completion_needs_no_location_when_not_clocked_in(self):
        self.make_job(Job.IN_PROGRESS)
        response = self.page('job_in_progress')
        # Clock-in and the new unsuccessful-visit form capture GPS, but
        # completing a job when not clocked in must not require location.
        self.assertContains(response, 'data-capture-location', count=2)
        self.assertContains(response, 'data-location-action="clock_in"', count=1)
        self.assertContains(response, 'data-location-action="absence"', count=1)
        self.assertNotContains(response, 'data-location-action="complete"')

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

    def test_estimate_with_changes_asked_can_still_be_revised(self):
        estimate = LabourEstimate.objects.create(request=self.sr, handyman=self.handyman, amount=Decimal('1000'),
                                                 breakdown='Fix leak', status=LabourEstimate.REVISION_REQUESTED,
                                                 admin_note='Please itemise')
        revise = reverse('payments:estimate_resubmit', args=[estimate.pk])
        self.assertContains(self.page('assigned_jobs'), revise)
        response = self.client.post(revise, {'amount': '1200', 'breakdown': 'Fix leak and replace washer'})
        self.assertEqual(response.status_code, 302)
        estimate.refresh_from_db()
        self.assertEqual((estimate.status, estimate.amount), (LabourEstimate.SUBMITTED, Decimal('1200')))

    def test_rejected_estimate_is_explained_and_has_no_dead_button(self):
        """A rejected estimate was never resubmittable: the old 'Send a new estimate' button led to the refusal
        'This request uses the earlier estimate process', and resubmit() accepts only changes-asked estimates."""
        estimate = LabourEstimate.objects.create(request=self.sr, handyman=self.handyman, amount=Decimal('1000'),
                                                 breakdown='Fix leak', status=LabourEstimate.REJECTED,
                                                 admin_note='Too high')
        response = self.page('assigned_jobs')
        self.assertContains(response, 'cannot be sent again')
        self.assertNotContains(response, reverse('payments:estimate_resubmit', args=[estimate.pk]))
        self.assertNotContains(response, reverse('payments:estimate_submit', args=[self.sr.pk]))
        self.client.post(reverse('payments:estimate_resubmit', args=[estimate.pk]), {'amount': '900', 'breakdown': 'x'})
        estimate.refresh_from_db()
        self.assertEqual(estimate.status, LabourEstimate.REJECTED)
        refused = self.client.get(reverse('payments:estimate_submit', args=[self.sr.pk]))
        self.assertRedirects(refused, reverse('payments:my_estimates'), fetch_redirect_response=False)


class MaterialInstructionTests(higher_cost_tests.HigherCostBase):
    """What Assigned Jobs tells the handyman about materials must follow the payment rules (upload_issue)."""

    def setUp(self):
        super().setUp()                         # quotation accepted by the customer
        auto_invoice.issue_if_ready(self.req)   # the job invoice, as the customer's approval issues it
        self.client.force_login(self.handyman)

    def materials(self):
        html = self.client.get(reverse('dashboard:assigned_jobs')).content.decode()
        return html[html.index('aria-labelledby="mat-'):]

    def materials_step(self):
        return self.client.get(reverse('dashboard:assigned_jobs')).context['current'].materials_step

    def upload_url(self):
        return reverse('payments:receipt_upload', args=[self.purchase.pk])

    def higher_cost_url(self):
        return reverse('payments:higher_cost_send', args=[self.purchase.pk])

    def test_approved_but_unpaid_says_do_not_buy_and_offers_no_upload(self):
        page = self.materials()
        self.assertIn('Approved: do not buy yet', page)
        self.assertNotIn('buy now', page)
        self.assertIn('has not paid the invoice', page)
        self.assertNotIn(self.upload_url(), page)

    def test_paid_says_buy_now_and_offers_upload_and_higher_cost(self):
        self.pay(self.req.invoices.get(invoice_type='job'))
        page = self.materials()
        self.assertIn('Approved and paid: buy now', page)
        self.assertIn(self.upload_url(), page)
        self.assertIn(self.higher_cost_url(), page)

    def test_waiting_for_a_higher_cost_answer_blocks_buying_and_a_second_request(self):
        self.pay(self.req.invoices.get(invoice_type='job'))
        self.send()
        page = self.materials()
        self.assertIn('Buy nothing until they do', page)
        self.assertNotIn('buy now', page)
        self.assertNotIn(self.upload_url(), page)
        self.assertNotIn(self.higher_cost_url(), page)

    def test_extra_materials_wait_for_their_own_payment(self):
        self.pay(self.req.invoices.get(invoice_type='job'))
        extra = self.send()
        answer_higher_cost(self.customer, extra, 'accept')
        page = self.materials()
        self.assertIn('invoice for the extra materials', page)
        self.assertNotIn(self.upload_url(), page)
        self.assertEqual(self.materials_step(), 1)         # 'Customer approves and pays' is not done: the extra is unpaid
        self.pay(self.req.invoices.get(invoice_type='additional'))
        page = self.materials()
        self.assertIn(self.upload_url(), page)
        self.assertEqual(self.materials_step(), 3)

    def test_after_the_receipts_are_in_nothing_says_buy_or_offers_a_higher_cost(self):
        self.pay(self.req.invoices.get(invoice_type='job'))
        receipt = self.upload('900')
        receipt.approve(self.admin)
        self.purchase.refresh_from_db()
        self.assertIsNone(higher_cost_tests.receipts_done(self.handyman, self.purchase))
        page = self.materials()
        self.assertIn('Bought: receipts sent to the admin', page)
        self.assertNotIn('buy now', page)
        self.assertNotIn(self.higher_cost_url(), page)
        self.assertNotIn(self.upload_url(), page)

    def test_steps_follow_the_stage(self):
        self.assertEqual(self.client.get(reverse('dashboard:assigned_jobs')).context['current'].materials_step, 1)     # not paid
        self.pay(self.req.invoices.get(invoice_type='job'))
        self.assertEqual(self.client.get(reverse('dashboard:assigned_jobs')).context['current'].materials_step, 3)
        receipt = self.upload('900')
        receipt.approve(self.admin)
        self.purchase.refresh_from_db()
        self.assertIsNone(higher_cost_tests.receipts_done(self.handyman, self.purchase))
        self.assertEqual(self.client.get(reverse('dashboard:assigned_jobs')).context['current'].materials_step, 4)
