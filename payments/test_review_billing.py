"""Review of 23 Dec, point 2: the plan paid for now is not the plan chosen for the next renewal, the grace wording, a
reported transfer is never lost when an invoice or a subscription is cancelled, and the saving is rounded."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.urls import reverse

from notifications.models import Notification

from .billing import billing_summary
from .models import Invoice, InvoicePayment
from .plans import SubscriptionPlan, plan_options, saving_percent
from .subscriptions import HandymanSubscription, renewals_per_plan, subscribers_per_plan
from .test_grace_period import ONE, GraceBase


def day(date):
    return f'{date.day} {date:%b}'            # '5 Jan': %-d does not work on Windows


class SwitchAtRenewalTests(GraceBase):
    def setUp(self):
        super().setUp()
        self.pay(self.sub.subscribe('monthly', by=self.handyman))      # a month is paid for
        self.assertIsNone(self.sub.subscribe('yearly', by=self.handyman))   # covered: yearly starts at renewal
        self.sub.refresh_from_db()
        self.client.force_login(self.handyman)

    def test_billing_keeps_the_paid_plan_and_shows_the_next_one(self):
        bill = billing_summary(self.sub)
        self.assertEqual(bill['current']['name'], 'Monthly')
        self.assertEqual((bill['next']['name'], bill['next']['starts']), ('Yearly', self.sub.expires_on + ONE))
        page = self.client.get(reverse('payments:my_subscription'))
        self.assertContains(page, '<strong>Monthly</strong>', html=False)
        self.assertContains(page, 'Next renewal: Yearly')
        self.assertContains(page, f'from {day(self.sub.expires_on + ONE)} {self.sub.expires_on + ONE:%Y}')
        cards = {c['code']: c['mine'] for c in page.context['plans']}
        self.assertEqual(cards, {'monthly': 'ending', 'yearly': 'next'})
        self.assertContains(page, 'Keep Monthly')

    def test_a_free_extension_keeps_the_plan_last_paid_for(self):
        from datetime import timedelta
        from django.utils import timezone
        today = timezone.localdate()                                     # the paid month is over; the admin extended
        Invoice.objects.filter(subscription=self.sub, status=Invoice.PAID).update(
            period_start=today - timedelta(days=60), period_end=today - timedelta(days=30))
        HandymanSubscription.objects.filter(pk=self.sub.pk).update(expires_on=today + timedelta(days=30))
        self.sub.refresh_from_db()
        self.assertIsNone(self.sub.paid_invoice())
        self.assertEqual((self.sub.paid_plan['name'], self.sub.paid_plan['until']), ('Monthly', self.sub.expires_on))
        self.assertEqual(billing_summary(self.sub)['next']['name'], 'Yearly')

    def test_keeping_the_current_plan_undoes_the_switch(self):
        self.client.post(reverse('payments:subscription_subscribe'), {'plan': 'monthly'})
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.plan, 'monthly')
        self.assertIsNone(billing_summary(self.sub)['next'])
        self.assertFalse(Invoice.objects.filter(status=Invoice.ISSUED).exists())

    def test_the_admin_counts_coverage_and_switches_apart(self):
        self.assertEqual(subscribers_per_plan(), {'monthly': 1})
        self.assertEqual(renewals_per_plan(), {'yearly': 1})
        self.client.force_login(self.admin)
        page = self.client.get(reverse('payments:plan_list'))
        self.assertContains(page, '+ 1 from their next renewal')
        listing = self.client.get(reverse('payments:subscription_list'))
        self.assertContains(listing, f'Yearly from {day(self.sub.expires_on + ONE)}')
        self.assertEqual(listing.context['rows'][0]['plan'], 'monthly')

    def test_the_renewal_invoice_is_for_the_new_plan(self):
        self.ended(-3)                                                   # three days before the end
        Invoice.objects.filter(subscription=self.sub, status=Invoice.PAID).update(period_end=self.sub.expires_on)
        invoice = self.sub.issue_invoice()
        self.assertEqual(invoice.subscription_plan, 'yearly')
        self.assertEqual(billing_summary(self.sub)['current']['name'], 'Monthly')
        end = self.sub.expires_on
        self.pay(invoice)                                                # paid ahead: monthly still runs until its end
        bill = billing_summary(self.sub)
        self.assertEqual((bill['current']['name'], bill['current']['until']), ('Monthly', end))
        self.assertEqual((bill['next']['name'], bill['next']['starts'], bill['next']['paid']), ('Yearly', end + ONE, True))
        self.ended(-400)                                                 # later, inside the yearly period
        HandymanSubscription.objects.filter(pk=self.sub.pk).update(expires_on=end + 365 * ONE)
        Invoice.objects.filter(pk=invoice.pk).update(period_start=self.today - ONE, period_end=self.today + 300 * ONE)
        self.sub.refresh_from_db()
        bill = billing_summary(self.sub)
        self.assertEqual(bill['current']['name'], 'Yearly')
        self.assertIsNone(bill['next'])


class PaidInAdvanceTests(GraceBase):
    """Review of 28 Dec, point 1: the page shows the period that runs today; the prepaid one and the total come apart."""

    def setUp(self):
        super().setUp()
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        self.month = Invoice.objects.get(subscription=self.sub)
        self.client.force_login(self.handyman)

    def period(self, invoice, start, end):
        Invoice.objects.filter(pk=invoice.pk).update(period_start=start, period_end=end)

    def prepay(self, plan):
        """The renewal is invoiced and paid while the current period still runs."""
        self.sub.subscribe(plan, by=self.handyman)
        self.pay(self.sub.open_invoice or self.sub.issue_invoice())
        return self.sub.prepaid_invoice()

    def cards(self, page):
        return {c['code']: c['mine'] for c in page.context['plans']}

    def test_a_period_extended_by_an_administrator_stays_the_current_one(self):
        self.period(self.month, self.today - 60 * ONE, self.today - 30 * ONE)      # the paid month is long over
        self.ended(-25)                                                            # and the administrator extended it
        year, end = self.prepay('yearly'), self.today + 25 * ONE
        self.assertEqual(year.period_start, end + ONE)
        page = self.client.get(reverse('payments:my_subscription'))
        bill = page.context['bill']
        self.assertEqual((bill['current']['name'], bill['current']['until']), ('Monthly', end))
        self.assertEqual((bill['next']['name'], bill['next']['starts'], bill['next']['ends'], bill['next']['paid']),
                         ('Yearly', end + ONE, year.period_end, True))
        self.assertEqual((bill['period']['start'], bill['period']['end'], bill['period']['days_left']), (None, end, 25))
        self.assertEqual(bill['period']['total_days'], (year.period_end - self.today).days)
        self.assertEqual(self.cards(page), {'monthly': 'ending', 'yearly': 'next'})
        self.assertContains(page, 'Next period: Yearly, already paid')
        self.assertContains(page, 'Switch to Monthly')                             # after the year: not "Keep"
        self.assertContains(page, '25 days left')
        self.assertNotContains(page, 'class="bl-bar"')                             # no first day, so no bar

    def test_the_bar_shows_the_month_that_runs_not_the_prepaid_year(self):
        start, end = self.today - 20 * ONE, self.today + 9 * ONE                   # day 21 of 30
        self.period(self.month, start, end)
        self.ended(-9)
        year = self.prepay('yearly')
        page = self.client.get(reverse('payments:my_subscription'))
        self.assertEqual(page.context['bill']['period'], {
            'start': start, 'end': end, 'percent': 67, 'days_left': 9, 'total_days': (year.period_end - self.today).days})
        self.assertContains(page, '9 days left')
        self.assertContains(page, f"{(year.period_end - self.today).days} days in total")

    def test_free_days_inside_a_paid_month_lengthen_it(self):
        self.period(self.month, self.today - 10 * ONE, self.today + 9 * ONE)
        self.ended(-9)
        self.sub.admin_extend(self.admin, 20)
        self.sub.subscribe('yearly', by=self.handyman)                             # starts after the free days
        bill = billing_summary(self.sub)
        self.assertEqual((bill['period']['end'], bill['period']['percent']), (self.today + 29 * ONE, 25))
        self.assertEqual((bill['next']['starts'], bill['next']['paid']), (self.today + 30 * ONE, False))

    def test_the_same_plan_paid_ahead(self):
        end = self.sub.expires_on
        again = self.prepay('monthly')
        page = self.client.get(reverse('payments:my_subscription'))
        bill = page.context['bill']
        self.assertEqual((bill['period']['end'], bill['next']['starts'], bill['next']['ends']), (end, end + ONE, again.period_end))
        self.assertEqual(self.cards(page), {'monthly': 'current', 'yearly': ''})

    def test_another_switch_after_paying_ahead(self):
        end, year = self.sub.expires_on, self.prepay('yearly')
        self.assertIsNone(self.sub.subscribe('monthly', by=self.handyman))
        self.sub.refresh_from_db()
        page = self.client.get(reverse('payments:my_subscription'))
        coming = page.context['bill']['next']
        self.assertEqual((coming['name'], coming['starts']), ('Yearly', end + ONE))
        self.assertEqual(coming['then'], {'name': 'Monthly', 'starts': year.period_end + ONE})
        self.assertEqual(self.cards(page), {'monthly': 'current', 'yearly': 'prepaid'})
        self.assertContains(page, 'After that: Monthly')

    def test_cancelled_after_paying_ahead(self):
        self.prepay('yearly')
        self.sub.cancel(by=self.handyman)
        bill = billing_summary(self.sub)
        self.assertEqual((bill['current']['name'], bill['next']['name'], bill['next']['paid']), ('Monthly', 'Yearly', True))
        self.assertNotIn('then', bill['next'])

    def test_free_days_before_the_first_payment(self):
        Invoice.objects.filter(pk=self.month.pk).update(status=Invoice.CANCELLED)
        self.ended(-5)
        self.prepay('yearly')
        page = self.client.get(reverse('payments:my_subscription'))
        self.assertEqual(page.context['bill']['current']['name'], 'Free period')
        self.assertContains(page, 'Free days added by an administrator')
        self.assertEqual(self.cards(page), {'monthly': '', 'yearly': 'next'})

    def test_the_administrator_sees_the_same(self):
        end = self.sub.expires_on
        self.prepay('yearly')
        self.assertEqual(subscribers_per_plan(), {'monthly': 1})
        self.client.force_login(self.admin)
        row = self.client.get(reverse('payments:subscription_list')).context['rows'][0]
        self.assertEqual((row['plan_name'], row['next_plan'], row['next_from']), ('Monthly', 'Yearly', end + ONE))

    def test_once_the_prepaid_period_starts_it_is_the_current_one(self):
        year = self.prepay('yearly')
        self.period(self.month, self.today - 31 * ONE, self.today - ONE)
        self.period(year, self.today, self.today + 364 * ONE)
        self.ended(-364)
        bill = billing_summary(self.sub)
        self.assertEqual((bill['current']['name'], bill['period']['start'], bill['period']['days_left']), ('Yearly', self.today, 364))
        self.assertIsNone(bill['next'])
        self.assertIsNone(bill['period']['total_days'])


class GraceWordingTests(GraceBase):
    def test_no_late_payment_before_an_invoice_exists(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        self.ended(2)
        self.assertIsNone(self.sub.open_invoice)
        notice = billing_summary(self.sub)['notice']
        self.assertNotIn('late', notice['title'])
        self.assertIn('to renew', notice['title'])
        self.client.force_login(self.handyman)
        page = self.client.get(reverse('payments:my_subscription'))
        self.assertContains(page, 'no invoice yet')
        self.assertNotContains(page, 'nothing to pay now')

    def test_late_once_the_invoice_is_there(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        self.ended(2)
        self.sub.issue_invoice()
        self.assertIn('Your payment is late', billing_summary(self.sub)['notice']['title'])


class ReportedTransferTests(GraceBase):
    def setUp(self):
        super().setUp()
        self.invoice = self.sub.subscribe('monthly', by=self.handyman)
        self.report = InvoicePayment.objects.create(invoice=self.invoice, amount=self.invoice.total_amount,
                                                    date_received=self.today, reference='TRF-9', submitted_by=self.handyman)

    def test_the_handyman_cannot_cancel_while_a_transfer_is_checked(self):
        with self.assertRaisesMessage(ValidationError, 'Wait until the administrator confirms it'):
            self.sub.cancel(by=self.handyman)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.ISSUED)
        with self.assertRaisesMessage(ValidationError, 'A payment is already being processed'):
            self.sub.subscribe('yearly', by=self.handyman)

    def test_the_admin_must_check_the_bank_before_cancelling(self):
        with self.assertRaisesMessage(ValidationError, 'Check the bank first'):
            self.invoice.cancel(self.admin)
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, InvoicePayment.PENDING)
        self.client.force_login(self.admin)
        url = reverse('payments:invoice_cancel', args=[self.invoice.pk])
        page = self.client.post(url, follow=True)
        self.assertContains(page, 'Check the bank first')
        self.assertContains(page, 'No money arrived')
        self.client.post(url, {'no_money_received': '1'})
        self.invoice.refresh_from_db()
        self.report.refresh_from_db()
        self.assertEqual((self.invoice.status, self.report.status), (Invoice.CANCELLED, InvoicePayment.CLOSED))
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title=f'Transfer for {self.invoice.number} closed').exists())


class SavingTests(GraceBase):
    def test_the_percentage_is_rounded_like_the_amount(self):
        self.assertEqual(saving_percent(Decimal('100'), Decimal('1500')), 7)       # 6.67%
        self.assertEqual(saving_percent(Decimal('0'), Decimal('1500')), 0)
        SubscriptionPlan.objects.create(code='quarterly', name='Quarterly', months=3, price=Decimal('4200'))
        card = next(o for o in plan_options() if o['code'] == 'quarterly')
        monthly = next(o for o in plan_options() if o['code'] == 'monthly')
        full = monthly['price'] * 3
        self.assertEqual(card['saving'], full - Decimal('4200'))
        self.assertEqual(card['saving_percent'], saving_percent(card['saving'], full))
