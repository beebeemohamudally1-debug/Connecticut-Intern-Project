"""Every customer list shows 5 items a page and every item can be reached (accounts/paging.py)."""
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from bookings.models import Appointment, ServiceRequest
from complaints.models import Complaint
from jobs.models import Job
from notifications.models import Notification
from payments.models import HandymanSubscription, Invoice, InvoicePayment, Penalty, Quotation, Receipt
from reviews.models import Review

User = get_user_model()


class Records(TestCase):
    """One customer with any number of records. Everything has the same creation time, the hardest case for pages."""

    def setUp(self):
        make = User.objects.create_user
        self.admin = make('admin1', password='x', role='admin', is_staff=True)
        self.customer = make('cust1', password='x', role='customer', first_name='Ann')
        self.other = make('cust2', password='x', role='customer')
        self.handyman = make('hand1', password='x', role='handyman', first_name='Mo')
        HandymanProfile.objects.create(user=self.handyman, status=HandymanProfile.STATUS_ACTIVE)
        self.now, self.today = timezone.now(), timezone.localdate()
        self.client.force_login(self.customer)

    def same_time(self, model, field='created_at'):
        model.objects.update(**{field: self.now})

    def requests_(self, n, customer=None, **more):
        rows = [ServiceRequest.objects.create(**{
            'customer': customer or self.customer, 'service_category': 'Plumbing', 'problem_description': f'Leak {i}',
            'service_address': 'x', 'status': 'submitted', **more}) for i in range(n)]
        self.same_time(ServiceRequest)
        return rows

    def jobs(self, n, customer=None, **more):
        rows = [Job.objects.create(**{'customer': customer or self.customer, 'handyman': self.handyman, 'service_name': f'Tap {i}',
                                      'description': 'x', 'address': 'x', **more}) for i in range(n)]
        self.same_time(Job)
        return rows

    def quotations(self, n, customer=None):
        Quotation.objects.bulk_create([Quotation(request=r, created_by=self.admin, status=Quotation.SENT, total_amount=100)
                                       for r in self.requests_(n, customer)])
        self.same_time(Quotation)

    def invoices(self, n, customer=None):
        rows = [Invoice.objects.create(number=f'T-{r.pk}', request=r, total_amount=100, issued_by=self.admin,
                                       due_date=self.today) for r in self.requests_(n, customer)]
        Invoice.objects.update(issued_at=self.now)
        return rows

    def payments(self, n, customer=None):
        for invoice in self.invoices(n, customer):
            InvoicePayment.objects.create(invoice=invoice, amount=10, date_received=self.today, status=InvoicePayment.PENDING,
                                          submitted_by=customer or self.customer, reference='r')

    def penalties(self, n, customer=None):
        for _ in range(n):
            Penalty.objects.create(user=customer or self.customer, reason='missed_appointment', amount=Decimal('500'),
                                   issued_by=self.admin, issued_at=self.now)

    def complaints(self, n, customer=None):
        for job in self.jobs(n, customer):
            Complaint.objects.create(job=job, submitted_by=job.customer, against=self.handyman, subject='Late', description='x')
        self.same_time(Complaint)

    def reviews(self, n, customer=None):
        for job in self.jobs(n, customer, status=Job.COMPLETED, completed_at=self.now):
            Review.objects.create(job=job, customer=job.customer, rating=5, comment='Good')
        self.same_time(Review)

    def appointments(self, n, customer=None, day=None, **more):
        # A handyman has one visit per slot, so each visit is one day after the last
        day = day or self.today + timedelta(days=3 + Appointment.objects.count())
        rows = [Appointment.objects.create(**{'service_request': r, 'handyman': self.handyman, 'time_slot': 'morning',
                                              'appointment_date': day + timedelta(days=i), 'status': 'confirmed', **more})
                for i, r in enumerate(self.requests_(n, customer))]
        self.same_time(Appointment)
        return rows

    def everything(self, url, key, page_key='page', pager_key='pager', identity=None, **query):
        """Follow 'next' to the last page. Returns the rows of every page."""
        pages, number = [], 1
        while True:
            context = self.client.get(url, {**query, page_key: number}).context
            pages.append(list(context[key]))
            if not context[pager_key].next_url:
                return pages
            number += 1


class SimpleListTests(Records):
    LISTS = (   # page, the list in its context, what makes the records
        ('customer_portal:requests', 'requests', 'requests_'), ('payments:my_quotations', 'quotations', 'quotations'),
        ('payments:payment_history', 'rows', 'payments'), ('payments:my_invoices', 'invoices', 'invoices'),
        ('payments:my_penalties', 'penalties', 'penalties'), ('jobs:list', 'jobs', 'jobs'),
        ('complaints:list', 'complaints', 'complaints'), ('reviews:my_reviews', 'reviews', 'reviews'),
        ('bookings:my_requests', 'requests', 'requests_'), ('bookings:my_appointments', 'appointments', 'appointments'),
    )

    def test_five_a_page_and_only_my_own(self):
        for url_name, key, make in self.LISTS:
            url = reverse(url_name)
            with self.subTest(page=url_name):
                self.assertEqual(self.client.get(url).context['pager'].total, 0)
                self.assertNotContains(self.client.get(url), 'class="cp-pager"')
            getattr(self, make)(3, self.other)
            for more, sizes in ((1, [1]), (4, [5]), (1, [5, 1]), (6, [5, 5, 2])):
                getattr(self, make)(more)
                with self.subTest(page=url_name, sizes=sizes):
                    pages = self.everything(url, key)
                    self.assertEqual([len(p) for p in pages], sizes)
                    self.assertEqual('aria-label="Pages"' in self.client.get(url).content.decode(), len(sizes) > 1)
            rows = [str(sorted(r.items())) if isinstance(r, dict) else r.pk for p in pages for r in p]
            if key != 'penalties':                       # 12 penalties look the same on the page
                self.assertEqual(len(set(rows)), 12)     # nothing twice, nothing missing
            for wrong in ('abc', '-1', '0', '999', ''):
                with self.subTest(page=url_name, number=wrong):
                    self.assertEqual(self.client.get(url, {'page': wrong}).status_code, 200)
            for model in (Penalty, Review, Complaint, InvoicePayment, Invoice, Quotation, Appointment, Job, ServiceRequest):
                model.objects.all().delete()

    def test_a_long_list_does_not_need_more_queries(self):
        for url_name, _, make in self.LISTS:
            getattr(self, make)(5)
            counts = []
            for more in (0, 7):
                if more:
                    getattr(self, make)(more)
                with CaptureQueriesContext(connection) as queries:
                    self.client.get(reverse(url_name))
                counts.append(len(queries))
            with self.subTest(page=url_name):
                self.assertEqual(*counts)

    def test_page_links_keep_the_search_and_a_search_starts_at_page_one(self):
        self.requests_(7), self.requests_(7, service_category='Painting', problem_description='Wall')
        url = reverse('customer_portal:requests')
        page = self.client.get(url, {'q': 'paint', 'status': 'submitted', 'page': 2})
        self.assertEqual((page.context['pager'].total, len(page.context['requests'])), (7, 2))
        self.assertEqual(page.context['pager'].previous_url, '?q=paint&status=submitted')
        self.assertNotContains(page, 'name="page"')      # the search form does not send the page number
        self.assertContains(self.client.get(url, {'q': 'zzz'}), 'No requests match your search.')
        self.jobs(6)
        self.assertEqual(self.client.get(reverse('jobs:list'), {'q': 'Tap'}).context['pager'].next_url, '?q=Tap&page=2')

    def test_the_administrator_gets_the_admin_page_links_on_shared_lists(self):
        self.jobs(6, due_date=self.today - timedelta(days=1)), self.complaints(6)
        self.client.force_login(self.admin)
        for url_name in ('jobs:list', 'complaints:list'):
            page = self.client.get(reverse(url_name))
            self.assertContains(page, 'class="pg-foot"')
            self.assertNotContains(page, 'cp-pager')
        late = self.client.get(reverse('jobs:list'), {'delayed': '1', 'page': 2})
        self.assertEqual((late.context['pager'].total, len(late.context['jobs'])), (6, 1))
        self.assertEqual(late.context['pager'].previous_url, '?delayed=1')

    def test_handyman_receipts(self):
        sub = HandymanSubscription.objects.create(handyman=self.handyman)
        for i in range(7):
            invoice = Invoice.objects.create(number=f'S-{i}', invoice_type=Invoice.SUBSCRIPTION, subscription=sub,
                                             total_amount=10, issued_by=self.admin, due_date=self.today, status=Invoice.PAID,
                                             period_start=self.today, period_end=self.today)
            paid = InvoicePayment.objects.create(invoice=invoice, amount=10, date_received=self.today, cleared_at=self.now,
                                                 status=InvoicePayment.CLEARED, reference='r')
            Receipt.objects.get_or_create(payment=paid, defaults={'invoice': invoice, 'number': f'R-{i}', 'amount': 10})
        self.client.force_login(self.handyman)
        url = reverse('payments:my_subscription')
        page = self.client.get(url)
        self.assertEqual(len(page.context['receipts']), 5)
        self.assertEqual(page.context['receipt_pages']['next_url'], '?receipts_page=2#receipts')
        self.assertContains(page, 'id="receipts"', count=1)
        self.assertEqual(len(self.client.get(url, {'receipts_page': 2}).context['receipts']), 2)


class AppointmentTabTests(Records):
    url = '/customer/appointments/'

    def setUp(self):
        super().setUp()
        day = lambda n: self.today + timedelta(days=n)
        self.far, = self.appointments(1, day=day(9))
        self.today_pm, = self.appointments(1, day=day(0), time_slot='afternoon')
        self.today_am, = self.appointments(1, day=day(0), status='pending')
        self.cancelled, = self.appointments(1, day=day(4), status='cancelled')       # not coming up any more
        self.old, = self.appointments(1, day=day(-30), status='completed')
        self.recent, = self.appointments(1, day=day(-1), status='confirmed')
        self.appointments(2, self.other, day=day(20))

    def refs(self, *appointments):
        return [a.reference for a in appointments]

    def test_each_tab_is_filtered_and_sorted_before_it_is_cut_into_pages(self):
        coming, past = [self.today_am, self.today_pm, self.far], [self.cancelled, self.recent, self.old]
        for show, expected in (('upcoming', coming), ('past', past), ('all', coming + past), ('wrong', coming + past), ('', coming + past)):
            with self.subTest(show=show):
                pages = self.everything(self.url, 'appointments', show=show)
                self.assertEqual([r['reference'] for p in pages for r in p], self.refs(*expected))
                self.assertTrue(all(len(p) <= 5 for p in pages))

    def test_the_tabs_are_links_and_the_page_links_keep_the_tab(self):
        self.appointments(4, day=self.today + timedelta(days=40))
        page = self.client.get(self.url, {'show': 'upcoming'})
        self.assertContains(page, '<a href="?show=upcoming" class="is-current" aria-current="page">Upcoming</a>', html=True)
        self.assertContains(page, '<a href="?show=past">Past</a>', html=True)
        self.assertEqual(page.context['pager'].next_url, '?show=upcoming&page=2')

    def test_an_empty_tab_says_so(self):
        Appointment.objects.all().delete()
        for show, text in (('upcoming', 'No visit coming up'), ('past', 'No past appointments'), ('all', 'No appointments yet')):
            self.assertContains(self.client.get(self.url, {'show': show}), text)


class NotificationTabTests(Records):
    url = '/customer/notifications/'
    SAMPLES = [('appointment', 'Confirmed'), ('other', 'Appointment moved'), ('job', 'Site visit today'), ('complaint', 'Complaint answered'),
               ('complaint', 'Appointment complaint'), ('complaint', 'Payment complaint'), ('ticket', 'Ticket about a visit'),
               ('ticket', 'Reply'), ('quotation', 'Quotation ready'), ('other', 'Payment confirmed')]

    def add(self, n, recipient=None, is_read=False):
        Notification.objects.bulk_create([Notification(
            recipient=recipient or self.customer, notification_type=kind, title=title, message=f'm{i}', is_read=is_read)
            for i in range(n) for kind, title in [self.SAMPLES[i % len(self.SAMPLES)]]])
        self.same_time(Notification)

    def test_more_than_100_can_be_reached(self):
        self.add(121), self.add(3, self.other)
        rows = [r['id'] for p in self.everything(self.url, 'notifications') for r in p]
        self.assertEqual((len(rows), len(set(rows))), (121, 121))

    def test_each_tab_holds_the_same_kinds_as_the_icons(self):
        self.add(40), self.add(20, is_read=True), self.add(5, self.other)
        everything = [r for p in self.everything(self.url, 'notifications') for r in p]
        for show in ('appointment', 'complaint', 'ticket', 'unread'):
            rows = [r['id'] for p in self.everything(self.url, 'notifications', show=show) for r in p]
            with self.subTest(show=show):
                self.assertEqual(rows, [r['id'] for r in everything if (r['unread'] if show == 'unread' else r['kind'] == show)])
                self.assertGreater(len(rows), 5)
        self.assertEqual(self.client.get(self.url, {'show': 'wrong'}).context['show'], 'all')

    def test_the_unread_count_covers_every_page_and_mark_all_as_read_too(self):
        self.add(12)
        page = self.client.get(self.url, {'show': 'ticket', 'page': 1})
        self.assertContains(page, '12 unread notifications')
        self.assertContains(page, 'data-show="ticket"')
        self.client.post(reverse('customer_portal:notifications_read_all'))
        self.assertFalse(self.customer.notifications.filter(is_read=False).exists())
        self.assertContains(self.client.get(self.url, {'show': 'unread'}), 'Nothing unread')


class HistoryTests(Records):
    url = '/customer/history/'

    def setUp(self):
        super().setUp()
        self.payments(2, self.other), self.jobs(2, self.other, status=Job.COMPLETED, completed_at=self.now)
        self.ages = {}
        for i in range(12):                     # one request, payment, visit and finished job every ten days
            made = self.now - timedelta(days=10 * i)
            r = ServiceRequest.objects.create(customer=self.customer, service_category='Painting' if i < 7 else 'Plumbing',
                                              problem_description=f'Case {i:02}', service_address='x', status='completed')
            ServiceRequest.objects.filter(pk=r.pk).update(created_at=made)
            invoice = Invoice.objects.create(number=f'H-{i}', request=r, total_amount=100, issued_by=self.admin, due_date=self.today)
            pay = InvoicePayment.objects.create(invoice=invoice, amount=10, date_received=made.date(), status=InvoicePayment.PENDING,
                                                submitted_by=self.customer, reference=f'BANK{i:02}')
            visit = Appointment.objects.create(service_request=r, handyman=self.handyman, time_slot='morning', status='completed',
                                               appointment_date=made.date())
            job = Job.objects.create(service_request=r, customer=self.customer, handyman=self.handyman, service_name=f'Work {i:02}',
                                     description='x', address='x', status=Job.COMPLETED, completed_at=made)
            quote = Quotation.objects.create(request=r, created_by=self.admin, total_amount=100, sent_at=made,
                                             status=Quotation.HELD if i == 3 else Quotation.SENT)
            self.ages[i] = (r, pay, visit, job, quote)

    def totals(self, **query):
        context = self.client.get(self.url, query).context
        return tuple(context[f'{name}_pager'].total for name in ('records', 'payments', 'feedback'))

    def test_every_list_has_its_own_pages(self):
        page = self.client.get(self.url, {'records_page': 2, 'payments_page': 3})
        shown = page.context
        self.assertEqual([r['request_ref'] for r in shown['records']], [self.ages[i][0].reference for i in range(5, 10)])
        self.assertEqual(len(shown['payments']), 2)
        self.assertEqual([r['job_ref'] for r in shown['feedback']], [self.ages[i][3].reference for i in range(5)])
        self.assertEqual(shown['feedback_pager'].next_url, '?records_page=2&payments_page=3&feedback_page=2#history-feedback')
        self.assertEqual(shown['records_pager'].next_url, '?payments_page=3&records_page=3#history-requests')
        for anchor in ('history-requests', 'history-payments', 'history-feedback'):
            self.assertContains(page, f'id="{anchor}"', count=1)
        for name in ('records', 'payments', 'feedback'):
            rows = [str(r) for p in self.everything(self.url, name, f'{name}_page', f'{name}_pager') for r in p]
            self.assertEqual((len(rows), len(set(rows))), (12, 12))
            for wrong in ('abc', '-1', '999'):
                self.assertEqual(self.client.get(self.url, {f'{name}_page': wrong}).status_code, 200)

    def test_the_service_filter_works_on_the_three_lists(self):
        self.assertEqual(self.totals(service='Painting'), (7, 7, 7))
        self.assertEqual(self.totals(service='Plumbing'), (5, 5, 5))
        self.assertEqual(self.totals(service='Nonsense'), (12, 12, 12))     # not in the list: shows "All services"
        page = self.client.get(self.url, {'service': 'Painting'})
        self.assertContains(page, '<option selected>Painting</option>', html=True)
        self.assertEqual(page.context['records_pager'].next_url, '?service=Painting&records_page=2#history-requests')

    def test_search_by_words_and_by_every_kind_of_id(self):
        r, pay, visit, job, quote = self.ages[4]
        second = Quotation.objects.create(request=r, created_by=self.admin, total_amount=50, sent_at=self.now,
                                          status=Quotation.SENT, quotation_type=Quotation.EXTRA)
        self.assertEqual(second.number, f'{quote.number}-2')
        for text in (r.reference, 'case 04', quote.number, quote.number.lower().replace('-', ' '), second.number,
                     f'AP-{visit.pk}', visit.reference, f'TRF-{pay.pk}', 'bank04', job.reference):
            with self.subTest(text=text):
                self.assertEqual(self.totals(q=text), (1, 1, 1))
                self.assertEqual(self.client.get(self.url, {'q': text}).context['records'][0]['request_ref'], r.reference)
        self.assertEqual(self.totals(q='work 04')[2], 1)
        held = self.ages[3][4]                  # a quotation the customer has not been sent yet
        theirs = Quotation.objects.create(request=ServiceRequest.objects.create(customer=self.other), created_by=self.admin,
                                          total_amount=100, sent_at=self.now, status=Quotation.SENT)
        for text in (held.number, theirs.number, f'QT-{quote.pk}', 'QT-999999999', 'QT-' + '9' * 30, 'zzz', '%'):
            self.assertEqual(self.totals(q=text), (0, 0, 0))
        self.assertEqual(self.totals(q='case', service='Plumbing'), (5, 5, 5))

    def test_dates(self):
        day = lambda n: (self.today - timedelta(days=n)).isoformat()
        self.assertEqual(self.totals(**{'from': day(21)}), (3, 3, 3))
        self.assertEqual(self.totals(**{'from': day(21), 'to': day(5)}), (2, 2, 2))
        self.assertEqual(self.totals(**{'from': 'soon', 'to': '2026-99-99'}), (12, 12, 12))
        page = self.client.get(self.url, {'from': day(5), 'to': day(21)})
        self.assertContains(page, 'The end date is before the start date')
        self.assertContains(page, 'No payments match.')

    def test_the_first_visit_has_its_own_words(self):
        self.client.force_login(User.objects.create_user('cust3', password='x', role='customer'))
        page = self.client.get(self.url)
        for text in ('No requests yet.', 'No payments recorded yet.', 'Feedback unlocks once a job is completed.'):
            self.assertContains(page, text)
        self.assertNotContains(page, 'cp-pager')


@override_settings(DEBUG=True)
class SeedPagesTests(TestCase):
    """The demo data for testing the pages by hand."""

    def test_it_fills_the_lists_once_and_seed_demo_can_remove_it(self):
        with self.assertRaises(CommandError):
            call_command('seed_pages', stdout=StringIO())           # seed_demo first
        call_command('seed_demo', stdout=StringIO())
        for _ in range(2):
            call_command('seed_pages', stdout=StringIO())
        self.assertEqual(Penalty.objects.filter(user__username='demo_aisha').count(), 12)
        call_command('seed_demo', '--reset', stdout=StringIO())
        self.assertFalse(Penalty.objects.exists() or ServiceRequest.objects.filter(problem_description__startswith='Page test').exists())
        with override_settings(DEBUG=False), self.assertRaises(CommandError):
            call_command('seed_pages', stdout=StringIO())
