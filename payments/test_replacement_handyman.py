"""Second review of T11: a replacement handyman after a revised, declined or expired quotation can ask for an
inspection and be answered, and a materials-only quotation is not asked for labour hours."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from bookings.models import Appointment, InspectionRequest, ServiceRequestAssignment as Offer
from site_settings.models import SiteSettings
from notifications.models import Notification
from bookings.services import (answer_inspection, cancel_appointment, can_answer_inspection, confirm_appointment,
                               create_appointment_proposal, request_inspection)

from .models import Invoice, Quotation
from .quotations import (check_quotation, confirm_materials_provider, decline_service_quotation, expire_quotation,
                         revise_service_quotation)
from .test_quotation_review import ReviewBase
from . import test_site_duty


class ReplacementInspectionTests(ReviewBase):
    def revised(self):
        """A quotation with history: the first version is 'replaced', the second is the live one."""
        first = self.submit()
        first.request_revision(self.customer, 'Cheaper please')
        second = revise_service_quotation(self.handyman, first, work_to_do='Replace the leaking kitchen tap and washer',
                                          parts_or_areas='Kitchen sink', labour_amount='900', materials=[])
        first.refresh_from_db()
        self.assertEqual((first.status, second.status), ('replaced', 'sent'))
        return first, second

    def replacement(self):
        new = User.objects.create_user('han2', password='x', role='handyman')
        Offer.objects.create(service_request=self.req, handyman=new, status='accepted')
        self.req.refresh_from_db()
        self.req.status = 'assigned'
        self.req.chosen_handyman = new
        self.req.save()
        return new

    def check_new_handyman_is_answered(self, new, accept):
        ask = request_inspection(self.req, new, 'I need to see the pipes')
        self.assertTrue(can_answer_inspection(ask))
        self.login(self.customer)
        page = self.client.get(reverse('customer_portal:request_submitted', args=[self.req.pk]))
        self.assertContains(page, 'I need to see the pipes')
        answer_inspection(ask, self.customer, accept)
        ask.refresh_from_db()
        self.assertEqual(ask.status, InspectionRequest.ACCEPTED if accept else InspectionRequest.DECLINED)
        return ask

    def test_after_declining_a_revised_quotation(self):
        first, second = self.revised()
        decline_service_quotation(self.customer, second)
        new = self.replacement()
        self.login(new)
        row = self.client.get(reverse('dashboard:job_requests'))
        self.assertTrue([a for a in row.context['answered'] if a.can_quote_now])
        self.check_new_handyman_is_answered(new, accept=False)
        first.refresh_from_db(), second.refresh_from_db()
        self.assertEqual((first.status, second.status), ('replaced', 'declined'))         # history kept

    def test_after_the_quotation_expired_and_an_earlier_visit(self):
        visit = Appointment.objects.create(service_request=self.req, handyman=self.handyman, time_slot='morning',
                                           appointment_type='inspection', appointment_date=timezone.localdate(),
                                           status='completed')
        q = self.late(self.submit())
        expire_quotation(q)
        new = self.replacement()
        ask = self.check_new_handyman_is_answered(new, accept=True)
        day = timezone.localdate() + timedelta(days=5)
        proposed = create_appointment_proposal(service_request=self.req, handyman=new, appointment_type='inspection',
                                               day=day, slot='morning', notes='', actor=self.admin)
        self.assertEqual((proposed.handyman, ask.handyman), (new, new))
        visit.refresh_from_db()
        self.assertEqual(visit.status, 'completed')

    def used_fee(self):
        """The first handyman's visit: made, and its fee paid."""
        Appointment.objects.create(service_request=self.req, handyman=self.handyman, time_slot='morning',
                                   appointment_type='inspection', appointment_date=timezone.localdate(),
                                   status='completed')
        fee = Invoice.issue_inspection(self.admin, self.req, timezone.localdate(), 'Visit', fee=Decimal('500'))
        fee.record_payment(self.admin, amount=fee.total_amount, date_received=timezone.localdate(), clear=True)
        fee.refresh_from_db()
        self.assertEqual((fee.status, fee.refundable), (Invoice.PAID, Decimal('500')))
        return fee

    def test_cancelling_the_replacement_visit_leaves_the_used_fee_alone(self):
        fee = self.used_fee()
        decline_service_quotation(self.customer, self.submit())
        new = self.replacement()
        self.check_new_handyman_is_answered(new, accept=True)
        day = timezone.localdate() + timedelta(days=5)
        schedule = lambda: create_appointment_proposal(
            service_request=self.req, handyman=new, appointment_type='inspection', day=day, slot='morning',
            notes='', actor=self.admin)
        visit = schedule()
        Notification.objects.all().delete()
        cancel_appointment(visit, self.admin, 'The handyman is ill')
        self.assertFalse(Notification.objects.filter(title='Inspection cancelled after payment').exists())
        for note in Notification.objects.filter(recipient=self.customer):
            self.assertNotIn('refund', note.message.lower())
        fee.refresh_from_db()
        self.assertEqual((fee.status, fee.refundable), (Invoice.PAID, Decimal('500')))
        schedule()                                                        # rescheduling works as before
        self.assertEqual(Invoice.objects.filter(invoice_type=Invoice.INSPECTION).get().pk, fee.pk)

    def test_an_unused_fee_is_still_offered_back(self):
        request_inspection(self.req, self.handyman, 'I need to see the pipes')
        answer_inspection(InspectionRequest.objects.get(), self.customer, True)
        visit = create_appointment_proposal(service_request=self.req, handyman=self.handyman,
                                            appointment_type='inspection', slot='morning', notes='', actor=self.admin,
                                            day=timezone.localdate() + timedelta(days=5))
        fee = Invoice.objects.get(invoice_type=Invoice.INSPECTION)
        fee.record_payment(self.admin, amount=fee.total_amount, date_received=timezone.localdate(), clear=True)
        cancel_appointment(visit, self.admin, 'The handyman is ill')
        self.assertTrue(Notification.objects.filter(title='Inspection cancelled after payment').exists())

    def test_quoting_without_a_visit_does_not_refund_the_earlier_handymans_fee(self):
        fee = self.used_fee()
        decline_service_quotation(self.customer, self.submit())
        new = self.replacement()
        request_inspection(self.req, new, 'I need to see the pipes')
        self.handyman = new
        self.submit(materials=[])
        self.assertEqual(InspectionRequest.objects.get().status, InspectionRequest.CLOSED)
        self.assertFalse(Notification.objects.filter(title__icontains='refund').exists())
        fee.refresh_from_db()
        self.assertEqual(fee.status, Invoice.PAID)

    def test_the_current_handymans_own_quotation_still_blocks(self):
        self.submit()
        with self.assertRaisesMessage(Exception, 'A quotation already exists'):
            request_inspection(self.req, self.handyman, 'I need to see the pipes')


class MaterialsOnlyHoursTests(ReviewBase):
    def extra(self, **values):
        base = self.submit()
        return Quotation(request=self.req, quotation_type=Quotation.EXTRA, extra_for=base,
                         labour_estimate=base.labour_estimate, materials_amount=100, total_amount=100, **values)

    def test_no_hours_or_provider_reason_on_a_materials_only_quotation(self):
        self.configure(confirm_materials_provider=True)
        base_reasons = check_quotation(self.extra(), 'An additional connector is needed now', 'Kitchen sink tap')
        self.assertFalse([r for r in base_reasons if r.startswith(('Missing hours', 'Materials:', 'Hours'))],
                         base_reasons)

    def test_a_service_quotation_still_needs_hours(self):
        self.assertIn('Missing hours', self.submit(estimated_hours=None).hold_reasons)


class OnSiteMaterialsHoursTests(test_site_duty.SiteDutyTests):
    def test_additional_materials_are_not_held_for_hours_or_provider(self):
        SiteSettings(confirm_materials_provider=True).save()
        extra = self.send_on_site()
        self.assertNotIn('Missing hours', extra.hold_reasons)
        self.assertNotIn('Materials:', extra.hold_reasons)


class HeldRowActionTests(ReviewBase):
    def test_approve_in_the_list_is_blocked_until_the_provider_is_confirmed(self):
        self.req.materials_confirmed_at = None
        self.req.save()
        q = self.submit()
        self.login(self.admin)
        url = reverse('payments:quotation_list')
        self.assertContains(self.client.get(url), 'data-ra-blocked="Confirm who provides the materials first."')
        confirm_materials_provider(self.admin, q, 'handyman')
        self.assertNotContains(self.client.get(url), 'data-ra-blocked="Confirm who provides')
