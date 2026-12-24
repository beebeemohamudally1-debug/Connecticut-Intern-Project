"""The handyman's Billing page and the administrator's Subscriptions list."""
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile

from .models import Invoice
from .plans import SubscriptionPlan, get_plan
from .subscriptions import HandymanSubscription, add_months
from .test_grace_period import ONE, GraceBase
from .test_subscriptions import make_handyman


class BillingPageTests(GraceBase):
    def setUp(self):
        super().setUp()
        self.url = reverse('payments:my_subscription')
        self.client.force_login(self.handyman)

    def page(self, **query):
        return self.client.get(self.url, query)

    def cards(self, page):
        return {card['code']: card['mine'] for card in page.context['plans']}

    def test_menu_title_and_way_back(self):
        page = self.page()
        self.assertContains(page, '<h1 class="page-title">Billing</h1>', html=True)
        self.assertContains(page, '</svg>Billing</a>')
        self.assertContains(page, 'Back to Dashboard')
        self.assertNotContains(page, 'My subscription')

    def test_a_new_handyman_is_told_what_to_do(self):
        HandymanSubscription.objects.all().delete()
        page = self.page()
        self.assertContains(page, 'No plan yet')
        self.assertContains(page, 'Choose a plan')
        self.assertContains(page, 'No invoices yet.')
        self.assertContains(page, 'No receipts yet.')
        self.assertNotContains(page, 'id="cancel-title"')
        self.assertEqual(self.cards(page), {'monthly': '', 'yearly': ''})

    def test_waiting_for_the_first_payment(self):
        invoice = self.sub.subscribe('monthly', by=self.handyman)
        page = self.page()
        self.assertContains(page, f'Pay invoice {invoice.number}')
        self.assertEqual(page.context['bill']['amount_due'], Decimal('1500.00'))
        self.assertContains(page, f'A new invoice replaces {invoice.number}.')
        self.assertEqual(self.cards(page), {'monthly': 'invoice', 'yearly': ''})

    def test_paid(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        page = self.page()
        bill, end = page.context['bill'], self.sub.expires_on
        self.assertEqual((bill['amount_due'], bill['next_payment']['date'], bill['notice']), (0, end, None))
        self.assertEqual((bill['period']['start'], bill['period']['end'], bill['period']['percent']), (self.today, end, 0))
        start = end + ONE
        self.assertContains(page, f'Nothing to pay now. The plan starts on {start.day} {start:%b %Y}')
        self.assertEqual(self.cards(page), {'monthly': 'current', 'yearly': ''})
        self.assertNotContains(page, 'id="pay-title"')

    def test_in_grace(self):
        self.ended(5)
        page = self.page()
        # Review 23 Dec: no invoice exists yet, so nothing is late; the handyman is asked to renew
        self.assertContains(page, '2 days left to renew.')
        self.assertNotContains(page, 'Your payment is late')
        self.assertEqual(self.cards(page), {'monthly': 'renew', 'yearly': ''})           # never a dead end
        self.client.post(reverse('payments:subscription_subscribe'), {'plan': 'monthly'})
        page = self.page()
        self.assertEqual(self.cards(page), {'monthly': 'invoice', 'yearly': ''})
        self.assertEqual(page.context['bill']['next_payment']['date'], self.today + 2 * ONE)
        self.ended(7)
        self.assertContains(self.page(), 'Today is the last day.')

    def test_renewing_a_week_before_the_end(self):
        self.ended(-7)
        self.assertEqual(self.cards(self.page())['monthly'], 'renew')
        self.ended(-8)
        self.assertEqual(self.cards(self.page())['monthly'], 'current')

    def test_lapsed_and_cancelled(self):
        self.ended(8)
        self.assertContains(self.page(), 'You are hidden from search and cannot take new jobs.')
        self.ended(-10, auto_renew=False, cancelled_at=timezone.now())
        page = self.page()
        self.assertContains(page, 'You cancelled it, so it will not renew and no refund is given.')
        self.assertEqual(page.context['bill']['next_payment'], {'date': None, 'text': 'it will not renew'})
        self.assertNotContains(page, 'id="cancel-title"')

    def test_a_transfer_that_is_being_checked(self):
        invoice = self.sub.subscribe('monthly', by=self.handyman)
        invoice.record_payment(self.admin, amount=Decimal('500'), date_received=self.today, method='bank_transfer')
        self.assertContains(self.page(), 'You do not need to pay again.')

    def test_every_invoice_is_listed_with_its_status_and_pdf(self):
        first = self.sub.subscribe('monthly', by=self.handyman)
        second = self.sub.subscribe('yearly', by=self.handyman)
        self.pay(second)
        page = self.page()
        self.assertEqual([i.pk for i in page.context['invoices']], [second.pk, first.pk])
        for text in ('Cancelled', 'Paid', 'Not paid'):
            self.assertContains(page, text)
        for invoice in (first, second):
            pdf = self.client.get(reverse('payments:invoice_pdf', args=[invoice.pk]))
            self.assertTrue(pdf.content.startswith(b'%PDF-'))

    def test_the_two_lists_have_their_own_pages(self):
        for _ in range(6):
            self.pay(self.sub.issue_invoice())
        page = self.page(invoices_page=2)
        self.assertEqual((len(page.context['invoices']), len(page.context['receipts'])), (1, 5))
        page = self.page(invoices_page='abc', receipts_page=99)
        self.assertEqual((page.status_code, len(page.context['invoices']), len(page.context['receipts'])), (200, 5, 1))

    def test_a_free_extension_shows_no_progress_bar(self):
        self.sub.admin_extend(self.admin, 20)
        page = self.page()
        self.assertIsNone(page.context['bill']['period'])
        self.assertContains(page, 'Visible')

    def test_a_plan_that_is_switched_off_stays_visible_for_its_subscriber(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        SubscriptionPlan.switch(get_plan('monthly').pk, False, self.admin)
        self.assertContains(self.page(), 'no longer offered to others')
        self.client.force_login(make_handyman('new'))
        self.assertEqual([card['code'] for card in self.page().context['plans']], ['yearly'])

    def test_only_my_own_invoices(self):
        other = HandymanSubscription.for_handyman(make_handyman('marc')).subscribe('monthly')
        self.assertNotContains(self.page(), other.number)
        self.assertNotEqual(self.client.get(reverse('payments:invoice_pdf', args=[other.pk])).status_code, 200)

    def test_profile_tab_and_banner_lead_to_billing(self):
        self.ended(2)
        page = self.client.get(reverse('dashboard:handyman_profile') + '?tab=plan')
        self.assertContains(page, 'Open Billing')
        self.assertContains(page, 'Can take new jobs until')
        self.assertContains(self.client.get(reverse('payments:my_earnings')), '<b>Open Billing</b>')

    def test_from_a_new_plan_to_three_paid_months(self):
        """The whole way, through the pages only: the plan, the subscription, the payment and the coverage."""
        self.client.force_login(self.admin)
        self.client.post(reverse('payments:plan_add'), {'name': 'Quarterly', 'price': '4200', 'months': '3',
                                                        'description': '', 'sort_order': ''})
        self.client.force_login(self.handyman)
        self.client.post(reverse('payments:subscription_subscribe'), {'plan': 'quarterly'})
        invoice = Invoice.objects.get()
        self.client.force_login(self.admin)
        pay = reverse('payments:invoice_record_payment', args=[invoice.pk])
        form = self.client.get(pay).context['form']
        self.assertContains(self.client.get(pay), 'Quarterly subscription')
        self.client.post(pay, {'amount': '4200.00', 'date_received': self.today.isoformat(), 'reference': 'TRF-1',
                               'token': form['token'].value()})
        self.client.force_login(self.handyman)
        self.assertEqual(self.page().context['sub'].expires_on, add_months(self.today, 3) - ONE)


class AdminReceiptTests(GraceBase):
    def test_the_administrator_can_open_the_receipt_of_a_subscription(self):
        invoice = self.sub.subscribe('monthly', by=self.handyman)
        self.pay(invoice)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('payments:receipt_detail', args=[invoice.receipts.get().pk]))
        for text in ('kevin', 'Monthly plan', 'Period covered', '&larr; Back to Invoices'):
            self.assertContains(page, text)


class SubscriptionListTests(GraceBase):
    def setUp(self):
        super().setUp()
        self.ended(2)
        make_handyman('pending', status=HandymanProfile.STATUS_PENDING)
        paid = make_handyman('paid')
        HandymanSubscription.objects.create(handyman=paid, plan='yearly', expires_on=self.today + 30 * ONE)
        self.client.force_login(self.admin)

    def list(self, **query):
        return self.client.get(reverse('payments:subscription_list'), query)

    def names(self, **query):
        return [row['name'] for row in self.list(**query).context['rows']]

    def test_counts_and_filters(self):
        page = self.list()
        self.assertEqual({f['key']: f['count'] for f in page.context['filters'] if f['count']}, {'active': 1, 'grace': 1, 'new': 1})
        self.assertContains(page, 'can work until')
        self.assertEqual(self.names(status='grace'), ['kevin'])
        self.assertEqual(self.names(plan='yearly'), ['paid'])
        self.assertEqual(self.names(q='KEV'), ['kevin'])
        self.assertContains(self.list(q='nobody'), 'No handyman matches these filters.')

    def test_issue_invoice_for_someone_not_approved_explains_why(self):
        from django.contrib.auth import get_user_model
        pending = get_user_model().objects.get(username='pending')
        page = self.client.post(reverse('payments:subscription_issue_invoice', args=[pending.pk]), follow=True)
        self.assertContains(page, 'still waiting for approval')

    def test_the_number_of_queries_does_not_grow(self):
        with CaptureQueriesContext(connection) as few:
            self.list()
        for n in range(8):
            HandymanSubscription.objects.create(handyman=make_handyman(f'more{n}'), expires_on=self.today + timedelta(days=n))
        with self.assertNumQueries(len(few)):
            self.list()
