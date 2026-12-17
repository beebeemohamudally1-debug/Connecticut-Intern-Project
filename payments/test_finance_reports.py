"""The Finance & Accounting reports: who can open them, the totals, the date range and the CSV download."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from .test_payouts import PayoutBase


class FinanceReportTests(PayoutBase):
    def setUp(self):
        super().setUp()
        self.job = self.make_job()
        self.payout = self.pay(self.job)
        self.today = timezone.localdate()

    def open(self, kind='received', **query):
        return self.client.get(reverse('payments:finance_report', args=[kind]), query)

    def test_only_the_administrator_can_open_a_report(self):
        for user in (self.customer, self.handyman):
            self.client.force_login(user)
            self.assertEqual(self.open().status_code, 403)
        self.client.logout()
        self.assertEqual(self.open().status_code, 302)                      # sent to sign in

    def test_payments_received_shows_the_confirmed_transfer_and_total(self):
        self.client.force_login(self.admin)
        page = self.open('received')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'INV-')
        total = self.job.service_request.invoices.get().total_amount
        self.assertEqual(dict(page.context['totals'])['Received'], total)
        self.assertEqual(dict(page.context['totals'])['Net'], total)

    def test_payouts_report_shows_the_payout_and_its_total(self):
        self.client.force_login(self.admin)
        page = self.open('payouts')
        self.assertContains(page, self.payout.number)
        self.assertEqual(dict(page.context['totals'])['Paid out'], self.payout.amount)

    def test_subscriptions_report_opens_and_is_empty_without_subscriptions(self):
        self.client.force_login(self.admin)
        page = self.open('subscriptions')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Nothing to show')

    def test_an_unknown_report_falls_back_to_payments_received(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.open('nonsense').context['kind'], 'received')

    def test_the_date_range_filters_and_a_bad_range_is_explained(self):
        self.client.force_login(self.admin)
        future = (self.today + timedelta(days=30)).isoformat()
        empty = self.open('payouts', start=future)
        self.assertContains(empty, 'Nothing to show in this date range')
        reversed_range = self.open('payouts', start=future, end=self.today.isoformat())
        self.assertContains(reversed_range, 'cannot be after')
        self.assertContains(reversed_range, self.payout.number)             # nothing is filtered on a bad range
        self.assertContains(self.open('payouts', start='nope'), 'valid start date')

    def test_csv_download(self):
        self.client.force_login(self.admin)
        response = self.open('payouts', export='csv')
        self.assertEqual(response['Content-Type'], 'text/csv')
        body = response.content.decode()
        self.assertIn('Date paid,Payout', body)
        self.assertIn(self.payout.number, body)

    def test_csv_cells_that_look_like_formulas_are_written_as_text(self):
        from .finance_reports import _csv_safe
        self.assertEqual(_csv_safe('=1+1'), "'=1+1")
        self.assertEqual(_csv_safe('-'), '-')
        self.assertEqual(_csv_safe(Decimal('-5.00')), '-5.00')
        self.assertEqual(_csv_safe('-cmd'), "'-cmd")

    def test_the_sidebar_links_to_the_reports(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('payments:payout_list')), reverse('payments:finance_report'))


class DailyTasksTests(PayoutBase):
    def test_runs_every_task(self):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('run_daily_tasks', stdout=out)
        text = out.getvalue()
        for name in ('send_overdue_reminders', 'run_subscriptions', 'confirm_completed_jobs', 'archive_tickets'):
            self.assertIn(name, text)
        self.assertIn('All daily tasks finished', text)

    def test_one_failing_task_does_not_stop_the_others(self):
        from io import StringIO
        from unittest import mock
        from django.core.management import CommandError, call_command
        real = call_command
        calls = []

        def fake(name, *args, **kwargs):
            calls.append(name)
            if name == 'run_subscriptions':
                raise RuntimeError('boom')
            return real(name, *args, **kwargs)

        with mock.patch('payments.management.commands.run_daily_tasks.call_command', side_effect=fake):
            with self.assertRaises(CommandError):
                real('run_daily_tasks', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(calls, ['send_overdue_reminders', 'run_subscriptions', 'confirm_completed_jobs', 'archive_tickets'])


class InspectionInvoiceTests(PayoutBase):
    def request(self):
        from bookings.models import InspectionRequest, ServiceRequest, ServiceRequestAssignment
        sr = ServiceRequest.objects.create(customer=self.customer, status='assigned')
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman, status='accepted')
        InspectionRequest.objects.create(service_request=sr, handyman=self.handyman, reason='Hidden leak in the wall')
        return sr

    def test_the_fee_invoice_is_issued_from_the_request_and_once(self):
        from . import auto_invoice
        from .models import Invoice, inspection_fee
        sr = self.request()
        invoice = auto_invoice.issue_inspection_if_ready(sr)
        self.assertEqual((invoice.invoice_type, invoice.total_amount, invoice.reason),
                         ('inspection', inspection_fee(), 'Hidden leak in the wall'))
        self.assertIsNone(invoice.issued_by)                                    # issued by the system
        self.assertIsNone(auto_invoice.issue_inspection_if_ready(sr))           # a second call changes nothing
        self.assertEqual(Invoice.objects.filter(request=sr, invoice_type='inspection').count(), 1)

    def test_the_customer_and_admins_are_told(self):
        from notifications.models import Notification
        from . import auto_invoice
        self.admin.is_staff = True
        self.admin.save()
        auto_invoice.issue_inspection_if_ready(self.request())
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title='Invoice for the inspection visit').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title='Inspection invoice issued').exists())

    def test_nothing_is_issued_for_a_cancelled_request(self):
        from . import auto_invoice
        sr = self.request()
        sr.status = 'cancelled'
        sr.save()
        self.assertIsNone(auto_invoice.issue_inspection_if_ready(sr))

    def test_the_fee_follows_the_settings_page(self):
        from site_settings.models import SiteSettings
        from . import auto_invoice
        SiteSettings.objects.create(inspection_fee=Decimal('750'))
        self.assertEqual(auto_invoice.issue_inspection_if_ready(self.request()).total_amount, Decimal('750'))


class PayoutTicketLinkTests(PayoutBase):
    def test_the_handyman_can_raise_a_payout_ticket_from_the_payout_and_the_statement(self):
        payout = self.pay(self.make_job())
        self.client.force_login(self.handyman)
        page = self.client.get(reverse('payments:payout_detail', args=[payout.pk]))
        self.assertContains(page, f"{reverse('helpdesk:new')}?category=payout&amp;job={payout.job_id}")
        statement = self.client.get(reverse('payments:batch_detail', args=[payout.batch_id]))
        self.assertContains(statement, f"{reverse('helpdesk:new')}?category=payout")
        ticket_page = self.client.get(f"{reverse('helpdesk:new')}?category=payout&job={payout.job_id}")
        self.assertEqual(ticket_page.context['form'].initial.get('category'), 'payout')

    def test_the_admin_does_not_see_the_handyman_link(self):
        payout = self.pay(self.make_job())
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(reverse('payments:payout_detail', args=[payout.pk])), 'Raise a payout ticket')
