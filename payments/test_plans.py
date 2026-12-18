"""Subscription plans in the database: the rules, the copy on each invoice, and the administrator's pages."""
from datetime import timedelta
from decimal import Decimal
from importlib import import_module

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Invoice
from .plans import SubscriptionPlan, default_plan, get_plan, plan_options
from .subscriptions import HandymanSubscription, add_months, run_daily
from .test_invoicing import make_user
from .test_subscriptions import make_handyman


class PlanBase(TestCase):
    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.handyman = make_handyman('kevin', 'kevin@example.com')
        self.sub = HandymanSubscription.for_handyman(self.handyman)
        self.today = timezone.localdate()

    def plan(self, name='Quarterly', price='4200.00', months=3, **more):
        return SubscriptionPlan(name=name, price=Decimal(price), months=months, **more).save_by(self.admin)

    def pay(self, invoice):
        invoice.record_payment(self.admin, amount=invoice.total_amount, date_received=self.today,
                               method='bank_transfer', reference='TRF', received=True, clear=True)
        invoice.refresh_from_db()
        self.sub.refresh_from_db()


class PlanRulesTests(PlanBase):
    def test_a_new_plan_gets_a_code_that_never_changes(self):
        plan = self.plan('Three  months')
        self.assertEqual((plan.name, plan.code, plan.sort_order), ('Three months', 'three-months', 3))
        plan.name = 'Quarterly'
        plan.save_by(self.admin)
        self.assertEqual(SubscriptionPlan.objects.get(pk=plan.pk).code, 'three-months')
        self.assertEqual(plan.updated_by, self.admin)

    def test_two_plans_with_similar_names_get_different_codes(self):
        self.assertEqual([self.plan('Pro plan').code, self.plan('Pro  plan!').code], ['pro-plan', 'pro-plan-2'])
        self.assertEqual(self.plan('***').code, 'plan')

    def test_wrong_values_are_refused(self):
        for wrong in ({'price': '0'}, {'price': '-5'}, {'price': '10.555'}, {'months': 0}, {'months': 25},
                      {'name': ''}, {'name': 'monthly'}, {'name': ' MONTHLY '}):
            with self.subTest(wrong=wrong), self.assertRaises(ValidationError):
                self.plan(**wrong)
        self.assertEqual(SubscriptionPlan.objects.count(), 2)

    def test_the_database_refuses_them_too(self):
        for wrong in ({'price': 0}, {'months': 0}, {'name': 'MONTHLY'}):
            with self.subTest(wrong=wrong), self.assertRaises(IntegrityError), transaction.atomic():
                SubscriptionPlan.objects.create(**{'code': 'x', 'name': 'X', 'price': 10, 'months': 1, **wrong})

    def test_only_an_administrator_changes_plans(self):
        with self.assertRaises(ValidationError):
            SubscriptionPlan(name='Mine', price=1, months=1).save_by(self.handyman)
        with self.assertRaises(ValidationError):
            SubscriptionPlan.switch(get_plan('yearly').pk, False, self.handyman)

    def test_one_plan_always_stays_on_offer(self):
        SubscriptionPlan.switch(get_plan('monthly').pk, False, self.admin)
        with self.assertRaisesMessage(ValidationError, 'Yearly is the only plan on offer'):
            SubscriptionPlan.switch(get_plan('yearly').pk, False, self.admin)
        self.assertTrue(get_plan('yearly').is_active)
        self.assertFalse(SubscriptionPlan.switch(get_plan('yearly').pk, True, self.admin).changed)    # already on

    def test_the_cards_show_the_saving_against_the_shortest_plan(self):
        self.plan()
        cards = {card['code']: card for card in plan_options()}
        self.assertEqual(cards['quarterly']['saving'], Decimal('300.00'))
        self.assertEqual((cards['yearly']['saving'], cards['yearly']['saving_percent']), (Decimal('2700.00'), 15))
        self.assertEqual([code for code, card in cards.items() if card['best']], ['yearly'])
        self.assertEqual(cards['monthly']['saving'], 0)

    def test_lengths_read_well(self):
        self.assertEqual([SubscriptionPlan(months=m).length for m in (1, 3, 12, 18, 24)],
                         ['1 month', '3 months', '1 year', '18 months', '2 years'])


class PlanOnInvoiceTests(PlanBase):
    def test_a_three_month_plan_covers_exactly_three_months(self):
        self.plan()
        invoice = self.sub.subscribe('quarterly', by=self.handyman)
        self.assertEqual((invoice.plan_name, invoice.plan_months, invoice.total_amount), ('Quarterly', 3, Decimal('4200.00')))
        self.pay(invoice)
        self.assertEqual(self.sub.expires_on, add_months(self.today, 3) - timedelta(days=1))
        self.assertEqual((invoice.period_start, invoice.period_end), (self.today, self.sub.expires_on))

    def test_an_edit_never_changes_an_issued_invoice(self):
        plan = self.plan()
        invoice = self.sub.subscribe('quarterly', by=self.handyman)
        plan.name, plan.price, plan.months = 'Half year', Decimal('8000.00'), 6
        plan.save_by(self.admin)
        invoice.refresh_from_db()
        self.assertEqual((invoice.plan_label, invoice.total_amount, invoice.plan_months), ('Quarterly', Decimal('4200.00'), 3))
        self.pay(invoice)
        self.assertEqual(self.sub.expires_on, add_months(self.today, 3) - timedelta(days=1))       # what was paid for
        following = HandymanSubscription.objects.get(pk=self.sub.pk).issue_invoice()
        self.assertEqual((following.plan_label, following.total_amount, following.plan_months), ('Half year', Decimal('8000.00'), 6))

    def test_a_plan_that_is_switched_off_is_closed_to_new_subscribers(self):
        SubscriptionPlan.switch(get_plan('monthly').pk, False, self.admin)
        with self.assertRaisesMessage(ValidationError, 'no longer offered'):
            self.sub.subscribe('monthly', by=self.handyman)
        self.assertNotIn('monthly', [card['code'] for card in plan_options()])
        self.assertEqual(default_plan().code, 'yearly')
        self.assertEqual(HandymanSubscription.for_handyman(make_handyman('new')).plan, 'yearly')

    def test_a_handyman_who_never_paid_moves_to_a_plan_on_offer(self):
        SubscriptionPlan.switch(get_plan('monthly').pk, False, self.admin)
        self.assertIn('MUR 15,300.00', ' '.join(run_daily(dry_run=True)['lines']))
        run_daily()
        self.assertEqual(self.sub.invoices.get().plan_label, 'Yearly')
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.plan, 'yearly')

    def test_a_subscriber_keeps_a_plan_that_is_switched_off(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        SubscriptionPlan.switch(get_plan('monthly').pk, False, self.admin)
        run_daily(today=self.sub.expires_on)
        self.assertEqual(self.sub.invoices.get(status='issued').plan_label, 'Monthly')
        self.assertIn('monthly', [card['code'] for card in plan_options(keep='monthly')])

    def test_but_not_after_cancelling(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        self.sub.cancel(by=self.handyman)
        SubscriptionPlan.switch(get_plan('monthly').pk, False, self.admin)
        with self.assertRaisesMessage(ValidationError, 'no longer offered'):
            HandymanSubscription.objects.get(pk=self.sub.pk).subscribe('monthly', by=self.handyman)


class MigrationTests(PlanBase):
    """0022 on a database that already has subscriptions."""

    def run_it(self):
        import_module('payments.migrations.0022_first_plans').create_plans_and_fill_invoices(apps, None)

    @override_settings(SUBSCRIPTION_MONTHLY_FEE='1750.00')
    def test_todays_prices_and_the_old_invoices_are_kept(self):
        invoices = [self.sub.subscribe(code, by=self.handyman) for code in ('monthly', 'yearly')]
        Invoice.objects.update(plan_name='', plan_months=None)
        SubscriptionPlan.objects.all().delete()
        self.run_it()
        self.run_it()                                                       # a second time changes nothing
        self.assertEqual(list(SubscriptionPlan.objects.values_list('code', 'price', 'months')),
                         [('monthly', Decimal('1750.00'), 1), ('yearly', Decimal('15300.00'), 12)])
        for invoice, label, months in zip(invoices, ('Monthly', 'Yearly'), (1, 12)):
            invoice.refresh_from_db()
            self.assertEqual((invoice.plan_label, invoice.plan_months), (label, months))


class ManagePlansPageTests(PlanBase):
    def setUp(self):
        super().setUp()
        self.monthly, self.yearly = get_plan('monthly'), get_plan('yearly')
        self.client.force_login(self.admin)
        self.list = reverse('payments:plan_list')

    def add(self, **data):
        return self.client.post(reverse('payments:plan_add'), {'name': 'Quarterly', 'price': '4200.00', 'months': '3',
                                                               'description': '', 'sort_order': '', **data})

    def edit(self, plan, **data):
        return self.client.post(reverse('payments:plan_edit', args=[plan.pk]), {
            'name': plan.name, 'price': plan.price, 'months': plan.months, 'description': plan.description,
            'sort_order': plan.sort_order, **data}, follow=True)

    def switch(self, plan, on):
        return self.client.post(reverse('payments:plan_switch', args=[plan.pk]), {'on': on}, follow=True)

    def test_only_administrators(self):
        pages = [self.list, reverse('payments:plan_add'), reverse('payments:plan_edit', args=[self.monthly.pk]),
                 reverse('payments:plan_switch', args=[self.monthly.pk])]
        for user in (self.handyman, make_user('cust', 'customer')):
            self.client.force_login(user)
            for url in pages:
                self.assertEqual(self.client.get(url).status_code, 403, url)
                self.assertEqual(self.client.post(url, {'on': '0'}).status_code, 403, url)
        self.client.logout()
        for url in pages:
            self.assertEqual(self.client.get(url).status_code, 302, url)
        self.assertTrue(get_plan('monthly').is_active)

    def test_list_shows_the_plans_with_the_way_back(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        page = self.client.get(self.list)
        self.assertContains(page, f'href="{reverse("payments:subscription_list")}">&larr; Back to Subscriptions')
        self.assertEqual({plan.code: plan.subscribers for plan in page.context['plans']}, {'monthly': 1, 'yearly': 0})
        for text in ('15,300.00', '1,275.00', '1 year', '1 active subscriber.'):
            self.assertContains(page, text)
        self.assertContains(self.client.get(reverse('payments:subscription_list')), self.list)

    def test_add_a_plan_and_a_handyman_can_choose_it(self):
        self.assertRedirects(self.add(description='Every three months.'), self.list)
        plan = get_plan('quarterly')
        self.assertEqual((plan.price, plan.months, plan.is_active, plan.updated_by), (Decimal('4200.00'), 3, True, self.admin))
        self.client.force_login(self.handyman)
        self.assertContains(self.client.get(reverse('payments:my_subscription')), 'Quarterly')
        self.client.post(reverse('payments:subscription_subscribe'), {'plan': 'quarterly'})
        self.assertEqual(self.sub.invoices.get().total_amount, Decimal('4200.00'))

    def test_sending_the_form_twice_makes_one_plan(self):
        self.add(), self.add()
        self.assertEqual(SubscriptionPlan.objects.count(), 3)

    def test_mistakes_are_shown_beside_the_field_and_nothing_typed_is_lost(self):
        for field, value, message in (('name', '', 'Enter a name for the plan.'), ('name', 'MONTHLY', 'Another plan already has this name.'),
                                      ('price', '0', 'The price must be more than 0.'), ('price', 'abc', 'Enter the price as a number'),
                                      ('price', '10.555', '2 decimal places'), ('months', '25', 'at most 24 months'),
                                      ('months', '1.5', 'whole number'), ('price', '99999999999', '10 digits')):
            with self.subTest(field=field, value=value):
                page = self.add(**{'description': 'Kept text', field: value})
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, f'id="{field}-error"')
                self.assertContains(page, message)
                self.assertContains(page, 'Kept text')
        self.assertEqual(SubscriptionPlan.objects.count(), 2)

    def test_edit_shows_who_is_affected_and_keeps_issued_invoices(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        waiting = HandymanSubscription.for_handyman(make_handyman('marc')).subscribe('monthly')
        page = self.client.get(reverse('payments:plan_edit', args=[self.monthly.pk]))
        self.assertEqual(page.context['impact'], {'subscribers': 1, 'waiting': 1})
        page = self.edit(self.monthly, price='1800.00')
        self.assertContains(page, 'Monthly was saved. 1 handyman on this plan will see the change from their next invoice.')
        waiting.refresh_from_db()
        self.assertEqual(waiting.total_amount, Decimal('1500.00'))
        self.assertEqual(get_plan('monthly').price, Decimal('1800.00'))

    def test_a_wrong_edit_keeps_the_saved_name_in_the_title(self):
        page = self.edit(self.monthly, name='Yearly')
        self.assertContains(page, 'Edit Monthly')
        self.assertContains(page, 'Another plan already has this name.')
        self.assertEqual(get_plan('monthly').name, 'Monthly')

    def test_saving_without_a_change_says_so(self):
        self.assertContains(self.edit(self.monthly), 'Nothing was changed on Monthly.')
        self.assertIsNone(get_plan('monthly').updated_by)

    def test_switch_off_and_on(self):
        self.pay(self.sub.subscribe('monthly', by=self.handyman))
        self.assertContains(self.switch(self.monthly, '0'), 'Monthly is no longer offered. 1 handyman already on it can keep it.')
        self.assertContains(self.switch(self.yearly, '0'), 'Yearly is the only plan on offer')
        self.assertEqual([plan.code for plan in SubscriptionPlan.objects.filter(is_active=True)], ['yearly'])
        self.assertContains(self.switch(self.monthly, '1'), 'Monthly is on offer again.')
        self.assertNotContains(self.switch(self.monthly, '1'), 'on offer again.')                 # sent twice

    def test_unknown_plan_is_not_found_and_get_never_switches(self):
        self.assertEqual(self.client.get(reverse('payments:plan_edit', args=[999])).status_code, 404)
        self.assertEqual(self.client.post(reverse('payments:plan_switch', args=[999])).status_code, 404)
        self.assertEqual(self.client.get(reverse('payments:plan_switch', args=[self.monthly.pk])).status_code, 405)

    def test_the_number_of_queries_does_not_grow(self):
        with self.assertNumQueries(self._queries()):
            self.client.get(self.list)

    def _queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection, ) as few:
            self.client.get(self.list)
        for n in range(4):
            self.plan(f'Extra {n}')
        return len(few)
