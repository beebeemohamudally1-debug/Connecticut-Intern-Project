"""Nobody gets stuck: every portal page has its menu, and links between the portals lead to a page the user may open."""
import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from complaints.models import Complaint
from jobs.models import Job
from payments.models import HandymanPayout, Invoice
from bookings.models import ServiceRequest

User = get_user_model()


class NavigationBase(TestCase):
    def setUp(self):
        make = User.objects.create_user
        self.admin = make('admin1', password='x', role='admin', is_staff=True)
        self.customer = make('cust1', password='x', role='customer')
        self.handyman = make('hand1', password='x', role='handyman')
        self.request_ = ServiceRequest.objects.create(customer=self.customer, status='booked')
        self.job = Job.objects.create(customer=self.customer, handyman=self.handyman, service_name='Plumbing',
                                      description='Leaking tap', address='12 Royal Road', service_request=self.request_)
        self.complaint = Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=self.job,
                                                  subject='Late', description='Arrived late')
        invoice = Invoice.objects.create(number='INV-T-1', request=self.request_, invoice_type=Invoice.JOB,
                                         total_amount=Decimal('500'), due_date=datetime.date.today())
        self.payout = HandymanPayout.objects.create(
            number='PAY-T-1', job=self.job, handyman=self.handyman, invoice=invoice, labour_amount=100, amount=100,
            date_paid=datetime.date.today(), method='bank_transfer', recorded_by=self.admin)

    def open(self, user, name, *args):
        self.client.force_login(user)
        return self.client.get(reverse(name, args=args))


class MenuTests(NavigationBase):
    def shared_pages(self):
        return [('jobs:list',), ('jobs:detail', self.job.pk), ('complaints:list',), ('complaints:detail', self.complaint.pk)]

    def test_handyman_pages_have_the_sidebar_and_the_menu_button(self):
        pages = self.shared_pages() + [
            ('payments:payout_detail', self.payout.pk), ('dashboard:handyman_profile',), ('dashboard:notifications',),
            ('dashboard:report_customer',), ('dashboard:assigned_jobs',), ('payments:my_earnings',), ('helpdesk:list',)]
        for page in pages:
            with self.subTest(page=page):
                response = self.open(self.handyman, *page)
                self.assertContains(response, '<aside class="sidebar">', count=1)
                self.assertContains(response, 'data-nav-open', count=1)

    def test_customers_and_admins_keep_their_own_portal_on_the_shared_pages(self):
        for page in self.shared_pages():
            with self.subTest(page=page):
                response = self.open(self.customer, *page)
                self.assertContains(response, 'id="cp-side"', count=1)
                self.assertContains(response, 'js/notification_dropdown.js')     # the bell works here too
                self.assertNotContains(response, '<aside class="sidebar">')
        self.assertContains(self.open(self.admin, 'payments:payout_detail', self.payout.pk), 'id="admin-sidebar"')

    def test_appointment_notifications_lead_each_side_to_a_page_they_may_open(self):
        self.assertRedirects(self.open(self.handyman, 'bookings:my_appointments'), reverse('dashboard:assigned_jobs'))
        self.assertEqual(self.open(self.customer, 'bookings:my_appointments').status_code, 200)
        self.assertEqual(self.open(self.admin, 'bookings:my_appointments').status_code, 403)
