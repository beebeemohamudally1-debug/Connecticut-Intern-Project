"""Review of 23 Dec, point 4: a handyman who withdrew or was replaced, and the paid job that goes to the next one."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts import admin_appointments
from jobs.models import Job
from payments import new_price
from payments.models import MaterialReceipt
from payments.payouts import suggested_amounts

from . import services
from .models import Appointment, InspectionRequest, ServiceRequestAssignment as Offer
from .stages import stage_of
from .test_cancellation import Base


class Labels(Base):
    def test_a_withdrawal_is_not_a_decline(self):
        self.paid()
        self.withdraw()
        self.assertEqual(stage_of(self.sr).short, 'Handyman withdrew')
        self.assertContains(self.page(self.admin, 'bookings:admin_requests'), 'Handyman withdrew')

    def test_a_replacement_has_its_own_label(self):
        self.accept_quote()                       # not paid: nobody is sent yet, the customer chooses the next one
        self.offer.status, self.offer.ended_by_role = Offer.STATUS_ENDED, 'admin'
        self.offer.save(update_fields=['status', 'ended_by_role'])
        self.assertEqual(stage_of(self.sr).short, 'Handyman replaced')

    def test_a_real_decline_keeps_its_label(self):
        self.offer.status = Offer.STATUS_REJECTED
        self.offer.save(update_fields=['status'])
        self.assertNotIn(stage_of(self.sr).short, ('Handyman withdrew', 'Handyman replaced'))


class PaidReassign(Base):
    """The new handyman sets his own price since the team decision of 28 Dec: the money is in test_new_price.py."""

    def test_scheduling_sees_the_service_quotation(self):
        self.paid()
        services.respond_to_assignment(self.reassign(reason='no_show'), self.bruno, True)
        self.refresh()
        self.assertFalse(admin_appointments._payment_checks(self.sr)['ready'])           # his price is not approved yet
        new_price.approve(self.quote(handyman=self.bruno), self.customer)
        self.sr.refresh_from_db()
        checks = admin_appointments._payment_checks(self.sr)
        rows = {r['label']: r['value'] for r in checks['rows']}
        self.assertEqual((rows['Service quotation'], rows['Labour payment'], checks['ready']), ('Accepted', 'Received', True))
        self.assertIn(self.sr, [sr for sr, _ in admin_appointments._eligible_requests(Appointment.TYPE_SERVICE)])

    def test_partly_bought_materials_are_counted_once(self):
        quote, _ = self.paid()
        self.buy(quote, amount='300')             # anna bought 300 of the 500 for materials
        services.respond_to_assignment(self.reassign(reason='no_show'), self.bruno, True)
        self.refresh()
        new = self.quote(handyman=self.bruno, price='200')                # he quotes what is still missing
        new_price.approve(new, self.customer)                             # 1,350 of the 1,650 counts, his price is 1,350
        MaterialReceipt.objects.create(purchase_request=new.purchase_request, uploaded_by=self.bruno, image='y.png',
                                       amount_spent=Decimal('180'), status='approved')
        job = self.book(handyman=self.bruno, days=4)
        self.assertEqual(suggested_amounts(job)[1], Decimal('180'))       # only his own receipts
        self.told(self.admin, 'repay him separately')


class ReadOnlyHistory(Base):
    def test_his_open_inspection_request_is_closed(self):
        ask = InspectionRequest.objects.create(service_request=self.sr, handyman=self.anna, reason='See the pipe')
        self.withdraw()
        ask.refresh_from_db()
        self.assertEqual(ask.status, InspectionRequest.CLOSED)

    def test_he_cannot_mark_a_visit_after_leaving(self):
        visit = self.inspection(days=-1)
        self.withdraw()
        Appointment.objects.filter(pk=visit.pk).update(status=Appointment.STATUS_CONFIRMED)
        with self.assertRaisesMessage(ValidationError, 'no longer on this request'):
            services.complete_inspection(visit, self.anna)
        services.complete_inspection(visit, self.admin)                   # the administrator still can

    def test_messages_are_read_only(self):
        from .thread import post_message
        post_message(self.anna, self.sr, 'Is the tap under the sink?')
        self.withdraw()
        page = self.page(self.anna, 'bookings:thread_page', self.sr.pk)
        self.assertContains(page, 'Is the tap under the sink?')                 # he keeps the history
        self.assertContains(page, 'You have declined or left this request.')    # but cannot write
        with self.assertRaises(ValidationError):
            post_message(self.anna, self.sr, 'One more question')
