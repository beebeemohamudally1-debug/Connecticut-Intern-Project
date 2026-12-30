"""Cancelling a request, a handyman leaving a job, and giving the job to another handyman (bookings/cancellation.py)."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile, User
from jobs.models import Job, TimeLog
from notifications.models import Notification
from payments import auto_invoice, new_price
from payments.completion import JobCompletion
from payments.models import Invoice, InvoicePayment, MaterialPurchaseRequest, MaterialReceipt, Quotation, Refund
from payments.payouts import HandymanPayout, suggested_amounts
from payments.quotations import can_quote, submit_service_quotation
from payments.subscriptions import HandymanSubscription
from services.models import ServiceArea, ServiceCategory

from . import cancellation, services
from .cancellation import PlanChanged, already_paid, cancel_plan, earlier_price
from .models import Appointment, ServiceRequest, ServiceRequestAssignment as Offer
from .stages import stage_of

NOTE = 'My van broke down this week.'


class Base(TestCase):
    """anna accepted the request; bruno and chloe could take it."""

    def setUp(self):
        self.plumbing = ServiceCategory.objects.get_or_create(name='Plumbing')[0]
        self.moka = ServiceArea.objects.get_or_create(name='Moka')[0]
        self.admin = self.user('boss', 'admin', is_staff=True)
        self.customer, self.stranger = self.user('cust', 'customer'), self.user('other', 'customer')
        self.anna, self.bruno, self.chloe = (self.handyman(n) for n in ('anna', 'bruno', 'chloe'))
        self.sr = ServiceRequest.objects.create(
            customer=self.customer, chosen_handyman=self.anna, service_category='Plumbing', materials_provider='handyman',
            problem_description='Leaking tap', service_address='1 Rue Royale, Moka', status='submitted')
        self.offer = services.send_request(self.sr)
        services.respond_to_assignment(self.offer, self.anna, True)
        self.refresh()

    def user(self, name, role, **kw):
        return User.objects.create(username=name, first_name=name.title(), email=f'{name}@test.mu', role=role, **kw)

    def handyman(self, name):
        user = self.user(name, 'handyman')
        profile = HandymanProfile.objects.create(user=user, status=HandymanProfile.STATUS_ACTIVE)
        profile.categories.add(self.plumbing)
        profile.service_areas.add(self.moka)
        HandymanSubscription.objects.create(handyman=user, expires_on=timezone.localdate() + timedelta(days=30))
        return user

    def refresh(self):
        self.sr.refresh_from_db()
        self.offer.refresh_from_db()

    # ---- the steps of a job
    def quote(self, handyman=None, labour='1000', price='500'):
        return submit_service_quotation(
            handyman or self.anna, self.sr, work_to_do='Replace the leaking kitchen tap and test it', parts_or_areas='Kitchen sink',
            labour_amount=labour, materials=[{'description': 'Mixer tap', 'quantity': 1, 'unit_price': price}] if price else [])

    def accept_quote(self, **kw):
        quote = self.quote(**kw)
        Quotation.objects.filter(pk=quote.pk).update(status=Quotation.SENT)          # whatever the checks said
        quote.refresh_from_db()
        quote.accept(self.customer)
        return quote, auto_invoice.issue_if_ready(self.sr)

    def pay(self, invoice, amount=None, reference='TRF-1'):
        invoice.confirm_payment(self.admin, amount=amount or invoice.total_amount, date_received=timezone.localdate(),
                                reference=reference)
        invoice.refresh_from_db()

    def paid(self, **kw):
        quote, invoice = self.accept_quote(**kw)
        self.pay(invoice)
        return quote, invoice

    def report(self, invoice, amount='100'):
        return InvoicePayment.objects.create(invoice=invoice, amount=Decimal(amount), date_received=timezone.localdate(),
                                             reference='REP', status=InvoicePayment.PENDING, submitted_by=self.customer)

    def book(self, handyman=None, days=3):
        visit = services.create_appointment_proposal(
            service_request=self.sr, handyman=handyman or self.anna, appointment_type='service',
            day=timezone.localdate() + timedelta(days=days), slot='morning', notes='', actor=self.admin)
        services.respond_to_appointment(visit, self.customer, True)
        visit.refresh_from_db()
        if visit.status == 'pending':
            services.confirm_appointment(visit, self.admin)
        self.refresh()
        return Job.objects.get(service_request=self.sr, status=Job.ASSIGNED)

    def inspection(self, days, status='confirmed'):
        return Appointment.objects.create(
            service_request=self.sr, handyman=self.anna, appointment_type='inspection', time_slot='morning',
            appointment_date=timezone.localdate() + timedelta(days=days), status=status, customer_response='accepted')

    def buy(self, quote, amount='480'):
        purchase = MaterialPurchaseRequest.objects.get(request=self.sr)
        return MaterialReceipt.objects.create(purchase_request=purchase, uploaded_by=self.anna, image='x.png',
                                              amount_spent=Decimal(amount), status='approved')

    # ---- actions
    def cancel(self, **kw):
        plan = cancellation.cancel_request(self.sr, self.customer, 'I do not need this job any more', role='customer', **kw)
        self.refresh()
        return plan

    def withdraw(self):
        fixed = cancellation.withdraw(self.offer, self.anna, NOTE)
        self.refresh()
        return fixed

    def reassign(self, to=None, **kw):
        offer = cancellation.reassign(self.sr, self.admin, to or self.bruno, **kw)
        self.refresh()
        return offer

    def told(self, user, text):
        found = Notification.objects.filter(recipient=user, title__contains=text) | Notification.objects.filter(
            recipient=user, message__contains=text)
        self.assertTrue(found.exists(), f'{user} was not told "{text}": '
                        f'{list(Notification.objects.filter(recipient=user).values_list("title", "message"))}')

    def page(self, user, name, *args, post=None, follow=False):
        self.client.force_login(user)
        url = reverse(name, args=args)
        return self.client.get(url, follow=follow) if post is None else self.client.post(url, post, follow=follow)


# ============================================================ what the customer gets back
class RefundRulesTests(Base):
    def test_nothing_paid(self):
        _, invoice = self.accept_quote()
        plan = cancel_plan(self.sr)
        self.assertTrue(plan.allowed and plan.nothing_paid)
        self.assertEqual(plan.cancelled, [invoice])
        self.cancel()
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.CANCELLED)
        self.assertFalse(Refund.objects.exists())

    def test_reported_transfer_is_checked_first(self):
        _, invoice = self.accept_quote()
        self.report(invoice)
        plan = self.cancel()
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, len(plan.to_check), plan.refunds), (Invoice.ISSUED, 1, []))
        self.assertFalse(Refund.objects.exists())
        self.told(self.admin, 'Check the bank')
        self.told(self.customer, 'We check the payment')

    def test_paid_in_full(self):
        quote, invoice = self.paid()
        self.cancel()
        refund = Refund.objects.get()
        self.assertEqual((refund.invoice, refund.amount, refund.reason, refund.status, refund.created_by),
                         (invoice, invoice.total_amount, Refund.CANCELLED_JOB, Refund.PENDING, None))
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).refundable, 0)
        quote.refresh_from_db()
        self.assertEqual(quote.status, Quotation.ACCEPTED)          # the paid invoice still belongs to it
        self.told(self.admin, 'Refund to send')
        self.told(self.admin, 'Ask the handyman first if he already bought materials')

    def test_partly_paid(self):
        _, invoice = self.accept_quote()
        self.pay(invoice, Decimal('400'))
        self.cancel()
        self.assertEqual(Refund.objects.get().amount, Decimal('400'))
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.status_label, invoice.is_overdue), (Invoice.ISSUED, 'Job cancelled', False))

    def test_partly_paid_and_another_transfer_reported(self):
        _, invoice = self.accept_quote()
        self.pay(invoice, Decimal('400'))
        self.report(invoice, '200')
        plan = self.cancel()
        self.assertEqual((Refund.objects.get().amount, len(plan.to_check)), (Decimal('400'), 1))

    def test_earlier_refund_is_not_paid_twice(self):
        _, invoice = self.paid()
        invoice.record_refund(self.admin, amount=Decimal('300'), kind='refund', reason='other')
        self.cancel()
        self.assertEqual(Refund.objects.get(reason='cancelled_job').amount, invoice.total_amount - 300)

    def test_materials_already_bought(self):
        # Team decision of 28 Dec: the approved receipts are deducted, the rest goes back (test_cancel_money.py)
        quote, invoice = self.paid()
        self.buy(quote)
        plan = self.cancel()
        self.assertEqual(Refund.objects.get().amount, invoice.total_amount - 480)
        self.assertIn('Materials worth MUR 480.00 were already bought', plan.kept[0])
        self.told(self.admin, 'repay him separately')

    def test_rejected_receipt_is_not_a_purchase(self):
        quote, invoice = self.paid()
        receipt = self.buy(quote)
        MaterialReceipt.objects.filter(pk=receipt.pk).update(status='rejected')
        self.assertEqual(cancel_plan(self.sr).refund_total, invoice.total_amount)

    def test_inspection_fee_refunded_when_the_visit_did_not_happen(self):
        fee = Invoice.issue_inspection(self.admin, self.sr, timezone.localdate(), 'Look first')
        self.pay(fee)
        visit = self.inspection(days=2)
        self.cancel()
        visit.refresh_from_db()
        self.assertEqual((Refund.objects.get().invoice, visit.status), (fee, 'cancelled'))

    def test_inspection_fee_kept_when_the_visit_took_place(self):
        fee = Invoice.issue_inspection(self.admin, self.sr, timezone.localdate(), 'Look first')
        self.pay(fee)
        visit = self.inspection(days=-1, status='completed')              # marked with Visit Done (#159)
        plan = self.cancel()
        visit.refresh_from_db()
        self.assertFalse(Refund.objects.exists())
        self.assertIn('visit took place', plan.kept[0])
        self.assertEqual(visit.status, 'completed')

    def test_extra_materials_invoice_is_refunded_too(self):
        quote, invoice = self.paid()
        extra = Quotation.objects.create(request=self.sr, quotation_type='extra', extra_for=quote, work_description='x',
                                         labour_estimate=quote.labour_estimate, total_amount=Decimal("50"), materials_amount=Decimal("550"),
                                         status='accepted', created_by=self.anna)
        added = auto_invoice.issue_additional_if_ready(extra)
        self.pay(added)
        self.assertEqual(self.cancel().refund_total, invoice.total_amount + 50)
        self.assertEqual(Refund.objects.count(), 2)

    def test_work_started_or_finished(self):
        self.paid()
        job = self.book()
        self.assertTrue(cancel_plan(self.sr).allowed)
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        plan = cancel_plan(self.sr)
        self.assertEqual((plan.allowed, plan.job), (False, job))
        with self.assertRaises(ValidationError):
            self.cancel()
        Job.objects.update(status=Job.COMPLETED)
        ServiceRequest.objects.update(status='completed')
        self.refresh()
        self.assertIn('finished', cancel_plan(self.sr).blocked)

    def test_old_payment_without_an_invoice_goes_to_the_admin(self):
        from payments.models import Payment
        quote = self.quote()
        Quotation.objects.filter(pk=quote.pk).update(status='accepted')
        quote.refresh_from_db()
        Payment.objects.create(quotation=quote, amount=quote.total_amount, date_received=timezone.localdate(),
                               method='bank_transfer', recorded_by=self.admin)
        self.assertTrue(already_paid(self.sr))
        self.assertEqual(len(self.cancel().to_check), 1)


# ============================================================ the customer cancels
class CustomerCancelTests(Base):
    def test_everything_stops(self):
        self.paid()
        job = self.book()
        visit = self.sr.appointments.get()
        self.cancel()
        job.refresh_from_db()
        visit.refresh_from_db()
        self.assertEqual((self.sr.status, self.sr.cancelled_by, self.sr.cancel_reason),
                         ('cancelled', self.customer, 'I do not need this job any more'))
        self.assertIsNotNone(self.sr.cancelled_at)
        self.assertEqual((self.offer.status, self.offer.ended_by_role, self.offer.end_reason), ('ended', 'customer', 'customer_cancelled'))
        self.assertEqual((job.status, visit.status), ('cancelled', 'cancelled'))
        self.told(self.anna, 'Do not travel')
        self.told(self.admin, 'cancelled by the customer')

    def test_before_the_handyman_answers(self):
        sr = ServiceRequest.objects.create(customer=self.customer, chosen_handyman=self.bruno, service_category='Plumbing')
        offer = services.send_request(sr)
        cancellation.cancel_request(sr, self.customer, 'Not needed', role='customer')
        offer.refresh_from_db()
        self.assertEqual(offer.status, 'withdrawn')
        with self.assertRaises(ValidationError):                      # he presses Accept on an old page
            services.respond_to_assignment(offer, self.bruno, True)

    def test_twice_is_once(self):
        self.paid()
        self.cancel()
        with self.assertRaises(ValidationError):
            self.cancel()
        self.assertEqual(Refund.objects.count(), 1)

    def test_somebody_else(self):
        with self.assertRaises(ValidationError):
            cancellation.cancel_request(self.sr, self.stranger, 'x', role='customer')
        self.assertEqual(self.page(self.stranger, 'bookings:cancel_request', self.sr.pk).status_code, 404)
        self.assertEqual(self.page(self.anna, 'bookings:cancel_request', self.sr.pk).status_code, 403)
        self.assertEqual(self.page(self.admin, 'bookings:cancel_request', self.sr.pk).status_code, 403)

    def test_money_changed_while_the_page_was_open(self):
        _, invoice = self.accept_quote()
        key = cancel_plan(self.sr).key
        self.pay(invoice)
        with self.assertRaises(PlanChanged):
            self.cancel(seen=key)
        self.refresh()
        self.assertEqual(self.sr.status, 'assigned')

    def test_all_or_nothing(self):
        self.paid()
        with patch('bookings.cancellation.Refund.objects.create', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.cancel()
        self.refresh()
        self.assertEqual((self.sr.status, self.offer.status), ('assigned', 'accepted'))

    def test_the_page(self):
        _, invoice = self.paid()
        name = 'bookings:cancel_request'
        self.assertContains(self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk), 'Cancel this request')
        page = self.page(self.customer, name, self.sr.pk)
        self.assertContains(page, f'MUR {invoice.total_amount:,.2f}')
        self.assertContains(page, 'Keep my request')
        key = page.context['plan'].key
        self.assertContains(self.page(self.customer, name, self.sr.pk, post={'seen': key}), 'Choose a reason.')
        self.assertContains(self.page(self.customer, name, self.sr.pk, post={'seen': key, 'reason': 'other'}), 'Tell us the reason')
        self.assertContains(self.page(self.customer, name, self.sr.pk, post={'seen': 'old', 'reason': 'other', 'details': 'Moving'}),
                            'Something changed')
        done = self.page(self.customer, name, self.sr.pk, post={'seen': key, 'reason': 'other', 'details': 'Moving house'}, follow=True)
        self.assertContains(done, 'This request was cancelled')
        self.assertContains(done, 'is being processed')
        self.refresh()
        self.assertEqual(self.sr.cancel_reason, 'Moving house')
        again = self.page(self.customer, name, self.sr.pk, post={'seen': key, 'reason': 'other', 'details': 'x'}, follow=True)
        self.assertContains(again, 'already cancelled')
        self.assertEqual(Refund.objects.count(), 1)

    def test_after_work_started_the_page_leads_to_the_help_centre(self):
        self.paid()
        job = self.book()
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        page = self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk)
        link = f"{reverse('helpdesk:new')}?category=cancellation&amp;job={job.pk}"
        self.assertContains(page, link)
        self.assertNotContains(page, reverse('bookings:cancel_request', args=[self.sr.pk]))
        ticket = self.page(self.customer, 'bookings:cancel_request', self.sr.pk, follow=True)
        self.assertEqual(ticket.context['form'].initial, {'category': 'cancellation', 'job': job.pk})

    def test_invoice_of_a_cancelled_request_cannot_be_paid(self):
        _, invoice = self.accept_quote()
        self.pay(invoice, Decimal('400'))
        self.cancel()
        page = self.page(self.customer, 'payments:invoice_detail', invoice.pk)
        self.assertContains(page, 'Nothing to pay')
        self.assertNotContains(page, 'Send transfer details')
        self.page(self.customer, 'payments:invoice_detail', invoice.pk, post={
            'amount': '50', 'date_sent': timezone.localdate(), 'reference': 'X'})
        self.assertFalse(invoice.pending_payments.exists())
        self.assertContains(self.page(self.customer, 'payments:my_invoices'), 'Job cancelled')

    def test_reported_transfer_confirmed_later_leads_to_the_refund(self):
        _, invoice = self.accept_quote()
        report = self.report(invoice, str(invoice.total_amount))
        self.cancel()
        response = self.page(self.admin, 'payments:invoice_record_payment', invoice.pk, post={
            'amount': invoice.total_amount, 'date_received': timezone.localdate(), 'reference': 'REP',
            'token': '11111111-1111-4111-8111-111111111111', 'submission': report.pk})
        self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
        self.assertRedirects(response, reverse('payments:refund_create', args=[invoice.pk]))
        self.assertFalse(Notification.objects.filter(recipient=self.anna, title__contains='buy the materials').exists())
        self.told(self.customer, 'We contact you about the refund')

    def test_reported_transfer_on_a_partly_paid_job_is_still_checked_after_the_refund(self):
        """Cancelling records a refund of the part already paid. The transfer reported before that must still be
        confirmed, so that it can be refunded too; after that the invoice takes no more payments."""
        _, invoice = self.accept_quote()
        self.pay(invoice, Decimal('400'))
        rest = invoice.total_amount - Decimal('400')
        report = self.report(invoice, str(rest - 50))
        self.cancel()
        invoice.refresh_from_db()
        self.assertTrue(invoice.closed_by_refund)
        url = reverse('payments:invoice_record_payment', args=[invoice.pk])
        self.assertContains(self.page(self.admin, 'payments:invoice_list'), f'href="{url}"')
        response = self.page(self.admin, 'payments:invoice_record_payment', invoice.pk, post={
            'amount': rest - 50, 'date_received': timezone.localdate(), 'reference': 'REP',
            'token': '22222222-2222-4222-8222-222222222222', 'submission': report.pk})
        self.assertRedirects(response, reverse('payments:refund_create', args=[invoice.pk]))
        invoice.refresh_from_db()
        self.assertEqual(invoice.refundable, rest - 50)
        self.assertTrue(invoice.refuses_payments)
        self.assertNotContains(self.page(self.admin, 'payments:invoice_list'), f'href="{url}"')

    def test_declined_by_the_admin_is_recorded_too(self):
        sr = ServiceRequest.objects.create(customer=self.customer, chosen_handyman=self.bruno, service_category='Plumbing')
        services.send_request(sr)
        services.decline_request(sr, self.admin, 'Not offered here')
        sr.refresh_from_db()
        self.assertEqual((sr.cancelled_by, sr.cancel_reason), (self.admin, 'Not offered here'))
        self.assertIsNotNone(sr.cancelled_at)


# ============================================================ the handyman leaves
class WithdrawTests(Base):
    def test_unpaid_starts_again_with_another_handyman(self):
        quote, invoice = self.accept_quote()
        self.assertFalse(self.withdraw())
        quote.refresh_from_db()
        invoice.refresh_from_db()
        self.assertEqual((self.sr.status, self.offer.status, self.offer.ended_by_role, self.offer.end_note),
                         ('reviewing', 'ended', 'handyman', NOTE))
        self.assertEqual((quote.status, invoice.status), ('cancelled', 'cancelled'))
        self.assertTrue(services.can_choose_another(self.sr))
        self.told(self.customer, 'Choose another handyman')
        services.change_handyman(self.sr, self.bruno)
        services.respond_to_assignment(Offer.objects.get(handyman=self.bruno), self.bruno, True)
        self.refresh()
        self.assertEqual(can_quote(self.bruno, self.sr), '')
        new_quote, new_invoice = self.accept_quote(handyman=self.bruno, labour='1500')
        self.assertEqual((new_invoice.status, new_invoice.handyman, new_quote.handyman), ('issued', self.bruno, self.bruno))

    def test_paid_waits_for_the_admin(self):
        quote, invoice = self.paid()
        job = self.book()
        self.assertTrue(self.withdraw())
        for thing in (quote, invoice, job):
            thing.refresh_from_db()
        self.assertEqual((quote.status, invoice.status, job.status, self.sr.status), ('accepted', 'paid', 'cancelled', 'reviewing'))
        self.assertFalse(services.can_choose_another(self.sr))
        self.told(self.admin, 'needs a new handyman')
        self.told(self.customer, 'Your payment is safe')
        page = self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk)
        self.assertContains(page, 'We are finding you another handyman')
        self.assertContains(page, 'Cancel this request')
        self.assertNotContains(page, 'id="choose"')
        self.assertContains(self.page(self.customer, 'customer_portal:requests'), 'Finding a new handyman')
        self.assertEqual(self.cancel().refund_total, invoice.total_amount)         # or he asks for the money

    def test_reported_transfer_counts_as_money(self):
        _, invoice = self.accept_quote()
        self.report(invoice)
        self.assertTrue(self.withdraw())
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, 'issued')

    def test_not_after_clocking_in(self):
        self.paid()
        job = self.book()
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        with self.assertRaises(ValidationError):
            self.withdraw()

    def test_reason_is_needed(self):
        for note in ('', '   short    ', 'x' * 501):
            with self.assertRaises(ValidationError):
                cancellation.withdraw(self.offer, self.anna, note.strip())
        with self.assertRaises(ValidationError):
            cancellation.withdraw(self.offer, self.bruno, NOTE)
        with self.assertRaises(ValidationError):
            cancellation.withdraw(self.offer, self.anna, NOTE, reason='no_show')

    def test_twice(self):
        self.withdraw()
        with self.assertRaises(ValidationError):
            self.withdraw()

    def test_unanswered_higher_cost_goes_away(self):
        quote, _ = self.paid()
        extra = Quotation.objects.create(request=self.sr, quotation_type='extra', extra_for=quote, work_description='x',
                                         total_amount=50, materials_amount=550, status='sent', created_by=self.anna)
        self.withdraw()
        extra.refresh_from_db()
        self.assertEqual(extra.status, 'cancelled')

    def test_the_pages(self):
        self.paid()
        job = self.book()
        link = reverse('bookings:withdraw', args=[self.offer.pk])
        self.assertContains(self.page(self.anna, 'dashboard:assigned_jobs'), link)
        self.assertContains(self.page(self.anna, 'jobs:detail', job.pk), link)
        self.assertNotContains(self.page(self.customer, 'jobs:detail', job.pk), link)
        self.assertContains(self.page(self.anna, 'bookings:withdraw', self.offer.pk), 'It counts in your performance')
        self.assertEqual(self.page(self.bruno, 'bookings:withdraw', self.offer.pk).status_code, 404)
        self.assertEqual(self.page(self.customer, 'bookings:withdraw', self.offer.pk).status_code, 403)
        wrong = self.page(self.anna, 'bookings:withdraw', self.offer.pk, post={'reason': 'unavailable', 'note': 'ill'})
        self.assertContains(wrong, 'at least 10 characters')
        done = self.page(self.anna, 'bookings:withdraw', self.offer.pk, post={'reason': 'unavailable', 'note': NOTE}, follow=True)
        self.assertContains(done, 'You are no longer on')
        self.assertEqual(done.context['works'], [])                   # gone from Assigned Jobs
        self.assertContains(self.page(self.anna, 'dashboard:job_requests'), 'You withdrew')
        again = self.page(self.anna, 'bookings:withdraw', self.offer.pk, follow=True)
        self.assertContains(again, 'not working on this request any more')

    def test_choose_another_on_the_customer_page(self):
        self.withdraw()
        page = self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk)
        self.assertContains(page, 'can no longer do this job')
        self.assertEqual({h['id'] for h in page.context['handymen']}, {str(self.bruno.pk), str(self.chloe.pk)})
        self.page(self.customer, 'bookings:choose_handyman', self.sr.pk, post={'handyman': self.bruno.pk, 'region': 'Moka'})
        self.assertTrue(Offer.objects.filter(handyman=self.bruno, status='sent').exists())

    def test_request_started_the_earlier_way(self):
        """Old labour estimate and quotation of the handyman who left do not block the next one."""
        from payments.models import LabourEstimate
        estimate = LabourEstimate.objects.create(request=self.sr, handyman=self.anna, amount=900, status='approved')
        Quotation.objects.create(request=self.sr, quotation_type='labour', labour_estimate=estimate, work_description='x',
                                 total_amount=900, status='sent', created_by=self.admin)
        self.assertIn('earlier estimate process', can_quote(self.anna, self.sr))
        self.withdraw()
        services.change_handyman(self.sr, self.bruno)
        services.respond_to_assignment(Offer.objects.get(handyman=self.bruno), self.bruno, True)
        self.refresh()
        self.assertEqual(can_quote(self.bruno, self.sr), '')
        self.assertEqual(stage_of(self.sr).note, "Waiting for the handyman's quotation.")

    def test_the_price_of_the_first_handyman_says_nothing_about_the_next(self):
        """Specification v6, 11.3 item 7: it said "The labour estimate is approved" (V13)."""
        for paid in (False, True):
            with self.subTest(paid=paid), transaction.atomic():
                self.paid() if paid else self.quote()
                self.reassign(reason='no_show')
                services.respond_to_assignment(Offer.objects.get(handyman=self.bruno), self.bruno, True)
                self.refresh()
                stage = stage_of(self.sr)
                self.assertEqual((stage.key, stage.note), ('assigned', "Waiting for the handyman's quotation."))
                page = self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk)
                self.assertNotContains(page, 'The labour estimate is approved')
                self.assertNotContains(page, 'Prepare Quotation')
                self.assertContains(page, 'Waiting for the handyman&#x27;s quotation.')
                transaction.set_rollback(True)


# ============================================================ the administrator reassigns
class ReassignTests(Base):
    def test_paid_job_from_start_to_payout(self):
        """Team decision of 28 Dec: the new handyman sets his own price (test_new_price.py has the money)."""
        quote, invoice = self.paid()
        self.book()
        offer = self.reassign(reason='no_show')
        self.assertEqual((self.offer.status, self.offer.ended_by_role, self.offer.end_reason), ('ended', 'admin', 'no_show'))
        self.assertEqual((offer.status, offer.sent_by, self.sr.chosen_handyman), ('sent', self.admin, self.bruno))
        self.told(self.anna, 'no longer on')
        page = self.page(self.bruno, 'dashboard:job_requests')
        self.assertContains(page, 'You set your own price')
        self.assertContains(page, 'MUR 1,000.00')                     # the first labour price, without the fee
        self.assertContains(page, 'MUR 500.00')
        services.respond_to_assignment(offer, self.bruno, True)
        self.refresh()
        quote.refresh_from_db()
        self.assertEqual((self.sr.status, quote.handyman, quote.status), ('assigned', self.anna, 'cancelled'))
        self.assertEqual(MaterialPurchaseRequest.objects.get().handyman, self.anna)      # her receipts stay hers
        self.assertEqual(can_quote(self.bruno, self.sr), '')
        self.told(self.customer, 'What you paid counts towards it')
        works = self.page(self.bruno, 'dashboard:assigned_jobs').context['works']
        self.assertIsNone(works[0].service_quotation)
        self.assertEqual(self.page(self.anna, 'dashboard:assigned_jobs').context['works'], [])
        with self.assertRaises(ValidationError):
            self.book(handyman=self.bruno, days=4)                    # not before his price is approved
        new_quote = self.quote(handyman=self.bruno, labour='1000', price='500')
        new_invoice, _ = new_price.approve(new_quote, self.customer)
        job = self.book(handyman=self.bruno, days=4)
        self.assertEqual(job.handyman, self.bruno)
        Job.objects.filter(pk=job.pk).update(status='completed', completed_at=timezone.now())
        ServiceRequest.objects.update(status='completed')
        job.refresh_from_db()
        self.assertEqual(suggested_amounts(job)[0], Decimal('1000.00'))
        # The new handyman says he bought no materials (main: receipts must be finished before the review)
        MaterialPurchaseRequest.objects.update(receipts_done_at=timezone.now(), no_materials_purchased=True)
        JobCompletion.review_job(self.admin, job)
        payout = HandymanPayout.record(self.admin, job, labour_amount='1000', materials_amount='0',
                                       date_paid=timezone.localdate(), method='bank_transfer')
        self.assertEqual((payout.handyman, payout.invoice), (self.bruno, new_invoice))

    def test_paid_offer_declined(self):
        self.paid()
        self.withdraw()
        offer = self.reassign()
        services.respond_to_assignment(offer, self.bruno, False)
        self.refresh()
        self.assertFalse(services.can_choose_another(self.sr))
        self.assertTrue(cancellation.needs_new_handyman(self.sr))
        self.told(self.admin, 'still needs a handyman')
        self.assertFalse(Notification.objects.filter(recipient=self.customer, title='Choose another handyman').exists())
        self.told(self.customer, 'Your payment is safe')
        with self.assertRaises(ValidationError):
            services.notify_customer_rejection(self.sr)
        with self.assertRaises(ValidationError):
            services.decline_request(self.sr, self.admin)             # it would lose the customer's money
        self.assertEqual(self.reassign(self.chloe).handyman, self.chloe)

    def test_unanswered_offer_is_taken_back(self):
        self.paid()
        self.withdraw()
        first = self.reassign()
        Offer.objects.filter(pk=first.pk).update(sent_at=timezone.now() - timedelta(days=3))
        self.assertFalse(services.can_choose_another(self.sr))        # paid: not the customer's job
        self.reassign(self.chloe)
        first.refresh_from_db()
        self.assertEqual(first.status, 'withdrawn')

    def test_unpaid_is_a_normal_offer(self):
        quote, invoice = self.accept_quote()
        offer = self.reassign(reason='unavailable')
        quote.refresh_from_db()
        invoice.refresh_from_db()
        self.assertEqual((quote.status, invoice.status), ('cancelled', 'cancelled'))
        self.assertIsNone(earlier_price(self.sr))
        services.respond_to_assignment(offer, self.bruno, True)
        self.refresh()
        self.assertEqual(can_quote(self.bruno, self.sr), '')

    def test_materials_bought_by_the_first_handyman_stay_his(self):
        quote, _ = self.paid()
        self.buy(quote)                                               # 480 of the 500 for materials
        self.reassign(reason='no_show')
        price = earlier_price(self.sr)
        self.assertEqual((price['labour'], price['materials'], price['bought']), (Decimal('1000.00'), Decimal('500.00'), Decimal('480')))
        services.respond_to_assignment(Offer.objects.get(handyman=self.bruno), self.bruno, True)
        self.assertEqual(MaterialPurchaseRequest.objects.get().handyman, self.anna)
        self.assertEqual(MaterialReceipt.objects.get().uploaded_by, self.anna)
        self.told(self.admin, 'Materials for MUR 480.00 were already bought (Anna MUR 480.00)')

    def test_rules(self):
        self.paid()
        with self.assertRaises(ValidationError):
            self.reassign()                                           # no reason given
        with self.assertRaises(ValidationError):
            self.reassign(reason='other', note='short')
        with self.assertRaises(ValidationError):
            self.reassign(self.anna, reason='no_show')                # already asked
        HandymanSubscription.objects.filter(handyman=self.bruno).update(expires_on=timezone.localdate() - timedelta(days=60))
        with self.assertRaises(ValidationError):
            self.reassign(reason='no_show')                           # not subscribed
        with self.assertRaises(ValidationError):
            cancellation.reassign(self.sr, self.customer, self.chloe, reason='no_show')
        self.refresh()
        self.assertEqual(self.offer.status, 'accepted')
        job = self.book()
        TimeLog.objects.create(job=job, arrived_at=timezone.now())
        with self.assertRaises(ValidationError):
            self.reassign(self.chloe, reason='no_show')

    def test_missed_inspection_can_be_planned_again(self):
        fee = Invoice.issue_inspection(self.admin, self.sr, timezone.localdate(), 'Look first')
        self.pay(fee)
        visit = self.inspection(days=-1)
        self.reassign(reason='no_show')
        visit.refresh_from_db()
        self.assertEqual(visit.status, 'cancelled')
        self.assertEqual(cancel_plan(self.sr).refund_total, fee.total_amount)      # nobody came

    def test_nobody_eligible(self):
        self.paid()
        HandymanSubscription.objects.exclude(handyman=self.anna).update(expires_on=timezone.localdate() - timedelta(days=60))
        page = self.page(self.admin, 'bookings:admin_reassign', self.sr.pk)
        self.assertContains(page, 'No other handyman can take this job now')
        self.assertContains(page, reverse('bookings:admin_cancel_request', args=[self.sr.pk]))

    def test_the_pages(self):
        _, invoice = self.paid()
        detail = self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk)
        self.assertContains(detail, reverse('bookings:admin_reassign', args=[self.sr.pk]))
        self.assertContains(detail, reverse('bookings:admin_cancel_request', args=[self.sr.pk]))
        form = self.page(self.admin, 'bookings:admin_reassign', self.sr.pk)
        self.assertEqual([h['name'] for h in form.context['handymen']], ['Bruno', 'Chloe'])
        self.assertContains(self.page(self.admin, 'bookings:admin_reassign', self.sr.pk, post={'handyman': '999'}), 'Choose one of the handymen')
        kept = self.page(self.admin, 'bookings:admin_reassign', self.sr.pk, post={'handyman': self.bruno.pk})
        self.assertContains(kept, 'Say why the handyman is replaced')
        done = self.page(self.admin, 'bookings:admin_reassign', self.sr.pk, follow=True,
                         post={'handyman': self.bruno.pk, 'reason': 'no_show'})
        self.assertContains(done, 'was offered to Bruno')
        self.assertContains(done, 'Handymen asked')
        penalty = f"{reverse('payments:penalty_list')}?user={self.anna.pk}&amp;request={self.sr.pk}"
        self.assertContains(done, penalty)
        self.assertContains(self.client.get(penalty.replace('&amp;', '&')), f'<option value="{self.anna.pk}" selected>')
        self.assertEqual(self.page(self.customer, 'bookings:admin_reassign', self.sr.pk).status_code, 403)

    def test_admin_cancels_and_refunds(self):
        _, invoice = self.paid()
        self.withdraw()
        page = self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk)
        self.assertContains(page, f'{invoice.number}: MUR {invoice.total_amount:,.2f}')
        key = page.context['options'][1]['plan'].key
        send = {'asked': 'handyconnect', 'seen_handyconnect': key}
        self.assertContains(self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk, post={}), 'Say who is cancelling')
        self.assertContains(self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk, post=send), 'Say why')
        done = self.page(self.admin, 'bookings:admin_cancel_request', self.sr.pk, follow=True,
                         post={**send, 'reason': 'No other handyman is free'})
        self.assertContains(done, 'No other handyman is free')
        self.assertEqual(Refund.objects.get().amount, invoice.total_amount)
        self.told(self.customer, 'was cancelled by HandyConnect')

    def test_admin_pages_open_for_every_status(self):
        for status, _ in Offer.STATUS_CHOICES:
            for sr_status, _ in ServiceRequest.STATUS_CHOICES:
                Offer.objects.update(status=status)
                ServiceRequest.objects.update(status=sr_status)
                with self.subTest(offer=status, request=sr_status):
                    self.assertEqual(self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk).status_code, 200)
                    self.assertEqual(self.page(self.admin, 'bookings:admin_requests').status_code, 200)
                    self.assertEqual(self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk).status_code, 200)
                    self.assertEqual(self.page(self.anna, 'dashboard:job_requests').status_code, 200)

    def test_dashboard_task(self):
        self.paid()
        self.withdraw()
        self.assertContains(self.page(self.admin, 'dashboard:admin_dashboard'), 'Jobs Without a Handyman')
        rows = self.page(self.admin, 'bookings:admin_requests').context['page']['rows']
        self.assertEqual((rows[0]['stage'], rows[0]['waiting']), ('declined', 'Admin'))
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('bookings:admin_requests') + '?stage=declined'), self.sr.reference)
