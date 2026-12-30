"""Finance reports: Payments Received, Payouts and Subscriptions (reports/finance.py)."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from payments.models import Invoice, InvoicePayment, Refund
from payments.payouts import HandymanPayout
from payments.plans import SubscriptionPlan
from payments.subscriptions import HandymanSubscription
from payments.test_payouts import PayoutBase

TODAY = timezone.localdate()


def approve(handyman):
    """An approved handyman profile: subscription invoices are only issued to approved handymen."""
    HandymanProfile.objects.update_or_create(user=handyman, defaults={'status': HandymanProfile.STATUS_ACTIVE})
    return handyman


class FinanceBase(PayoutBase):
    def setUp(self):
        super().setUp()
        self.admin.is_staff = True
        self.admin.save()
        self.handyman.first_name, self.handyman.last_name = 'Jean', 'Paul'
        self.handyman.save()
        for handyman in (self.handyman, self.other_handyman):            # only approved handymen are invoiced
            approve(handyman)

    def open(self, name, **filters):
        self.client.force_login(self.admin)
        return self.client.get(reverse(f'reports:{name}'), filters)


class AccessTests(FinanceBase):
    def test_only_admins_can_open_the_reports(self):
        for name in ('payments_received', 'payouts', 'subscriptions'):
            url = reverse(f'reports:{name}')
            self.client.logout()
            self.assertEqual(self.client.get(url).status_code, 302)                # not logged in
            for user in (self.customer, self.handyman):
                self.client.force_login(user)
                self.assertEqual(self.client.get(url).status_code, 403)
            self.client.force_login(self.admin)
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_tabs_on_every_report(self):
        for name, title in (('job_summary', 'Job Summary Report'), ('payments_received', 'Payments Received Report'),
                            ('payouts', 'Payouts Report'), ('subscriptions', 'Subscriptions Report')):
            page = self.open(name)
            self.assertContains(page, title)
            for other in ('job_summary', 'payments_received', 'payouts', 'subscriptions'):
                self.assertContains(page, f'href="{reverse(f"reports:{other}")}"')
            self.assertContains(page, 'aria-current="page"', count=1)

    def test_empty_reports(self):
        self.assertContains(self.open('payments_received'), 'No confirmed payments for these filters.')
        self.assertContains(self.open('payouts'), 'No payouts for these filters.')
        self.assertContains(self.open('subscriptions'), 'No subscriptions for these filters.')


class PaymentsReceivedTests(FinanceBase):
    def setUp(self):
        super().setUp()
        self.job = self.make_job()                                       # job invoice paid today (confirmed)
        self.invoice = Invoice.objects.get(request=self.job.service_request, invoice_type=Invoice.JOB)
        self.paid = self.invoice.total_amount

    def test_counts_confirmed_payments_only(self):
        other = self.make_job(pay_invoice=False)
        invoice = Invoice.objects.get(request=other.service_request, invoice_type=Invoice.JOB)
        invoice.record_payment(self.admin, amount=Decimal('100.00'), date_received=TODAY)    # awaiting check
        page = self.open('payments_received')
        self.assertEqual(page.context['received'], self.paid)
        self.assertEqual(page.context['payment_count'], 1)
        self.assertEqual(page.context['waiting_count'], 1)
        self.assertEqual(page.context['waiting_total'], Decimal('100.00'))
        self.assertContains(page, self.invoice.number)
        self.assertContains(page, self.job.service_request.reference)
        self.assertNotContains(page, invoice.number)

    def test_refunds_and_net(self):
        payment = self.invoice.payments.get()
        Refund.objects.create(invoice=self.invoice, payment=payment, reason=Refund.OVERPAYMENT, amount=Decimal('500.00'),
                              status=Refund.COMPLETED, completed_at=timezone.now())
        Refund.objects.create(invoice=self.invoice, reason=Refund.OTHER, amount=Decimal('70.00'))       # not sent yet
        Refund.objects.create(invoice=self.invoice, kind=Refund.CREDIT, reason=Refund.OTHER, amount=Decimal('30.00'),
                              status=Refund.COMPLETED, completed_at=timezone.now())                   # a credit, no money out
        page = self.open('payments_received')
        self.assertEqual(page.context['refunded'], Decimal('500.00'))
        self.assertEqual(page.context['net'], self.paid - Decimal('500.00'))

    def test_dates_and_type(self):
        payment = self.invoice.payments.get()
        InvoicePayment.objects.filter(pk=payment.pk).update(date_received=TODAY - timedelta(days=10))
        week_ago = (TODAY - timedelta(days=7)).isoformat()
        self.assertEqual(self.open('payments_received', start_date=week_ago).context['payment_count'], 0)
        self.assertEqual(self.open('payments_received', end_date=week_ago).context['payment_count'], 1)
        self.assertEqual(self.open('payments_received', type='job').context['payment_count'], 1)
        self.assertEqual(self.open('payments_received', type='subscription').context['payment_count'], 0)

    def test_bad_filters_show_an_error_and_no_rows(self):
        page = self.open('payments_received', type='cash', start_date='2026-13-01')
        self.assertContains(page, 'Invalid payment type selected.')
        self.assertContains(page, 'Invalid start date.')
        self.assertNotContains(page, self.invoice.number)
        page = self.open('payments_received', start_date='2026-12-10', end_date='2026-12-01')
        self.assertContains(page, 'Start date cannot be later than end date.')

    def test_subscription_payment_shows_the_handyman(self):
        sub = HandymanSubscription.for_handyman(self.handyman)
        invoice = sub.issue_invoice()
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY, clear=True)
        page = self.open('payments_received', type='subscription')
        self.assertEqual(page.context['payment_count'], 1)
        self.assertContains(page, 'Jean Paul')
        self.assertContains(page, invoice.number)

    def test_pages_of_five_but_print_has_every_row(self):
        for _ in range(6):
            self.make_job()
        page = self.open('payments_received')
        self.assertEqual(page.context['payment_count'], 7)
        self.assertEqual(page.content.decode().count('class="is-off"'), 2)
        self.assertContains(page, 'Showing 1–5 of 7 payments')


class PayoutsReportTests(FinanceBase):
    def setUp(self):
        super().setUp()
        self.first = self.pay(self.make_job())
        self.first.confirm(self.handyman)                               # confirmed by the handyman

    def test_totals_and_rows(self):
        second = self.pay(self.make_job(), labour_amount=Decimal('5000.00'), materials_amount=Decimal('0.00'))
        page = self.open('payouts')
        self.assertEqual(page.context['paid_out'], self.first.amount + second.amount)
        self.assertEqual(page.context['labour'], Decimal('13000.00'))
        self.assertEqual(page.context['materials'], Decimal('850.00'))
        self.assertEqual(page.context['payout_count'], 2)
        self.assertEqual(page.context['waiting_count'], 1)                # the second is not confirmed yet
        self.assertContains(page, second.number)
        self.assertContains(page, second.job.service_request.reference)
        self.assertContains(page, 'Jean Paul')

    def test_filters(self):
        self.handyman, mine = self.other_handyman, self.handyman
        other = self.pay(self.make_job())
        page = self.open('payouts', handyman=str(mine.pk))
        self.assertEqual([p.pk for p in page.context['rows']], [self.first.pk])
        page = self.open('payouts', status=HandymanPayout.PAID)
        self.assertEqual([p.pk for p in page.context['rows']], [other.pk])
        page = self.open('payouts', status=HandymanPayout.CONFIRMED)
        self.assertEqual([p.pk for p in page.context['rows']], [self.first.pk])
        HandymanPayout.objects.filter(pk=other.pk).update(date_paid=TODAY - timedelta(days=30))
        page = self.open('payouts', start_date=(TODAY - timedelta(days=1)).isoformat())
        self.assertEqual([p.pk for p in page.context['rows']], [self.first.pk])

    def test_bad_filters(self):
        page = self.open('payouts', handyman='999', status='cash')
        self.assertContains(page, 'Invalid handyman selected.')
        self.assertContains(page, 'Invalid payout status selected.')
        self.assertNotContains(page, self.first.number)
        self.assertContains(self.open('payouts', handyman=str(self.customer.pk)), 'Invalid handyman selected.')


class SubscriptionsReportTests(FinanceBase):
    def setUp(self):
        super().setUp()
        make = lambda name, **kw: HandymanSubscription.objects.create(handyman=self.user(name), **kw)
        self.active = HandymanSubscription.objects.create(handyman=self.handyman, plan='yearly',
                                                          expires_on=TODAY + timedelta(days=200))
        self.expiring = HandymanSubscription.objects.create(handyman=self.other_handyman,
                                                            expires_on=TODAY + timedelta(days=3))
        self.lapsed = make('hand3', expires_on=TODAY - timedelta(days=8))    # after the 7 days of grace
        self.cancelled = make('hand4', expires_on=TODAY - timedelta(days=2), auto_renew=False)
        self.new = make('hand5')

    @staticmethod
    def user(name):
        from django.contrib.auth import get_user_model
        return approve(get_user_model().objects.create_user(name, password='x', role='handyman'))

    def test_counts_and_statuses(self):
        invoice = self.lapsed.issue_invoice()                            # lapsed with an open invoice = awaiting
        page = self.open('subscriptions')
        ctx = page.context
        self.assertEqual((ctx['active_count'], ctx['expiring_count'], ctx['awaiting_count'], ctx['ended_count']),
                         (2, 1, 1, 1))
        self.assertEqual(len(ctx['rows']), 5)
        self.assertContains(page, 'Expiring soon')
        self.assertContains(page, '3 days left')
        self.assertContains(page, 'Not subscribed')
        self.assertEqual(invoice.status, Invoice.ISSUED)

    def test_status_and_plan_filters(self):
        rows = lambda **f: {s.pk for s in self.open('subscriptions', **f).context['rows']}
        self.assertEqual(rows(status='expiring'), {self.expiring.pk})
        self.assertEqual(rows(status='active'), {self.active.pk, self.expiring.pk})
        self.assertEqual(rows(status='lapsed'), {self.lapsed.pk})
        self.assertEqual(rows(status='cancelled'), {self.cancelled.pk})
        self.assertEqual(rows(status='new'), {self.new.pk})
        self.assertEqual(rows(plan='yearly'), {self.active.pk})

    def test_money_received_and_last_payment(self):
        invoice = self.expiring.issue_invoice()
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY - timedelta(days=40), clear=True)
        page = self.open('subscriptions')
        self.assertEqual(page.context['received'], invoice.total_amount)
        row = next(s for s in page.context['rows'] if s.pk == self.expiring.pk)
        self.assertEqual(row.last_payment.invoice, invoice)
        self.assertContains(page, invoice.number)
        later = self.open('subscriptions', start_date=(TODAY - timedelta(days=7)).isoformat())
        self.assertEqual(later.context['received'], Decimal('0.00'))
        self.assertEqual(len(later.context['rows']), 5)                  # the dates only filter the money

    def cards(self, **filters):
        ctx = self.open('subscriptions', **filters).context
        return (ctx['active_count'], ctx['expiring_count'], ctx['awaiting_count'], ctx['ended_count'], len(ctx['rows']))

    def test_cards_follow_the_status_filter(self):
        self.lapsed.issue_invoice()                                      # lapsed + open invoice = awaiting
        self.assertEqual(self.cards(), (2, 1, 1, 1, 5))                  # all statuses
        self.assertEqual(self.cards(status='active'), (2, 1, 0, 0, 2))
        self.assertEqual(self.cards(status='expiring'), (1, 1, 0, 0, 1))
        self.assertEqual(self.cards(status='awaiting'), (0, 0, 1, 0, 1))
        self.assertEqual(self.cards(status='cancelled'), (0, 0, 0, 1, 1))
        self.assertEqual(self.cards(status='lapsed'), (0, 0, 0, 0, 0))   # the only lapsed one is now awaiting
        self.assertEqual(self.cards(status='new'), (0, 0, 0, 0, 1))
        self.assertEqual(self.cards(status='cancelling'), (0, 0, 0, 0, 0))

    def test_grace_period_has_its_own_status_and_card(self):
        HandymanSubscription.objects.filter(pk=self.lapsed.pk).update(expires_on=TODAY - timedelta(days=2))
        page = self.open('subscriptions', status='grace')
        self.assertEqual([s.pk for s in page.context['rows']], [self.lapsed.pk])
        self.assertEqual(page.context['grace_count'], 1)
        self.assertContains(page, f'Can work until {TODAY + timedelta(days=5):%d %b %Y}')
        self.assertEqual(self.cards(), (2, 1, 0, 1, 5))                  # counted once: not active, not awaiting

    def test_a_new_plan_is_in_the_filter(self):
        SubscriptionPlan(name='Quarterly', price=Decimal('4200'), months=3).save_by(self.admin)
        HandymanSubscription.objects.filter(pk=self.new.pk).update(plan='quarterly')
        page = self.open('subscriptions', plan='quarterly')
        self.assertEqual([s.pk for s in page.context['rows']], [self.new.pk])

    def test_cancelling_counts_as_active(self):
        HandymanSubscription.objects.filter(pk=self.active.pk).update(auto_renew=False)
        self.assertEqual(self.cards(status='cancelling'), (1, 0, 0, 0, 1))

    def test_received_follows_the_status_filter(self):
        paid = []
        for sub in (self.expiring, self.lapsed):
            invoice = sub.issue_invoice()
            invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY, clear=True)
            paid.append(invoice.total_amount)
        received = lambda **f: self.open('subscriptions', **f).context['received']
        self.assertEqual(received(), sum(paid))
        self.assertEqual(received(status='active'), sum(paid))          # paying renewed the lapsed one too
        self.assertEqual(received(status='expiring'), Decimal('0.00'))  # both now run well past 7 days
        # paying renewed the lapsed one, so nothing is left under Lapsed: no rows and no money
        page = self.open('subscriptions', status='lapsed')
        self.assertEqual((len(page.context['rows']), page.context['received']), (0, Decimal('0.00')))
        self.assertEqual(received(status='cancelled'), Decimal('0.00'))
        self.assertEqual(received(status='active', start_date=(TODAY + timedelta(days=1)).isoformat()), Decimal('0.00'))

    def test_received_with_status_and_plan(self):
        invoice = self.active.issue_invoice()                            # yearly plan
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY, clear=True)
        received = lambda **f: self.open('subscriptions', **f).context['received']
        self.assertEqual(received(status='active', plan='yearly'), invoice.total_amount)
        self.assertEqual(received(status='active', plan='monthly'), Decimal('0.00'))
        self.assertEqual(self.cards(status='active', plan='monthly'), (1, 1, 0, 0, 1))

    def test_a_cancelled_handyman_with_old_payments(self):
        HandymanSubscription.objects.filter(pk=self.cancelled.pk).update(auto_renew=True)   # paid while still on
        self.cancelled.refresh_from_db()
        invoice = self.cancelled.issue_invoice()
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=TODAY - timedelta(days=60), clear=True)
        HandymanSubscription.objects.filter(pk=self.cancelled.pk).update(auto_renew=False, expires_on=TODAY - timedelta(days=2))
        page = self.open('subscriptions', status='cancelled')
        self.assertEqual(page.context['received'], invoice.total_amount)
        self.assertEqual(self.open('subscriptions', status='active').context['received'], Decimal('0.00'))
        self.assertContains(page, invoice.number)

    def test_bad_filters(self):
        page = self.open('subscriptions', status='gold', plan='weekly')
        self.assertContains(page, 'Invalid subscription status selected.')
        self.assertContains(page, 'Invalid plan selected.')
        self.assertNotContains(page, 'Jean Paul')
