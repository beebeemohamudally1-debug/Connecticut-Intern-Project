"""Finance reports: Payments Received, Payouts and Subscriptions (reports/finance.py)."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from payments.models import Invoice, InvoicePayment, Refund
from payments.payouts import HandymanPayout
from payments.subscriptions import HandymanSubscription
from payments.test_payouts import PayoutBase

TODAY = timezone.localdate()


class FinanceBase(PayoutBase):
    def setUp(self):
        super().setUp()
        self.admin.is_staff = True
        self.admin.save()
        self.handyman.first_name, self.handyman.last_name = 'Jean', 'Paul'
        self.handyman.save()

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
        self.lapsed = make('hand3', expires_on=TODAY - timedelta(days=2))
        self.cancelled = make('hand4', expires_on=TODAY - timedelta(days=2), auto_renew=False)
        self.new = make('hand5')

    @staticmethod
    def user(name):
        from django.contrib.auth import get_user_model
        return get_user_model().objects.create_user(name, password='x', role='handyman')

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

    def test_bad_filters(self):
        page = self.open('subscriptions', status='gold', plan='weekly')
        self.assertContains(page, 'Invalid subscription status selected.')
        self.assertContains(page, 'Invalid plan selected.')
        self.assertNotContains(page, 'Jean Paul')
