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

from bookings.models import ServiceRequest, ServiceRequestAssignment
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


# ----------------------------------------------------------------- the review of PR 155
from decimal import Decimal as D                                    # noqa: E402

from dashboard.handyman_work import Purchase                         # noqa: E402
from payments.models import Invoice                                  # noqa: E402
from payments.quotations import approve_held, higher_cost_issue, send_higher_cost, submit_service_quotation  # noqa: E402
from payments.test_higher_material_cost import HigherCostBase, NEW_PRICES  # noqa: E402
from payments.test_payouts import PayoutBase                          # noqa: E402


def make_late(quotation, days=1):
    Quotation.objects.filter(pk=quotation.pk).update(valid_until=timezone.localdate() - timedelta(days=days))
    quotation.refresh_from_db()
    return quotation


class RequoteAfterTheDateTests(ServiceFlowBase):
    def test_an_out_of_date_quotation_does_not_block_a_new_one(self):
        old = make_late(self.submit(valid_until=timezone.localdate() + timedelta(days=1)))
        self.assertEqual(old.status, Quotation.SENT)                         # the daily job has not run
        from .quotations import can_quote
        self.assertEqual(can_quote(self.handyman, self.req), '')
        new = self.submit()
        old.refresh_from_db()
        self.assertEqual((old.status, new.status), (Quotation.EXPIRED, Quotation.SENT))
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title__startswith='Quotation expired').exists())

    def test_a_current_quotation_still_blocks(self):
        self.submit()
        with self.assertRaisesMessage(ValidationError, 'already sent'):
            self.submit()

    def test_the_customer_cannot_answer_the_old_one_meanwhile(self):
        old = make_late(self.submit(valid_until=timezone.localdate() + timedelta(days=1)))
        with self.assertRaisesMessage(ValidationError, 'was valid until'):
            old.accept(self.customer)


class ApproveHeldAfterTheDateTests(ServiceFlowBase):
    @override_settings(QUOTATION_HOLD_AMOUNT='500')
    def test_an_approved_held_quotation_does_not_go_out_already_expired(self):
        held = self.submit(valid_until=timezone.localdate() + timedelta(days=1))
        self.assertEqual(held.status, Quotation.HELD)
        make_late(held)
        sent = approve_held(self.admin, held)
        self.assertEqual(sent.status, Quotation.SENT)
        self.assertFalse(sent.is_expired)
        self.assertIsNone(sent.valid_until)                                 # no setting: an open date, not a past one
        sent.accept(self.customer)                                           # the customer can answer it

    @override_settings(QUOTATION_HOLD_AMOUNT='500', QUOTATION_VALID_DAYS=10)
    def test_with_a_setting_it_gets_a_fresh_period(self):
        held = self.submit(valid_until=timezone.localdate() + timedelta(days=1))
        make_late(held)
        sent = approve_held(self.admin, held)
        self.assertEqual(sent.valid_until, timezone.localdate() + timedelta(days=10))


class OverspendTests(HigherCostBase):
    def test_receipts_over_the_approved_amount_block_a_later_request(self):
        self.upload('1200')                                                  # MUR 900 approved, 1,200 spent
        issue = higher_cost_issue(self.handyman, self.purchase)
        self.assertIn('already spent MUR 1,200.00', issue)
        with self.assertRaises(ValidationError):
            self.send(materials=[{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '1200'}])

    def test_spending_inside_the_approved_amount_is_fine(self):
        self.upload('900')
        self.assertEqual(higher_cost_issue(self.handyman, self.purchase), '')

    def test_a_rejected_receipt_does_not_count(self):
        receipt = self.upload('1200')
        receipt.reject(self.admin, 'Wrong shop')
        self.assertEqual(higher_cost_issue(self.handyman, self.purchase), '')


class ClosedRequestTests(HigherCostBase):
    def test_no_extra_cost_on_a_completed_or_cancelled_request(self):
        for status in ('completed', 'cancelled'):
            self.req.status = status
            self.req.save()
            self.assertIn('closed', higher_cost_issue(self.handyman, self.purchase), status)
            with self.assertRaises(ValidationError):
                self.send()
        self.assertFalse(Invoice.objects.filter(invoice_type=Invoice.ADDITIONAL).exists())


class JobPageWhileWaitingTests(HigherCostBase):
    def card(self):
        self.purchase.refresh_from_db()
        return Purchase(self.purchase)

    def test_after_a_receipt_with_no_extra_cost_it_says_bought(self):
        self.upload('300')
        card = self.card()
        self.assertEqual((card.label, card.wait_reason), ('Bought: receipts sent to the admin', ''))

    def test_while_the_extra_cost_is_unanswered_it_says_do_not_buy(self):
        self.upload('300')
        self.send()
        card = self.card()
        self.assertEqual(card.label, 'Higher cost: do not buy more yet')
        self.assertIn('not answered the higher material cost', card.wait_reason)

    def test_while_the_extra_invoice_is_unpaid_it_says_wait_for_payment(self):
        from .quotations import answer_higher_cost
        self.upload('300')
        answer_higher_cost(self.customer, self.send(), 'accept')
        card = self.card()
        self.assertEqual(card.label, 'Higher cost: do not buy more yet')
        self.assertIn('not paid the invoice for the extra materials', card.wait_reason)
        for invoice in Invoice.objects.filter(invoice_type=Invoice.ADDITIONAL):
            self.pay(invoice)
        card = self.card()
        self.assertEqual(card.wait_reason, '')

    def test_the_materials_card_shows_the_reason(self):
        from django.template.loader import render_to_string
        self.upload('300')
        self.send()
        class Stub:                                    # the page only needs the cards and a few labels from the work
            key, provider, provider_label, materials_hint = 'x', 'handyman', 'You buy the materials', ''
            quotes_materials, materials_step, job = True, 4, None
            purchases = [self.card()]
        html = render_to_string('dashboard/_handyman_materials.html', {'w': Stub(), 'back': '/'})
        self.assertIn('Buy nothing more until they do', html)


class ReviseDateTests(ServiceFlowBase):
    def revise_page(self, q):
        q.status = Quotation.REVISION_REQUESTED
        q.save()
        self.client.force_login(self.handyman)
        return self.client.get(reverse('payments:handyman_quotation_revise', args=[q.pk]))

    def test_a_date_the_handyman_chose_is_kept_while_it_is_still_ahead(self):
        day = timezone.localdate() + timedelta(days=6)
        page = self.revise_page(self.submit(valid_until=day))
        self.assertContains(page, f'value="{day.isoformat()}"')

    def test_a_past_date_is_left_empty_so_the_form_can_be_sent(self):
        q = make_late(self.submit(valid_until=timezone.localdate() + timedelta(days=1)))
        page = self.revise_page(q)
        self.assertNotContains(page, f'value="{q.valid_until.isoformat()}"')
        q.refresh_from_db()
        q.status = Quotation.REVISION_REQUESTED
        q.save()
        response = self.client.post(reverse('payments:handyman_quotation_revise', args=[q.pk]), {
            'service': self.any_service(), 'work_to_do': 'Replace the leaking kitchen tap and washer',
            'parts_or_areas': 'Kitchen sink', 'labour_amount': '1000', 'estimated_hours': '2', 'valid_until': '',
            'note': ''})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Quotation.objects.filter(revision_number=2).exists())

    @override_settings(QUOTATION_VALID_DAYS=7)
    def test_a_date_that_came_from_the_setting_is_left_empty(self):
        q = self.submit()
        self.assertIsNotNone(q.valid_until)
        page = self.revise_page(q)
        self.assertNotContains(page, f'value="{q.valid_until.isoformat()}"')

    @override_settings(QUOTATION_VALID_DAYS=7)
    def test_the_new_version_gets_a_full_period(self):
        q = self.submit()
        q.status = Quotation.REVISION_REQUESTED
        q.save()
        new = revise_service_quotation(self.handyman, q, work_to_do='Replace the leaking kitchen tap and washer',
                                       parts_or_areas='Kitchen sink', labour_amount='1000', estimated_hours='2')
        self.assertEqual(new.valid_until, timezone.localdate() + timedelta(days=7))


class AdminAndSettingsTests(ServiceFlowBase):
    def test_the_admin_request_page_says_expired(self):
        from bookings.views import _quotation_step
        q = make_late(self.submit(valid_until=timezone.localdate() + timedelta(days=1)))
        self.assertEqual(_quotation_step(self.req)[3], 'Quote expired')      # before the daily job
        from .expiry import expire_quotations
        expire_quotations()
        text, _, _, stage = _quotation_step(self.req)
        self.assertEqual(stage, 'Quote expired')
        self.assertNotIn('Waiting for their answer', text)

    def test_the_hourly_rate_range_comes_from_the_settings_page(self):
        from site_settings.models import SiteSettings
        SiteSettings.objects.create(min_hourly_rate=D('200'), max_hourly_rate=D('900'))
        slow = self.submit(estimated_hours='10')
        self.assertEqual(slow.status, Quotation.HELD)
        self.assertIn('below the usual MUR 200.00', slow.hold_reasons)

    def test_the_settings_page_saves_the_rates_and_checks_them(self):
        from site_settings.forms import SiteSettingsForm
        good = SiteSettingsForm({'min_hourly_rate': '200', 'max_hourly_rate': '900', 'processing_fee_percent': '15'})
        self.assertTrue(good.is_valid(), good.errors)
        backwards = SiteSettingsForm({'min_hourly_rate': '900', 'max_hourly_rate': '200'})
        self.assertFalse(backwards.is_valid())
        self.assertIn('max_hourly_rate', backwards.errors)
        self.assertFalse(SiteSettingsForm({'min_hourly_rate': '0'}).is_valid())

    def test_the_settings_page_has_the_fields(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse('site_settings:settings'))
        self.assertContains(page, 'id_min_hourly_rate')
        self.assertContains(page, 'id_max_hourly_rate')

    def test_the_new_settings_exist_in_the_config(self):
        from django.conf import settings
        for name in ('QUOTATION_VALID_DAYS', 'QUOTATION_REQUIRE_HOURS', 'QUOTATION_MIN_HOURLY_RATE',
                     'QUOTATION_MAX_HOURLY_RATE'):
            self.assertTrue(hasattr(settings, name), name)


class WordingTests(HigherCostBase):
    def test_the_expiry_notice_does_not_send_the_customer_to_a_dead_end(self):
        from .expiry import expire_quotations
        # a fresh request so the first quotation of this one stays untouched
        other = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(service_request=other, handyman=self.handyman, status='accepted')
        q = submit_service_quotation(self.handyman, other, work_to_do='Replace the leaking kitchen tap and washer',
                                     parts_or_areas='Kitchen sink', labour_amount='1000', estimated_hours='2',
                                     valid_until=timezone.localdate() + timedelta(days=1))
        make_late(q)
        expire_quotations()
        note = Notification.objects.get(recipient=self.customer, title__startswith='Quotation expired')
        self.assertNotIn('another handyman', note.message)
        self.client.force_login(self.customer)
        self.assertNotContains(self.client.get(reverse('payments:quotation_detail', args=[q.pk])), 'another handyman')

    def test_the_higher_cost_notice_is_right_for_a_paid_job_and_an_unpaid_one(self):
        note = Notification.objects.filter(recipient=self.customer, title__startswith='Higher material cost')
        self.send()
        text = note.get().message
        self.assertNotIn('before buying:', text)
        self.assertIn('Declining cancels your request', text)                # nothing paid yet
        # a paid job stays open
        self.pay(Invoice.issue_job_if_ready(self.req))
        extra = Quotation.objects.get(quotation_type=Quotation.EXTRA)
        extra.status = Quotation.CANCELLED
        extra.save()
        self.send()
        newest = note.order_by('-pk').first().message
        self.assertIn('keeps your job as quoted', newest)
        self.assertNotIn('Declining cancels your request', newest)



class SubjectNoticeTests(ServiceFlowBase):
    def test_the_price_may_change_notice_does_not_promise_a_revision(self):
        q = self.submit(subject_to_change=True, estimated_hours='2')
        self.client.force_login(self.customer)
        page = self.client.get(reverse('payments:quotation_detail', args=[q.pk]))
        self.assertContains(page, 'labour price is fixed')
        self.assertNotContains(page, 'revised quotation')


class DailyRunnerConfirmsJobsTests(PayoutBase):
    def test_a_completed_job_past_its_deadline_is_confirmed_by_run_daily_tasks(self):
        from datetime import timedelta as td
        from .completion import JobCompletion
        job = self.make_job(reviewed=False)
        JobCompletion.objects.create(job=job, deadline=timezone.now() + td(days=3))
        call_command('run_daily_tasks', stdout=StringIO())
        self.assertEqual(JobCompletion.objects.get(job=job).status, JobCompletion.WAITING)     # not due yet
        JobCompletion.objects.filter(job=job).update(deadline=timezone.now() - td(minutes=1))
        call_command('run_daily_tasks', stdout=StringIO())
        completion = JobCompletion.objects.get(job=job)
        self.assertEqual((completion.status, completion.auto_confirmed), (JobCompletion.CONFIRMED, True))
        call_command('run_daily_tasks', stdout=StringIO())                                       # again: no change
        self.assertEqual(JobCompletion.objects.filter(status=JobCompletion.CONFIRMED).count(), 1)
