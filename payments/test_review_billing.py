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
