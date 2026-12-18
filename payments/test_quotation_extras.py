"""Quotation hours and checks, validity and expiry, the "price may change on site" flag, and the daily runner."""
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from notifications.models import Notification

from .expiry import expire_quotations
from .models import Quotation
from .quotations import revise_service_quotation
from .test_service_quotation import ServiceFlowBase


class HoursTests(ServiceFlowBase):
    def test_hours_are_saved(self):
        q = self.submit(estimated_hours='2.5')
        self.assertEqual(q.estimated_hours, Decimal('2.50'))
        self.assertEqual(q.status, Quotation.SENT)

    def test_hours_must_make_sense(self):
        for bad in ('0', '-1', 'abc', '1000'):
            with self.assertRaises(ValidationError, msg=bad):
                self.submit(estimated_hours=bad)

    def test_missing_hours_is_not_checked_unless_the_setting_asks(self):
        self.assertEqual(self.submit().status, Quotation.SENT)

    @override_settings(QUOTATION_REQUIRE_HOURS=True)
    def test_missing_hours_holds_the_quotation(self):
        q = self.submit()
        self.assertEqual(q.status, Quotation.HELD)
        self.assertIn('Missing hours', q.hold_reasons)
        self.assertEqual(self.submit_again_with_hours(q).status, Quotation.SENT)

    def submit_again_with_hours(self, held):
        held.status = Quotation.RETURNED
        held.save()
        return revise_service_quotation(self.handyman, held, work_to_do='Replace the leaking kitchen tap and washer',
                                        parts_or_areas='Kitchen sink', labour_amount='1000', estimated_hours='2')

    @override_settings(QUOTATION_MIN_HOURLY_RATE='200', QUOTATION_MAX_HOURLY_RATE='900')
    def test_hours_against_price(self):
        ok = self.submit(estimated_hours='2')                                        # MUR 500 an hour
        self.assertEqual(ok.status, Quotation.SENT)
        ok.status = Quotation.RETURNED
        ok.save()
        slow = self.revise(ok, '10')                                                 # MUR 100 an hour
        self.assertEqual(slow.status, Quotation.HELD)
        self.assertIn('below the usual MUR 200.00', slow.hold_reasons)
        slow.status = Quotation.RETURNED
        slow.save()
        quick = self.revise(slow, '1')                                               # MUR 1,000 an hour
        self.assertEqual(quick.status, Quotation.HELD)
        self.assertIn('above the usual MUR 900.00', quick.hold_reasons)

    def revise(self, quotation, hours):
        return revise_service_quotation(self.handyman, quotation, work_to_do='Replace the leaking kitchen tap and washer',
                                        parts_or_areas='Kitchen sink', labour_amount='1000', estimated_hours=hours)

    def test_no_rate_check_without_limits(self):
        self.assertEqual(self.submit(estimated_hours='0.25').status, Quotation.SENT)

    def test_the_form_asks_for_hours(self):
        self.client.force_login(self.handyman)
        url = reverse('payments:estimate_submit', args=[self.req.pk])
        data = {'service': self.any_service(), 'work_to_do': 'Fix the leak under the bathroom basin',
                'parts_or_areas': 'Bathroom', 'labour_amount': '800', 'note': ''}
        page = self.client.post(url, data)
        self.assertEqual(page.status_code, 200)
        self.assertFalse(Quotation.objects.exists())
        self.assertContains(page, 'Estimated hours')
        self.client.post(url, {**data, 'estimated_hours': '3'})
        self.assertEqual(Quotation.objects.get().estimated_hours, Decimal('3.00'))

    def test_the_customer_sees_the_hours(self):
        q = self.submit(estimated_hours='3')
        self.client.force_login(self.customer)
        page = self.client.get(reverse('payments:quotation_detail', args=[q.pk]))
        self.assertContains(page, 'Estimated hours')


class SubjectToChangeTests(ServiceFlowBase):
    def test_flag_is_shown_to_the_customer_and_on_the_pdf(self):
        q = self.submit(subject_to_change=True, estimated_hours='2')
        self.assertTrue(q.subject_to_change)
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('payments:quotation_detail', args=[q.pk])), 'Price may change on site')
        with patch('payments.pdf_views.payment_document_pdf') as pdf:
            pdf.return_value = __import__('django.http', fromlist=['HttpResponse']).HttpResponse(b'x')
            self.client.get(reverse('payments:quotation_pdf', args=[q.pk]))
        self.assertIn('may change on site', pdf.call_args[0][5])

    def test_no_flag_no_notice(self):
        q = self.submit(estimated_hours='2')
        self.client.force_login(self.customer)
        self.assertNotContains(self.client.get(reverse('payments:quotation_detail', args=[q.pk])), 'Price may change on site')


class ValidityTests(ServiceFlowBase):
    def test_no_validity_by_default(self):
        self.assertIsNone(self.submit().valid_until)

    @override_settings(QUOTATION_VALID_DAYS=14)
    def test_the_setting_gives_the_date(self):
        q = self.submit()
        self.assertEqual(q.valid_until, timezone.localdate() + timedelta(days=14))

    @override_settings(QUOTATION_VALID_DAYS=14)
    def test_the_handyman_can_choose_a_date(self):
        day = timezone.localdate() + timedelta(days=3)
        self.assertEqual(self.submit(valid_until=day).valid_until, day)

    def test_a_past_date_is_refused(self):
        with self.assertRaises(ValidationError):
            self.submit(valid_until=timezone.localdate() - timedelta(days=1))

    def test_the_customer_sees_the_date(self):
        q = self.submit(valid_until=timezone.localdate() + timedelta(days=3))
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('payments:quotation_detail', args=[q.pk])), 'Valid until')


class ExpiryTests(ServiceFlowBase):
    def sent(self, days=2):
        q = self.submit(valid_until=timezone.localdate() + timedelta(days=days))
        return q

    def late(self, q):
        Quotation.objects.filter(pk=q.pk).update(valid_until=timezone.localdate() - timedelta(days=1))
        q.refresh_from_db()
        return q

    def test_the_customer_cannot_answer_after_the_date(self):
        q = self.late(self.sent())
        self.assertTrue(q.is_expired)
        for answer in (q.accept, q.decline):
            with self.assertRaisesMessage(ValidationError, 'was valid until'):
                answer(self.customer)

    def test_the_last_day_still_counts(self):
        q = self.sent(days=0)
        q.accept(self.customer)
        self.assertEqual(q.status, Quotation.ACCEPTED)

    def test_expire_marks_and_tells_everyone(self):
        q = self.late(self.sent())
        done = expire_quotations()
        self.assertEqual([x.pk for x in done], [q.pk])
        q.refresh_from_db()
        self.assertEqual(q.status, Quotation.EXPIRED)
        for who in (self.customer, self.handyman, self.admin):
            self.assertTrue(Notification.objects.filter(recipient=who, title__startswith='Quotation expired').exists(), who)

    def test_it_never_expires_twice(self):
        self.late(self.sent())
        self.assertEqual(len(expire_quotations()), 1)
        self.assertEqual(len(expire_quotations()), 0)
        self.assertEqual(Notification.objects.filter(recipient=self.customer, title__startswith='Quotation expired').count(), 1)

    def test_current_and_answered_quotations_are_left_alone(self):
        q = self.sent(days=5)
        self.assertEqual(expire_quotations(), [])
        q.refresh_from_db()
        self.assertEqual(q.status, Quotation.SENT)
        q.accept(self.customer)
        self.late(q)
        self.assertEqual(expire_quotations(), [])

    def test_the_handyman_can_send_a_new_quotation_after_expiry(self):
        self.late(self.sent())
        expire_quotations()
        again = self.submit()
        self.assertEqual(again.status, Quotation.SENT)

    def test_the_customer_page_says_it_expired_and_has_no_buttons(self):
        q = self.late(self.sent())
        self.client.force_login(self.customer)
        page = self.client.get(reverse('payments:quotation_detail', args=[q.pk]))      # before the daily job ran
        self.assertContains(page, 'This quotation has expired')
        self.assertNotContains(page, 'name="accept"')
        expire_quotations()
        page = self.client.get(reverse('payments:quotation_detail', args=[q.pk]))      # after
        self.assertContains(page, 'This quotation has expired')
        self.assertNotContains(page, 'name="accept"')

    def test_the_command(self):
        self.late(self.sent())
        out = StringIO()
        call_command('expire_quotations', stdout=out)
        self.assertIn('1 quotation(s) expired', out.getvalue())


class DailyTasksTests(ServiceFlowBase):
    def test_runs_every_task(self):
        from payments.management.commands.run_daily_tasks import TASKS
        with patch('payments.management.commands.run_daily_tasks.call_command') as run:
            out = StringIO()
            call_command('run_daily_tasks', stdout=out)
        self.assertEqual([c.args[0] for c in run.call_args_list], TASKS)
        self.assertEqual(TASKS, ['send_overdue_reminders', 'run_subscriptions', 'confirm_completed_jobs',
                                 'expire_quotations', 'archive_tickets'])
        self.assertIn('All daily tasks done', out.getvalue())

    def test_a_failing_task_does_not_stop_the_others(self):
        ran = []

        def fake(name, **kwargs):
            ran.append(name)
            if name == 'run_subscriptions':
                raise RuntimeError('boom')
        with patch('payments.management.commands.run_daily_tasks.call_command', side_effect=fake):
            with self.assertRaisesMessage(CommandError, 'run_subscriptions'):
                call_command('run_daily_tasks', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(len(ran), 5)

    def test_it_runs_for_real_on_an_empty_database(self):
        out = StringIO()
        call_command('run_daily_tasks', stdout=out)
        self.assertIn('All daily tasks done', out.getvalue())
        call_command('run_daily_tasks', stdout=StringIO())              # twice in a day changes nothing


class PagesShowTheNewDetailsTests(ServiceFlowBase):
    def test_handyman_and_admin_pages(self):
        q = self.submit(estimated_hours='3', subject_to_change=True,
                        valid_until=timezone.localdate() + timedelta(days=4))
        self.client.force_login(self.handyman)
        page = self.client.get(reverse('payments:handyman_quotation_detail', args=[q.pk]))
        for text in ('Estimated hours', 'Valid until', 'May change on site'):
            self.assertContains(page, text)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('payments:quotation_detail_admin', args=[q.pk]))
        for text in ('Estimated hours', 'Valid until', 'May change on site'):
            self.assertContains(page, text)
