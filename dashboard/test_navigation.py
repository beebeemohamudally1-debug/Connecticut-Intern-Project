"""Nobody gets stuck: every portal page has its menu, and links between the portals lead to a page the user may open."""
import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.views.defaults import server_error

from complaints.models import Complaint
from jobs.models import Job
from payments.models import HandymanPayout, Invoice
from payments.payouts import PayoutBatch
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


class BackLinkTests(NavigationBase):
    def back(self, user, name, *args):
        response = self.open(user, name, *args)
        self.assertEqual(response.status_code, 200, name)
        self.assertEqual(response.content.decode().count('data-back-link'), 1, name)        # one link, never two
        return response.context['back_link']

    def test_each_page_goes_back_to_its_parent(self):
        statement = PayoutBatch.objects.create(number='STM-T-1', handyman=self.handyman, cycle_date=datetime.date.today())
        for user, page, parent in (
                (self.customer, ('customer_portal:new_request',), 'customer_portal:requests'),
                (self.customer, ('customer_portal:request_submitted', self.request_.pk), 'customer_portal:requests'),
                (self.customer, ('jobs:detail', self.job.pk), 'jobs:list'),
                (self.customer, ('complaints:detail', self.complaint.pk), 'complaints:list'),
                (self.customer, ('helpdesk:new',), 'helpdesk:list'),
                (self.handyman, ('jobs:detail', self.job.pk), 'jobs:list'),
                (self.handyman, ('complaints:detail', self.complaint.pk), 'complaints:list'),
                (self.handyman, ('payments:payout_detail', self.payout.pk), 'payments:my_earnings'),
                (self.handyman, ('payments:batch_detail', statement.pk), 'payments:my_earnings'),
                (self.handyman, ('payments:bank_details',), 'payments:my_earnings'),
                (self.handyman, ('dashboard:report_customer',), 'helpdesk:list')):
            with self.subTest(page=page, user=user.role):
                self.assertEqual(self.back(user, *page)['url'], reverse(parent))

    def test_menu_pages_go_back_to_the_portal_home(self):
        for name in ('customer_portal:requests', 'customer_portal:appointments', 'customer_portal:notifications',
                     'customer_portal:profile', 'customer_portal:history', 'payments:my_quotations',
                     'payments:payment_history', 'payments:my_penalties', 'reviews:my_reviews', 'complaints:list',
                     'jobs:list', 'helpdesk:list', 'bookings:my_appointments'):
            with self.subTest(name=name):
                self.assertEqual(self.back(self.customer, name)['url'], reverse('dashboard:customer_dashboard'))
        for name in ('dashboard:assigned_jobs', 'dashboard:job_requests', 'dashboard:job_in_progress',
                     'dashboard:job_completed', 'dashboard:handyman_profile', 'dashboard:notifications',
                     'payments:my_estimates', 'payments:my_materials', 'payments:my_earnings',
                     'payments:my_subscription', 'helpdesk:list', 'jobs:list', 'complaints:list'):
            with self.subTest(name=name):
                self.assertEqual(self.back(self.handyman, name)['url'], reverse('dashboard:handyman_dashboard'))

    def test_the_home_pages_have_no_back_link(self):
        for user, name in ((self.customer, 'dashboard:customer_dashboard'), (self.handyman, 'dashboard:handyman_dashboard')):
            self.client.force_login(user)
            self.client.get(reverse(name))                     # a new handyman is shown the plan page first, once
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, 'data-back-link')
            self.assertContains(response, 'js/back_link.js')   # it starts a new trail

    def test_forms_are_marked_so_that_back_skips_them(self):
        self.assertTrue(self.back(self.customer, 'customer_portal:new_request')['form'])
        self.assertFalse(self.back(self.customer, 'customer_portal:requests')['form'])

    def test_every_address_in_the_map_exists(self):
        from .navigation import FORMS, HOME, PARENTS
        for name, _ in list(HOME.values()) + list(PARENTS.values()):
            reverse(name)
        self.assertLessEqual(FORMS, set(PARENTS))

    def test_admin_sub_pages_have_one_back_link(self):
        for page in (('accounts_admin:appointment_calendar',), ('reports:job_summary',),
                     ('jobs:detail', self.job.pk), ('complaints:detail', self.complaint.pk)):
            with self.subTest(page=page):
                response = self.open(self.admin, *page)
                html = response.content.decode()
                self.assertEqual(html.count('&larr;') + html.count('>←'), 1)
                self.assertNotIn('data-back-link', html)


@override_settings(DEBUG=False, ALLOWED_HOSTS=['testserver'])
class ErrorPageTests(NavigationBase):
    def test_missing_page(self):
        response = self.client.get('/no-such-page/')
        self.assertContains(response, 'We could not find that page', status_code=404)
        self.assertContains(response, 'Go to the home page', status_code=404)
        self.client.force_login(self.customer)
        self.assertContains(self.client.get('/no-such-page/'),
                            f'href="{reverse("dashboard:customer_dashboard")}"', status_code=404)

    def test_forbidden_page(self):
        response = self.open(self.handyman, 'customer_portal:requests')
        self.assertContains(response, 'You cannot open this page', status_code=403)
        script = self.client.get(reverse('customer_portal:requests'), headers={'accept': 'application/json'})
        self.assertEqual((script.status_code, script.json()), (403, {'error': 'Access denied'}))

    def test_expired_form(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.customer)
        response = client.post(reverse('complaints:create'))
        self.assertContains(response, 'This form has expired', status_code=403)

    def test_server_error_page_needs_no_context(self):
        html = server_error(RequestFactory().get('/')).content.decode()
        self.assertIn('Something went wrong on our side', html)
        self.assertIn('href="/"', html)
