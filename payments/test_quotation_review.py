"""Review points on the quotation work (T11): the materials provider, the safeguards before a handyman is released,
the request stages and archive, accepting against expiring, the daily runner and the customer's private photos."""
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from archive import services as archive
from bookings import stages
from bookings.models import Appointment, ServiceRequestAssignment as Offer
from bookings.services import change_handyman
from jobs.models import Job

from .models import CustomerMaterial, Invoice, InvoicePayment, Quotation
from .quotations import (approve_held, confirm_materials_provider, decline_service_quotation, expire_quotation,
                         materials_mismatch, save_material_photo)
from .test_quotation_details import ITEMS, Base, photo
from .test_service_quotation import MATERIALS

MEDIA = tempfile.mkdtemp(prefix='quotation-review-tests-')


class ReviewBase(Base):
    def setUp(self):
        super().setUp()
        self.req.status = 'assigned'
        self.req.chosen_handyman = self.handyman
        self.req.save()

    def late(self, q):
        Quotation.objects.filter(pk=q.pk).update(valid_until=timezone.localdate() - timedelta(days=1))
        q.refresh_from_db()
        return q

    def job(self, **values):
        return Job.objects.create(service_request=self.req, customer=self.customer, handyman=self.handyman,
                                  service_name='Tap', description='Tap', address='Test', **values)


class MaterialsProviderReviewTests(ReviewBase):
    def test_no_material_charges_when_the_customer_provides(self):
        self.req.materials_provider = 'customer'
        self.req.save()
        with self.assertRaises(ValidationError):
            self.submit(materials=MATERIALS)
        self.assertFalse(Quotation.objects.exists())

    def test_changing_to_customer_returns_the_priced_quotation(self):
        self.req.materials_provider = 'handyman'
        self.req.materials_confirmed_at = None
        self.req.save()
        self.configure(confirm_materials_provider=True)
        q = self.submit(estimated_hours='2')
        confirm_materials_provider(self.admin, q, 'customer')
        q.refresh_from_db()
        self.assertEqual(q.status, 'returned')
        self.assertIn('charges MUR 900.00 for materials', q.admin_note)
        with self.assertRaises(ValidationError):
            approve_held(self.admin, q)
        self.assertEqual(q.lines.filter(line_type='material').count(), 2)        # kept as history

    def test_approval_checks_the_charges_too(self):
        q = self.submit(work_to_do='Fix', estimated_hours='2')                   # held for another reason
        self.req.materials_provider = 'customer'
        self.req.save()
        q.refresh_from_db()
        self.assertTrue(materials_mismatch(q))
        with self.assertRaises(ValidationError):
            approve_held(self.admin, q)


class ReleaseSafeguardTests(ReviewBase):
    def assert_kept(self, q, reason):
        q.refresh_from_db(), self.req.refresh_from_db()
        self.assertEqual(q.status, 'declined')
        self.assertEqual(self.req.status, 'assigned')
        self.assertEqual(Offer.objects.get().status, Offer.STATUS_ACCEPTED)
        from notifications.models import Notification
        self.assertTrue(Notification.objects.filter(recipient=self.admin, message__contains=reason).exists(), reason)

    def test_a_job_keeps_the_handyman(self):
        q = self.submit()
        self.job()
        decline_service_quotation(self.customer, q)
        self.assert_kept(q, 'a job already exists')

    def test_the_daily_run_does_not_report_a_blocked_request_again(self):
        from notifications.models import Notification
        q = self.submit()
        self.job()
        decline_service_quotation(self.customer, q)
        before = Notification.objects.count()
        call_command('expire_quotations', stdout=StringIO())
        self.assertEqual(Notification.objects.count(), before)
        self.assert_kept(q, 'a job already exists')

    def test_it_reopens_by_itself_once_nothing_depends_on_the_handyman(self):
        q = self.late(self.submit())
        job = self.job()
        expire_quotation(q)
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'assigned')
        job.status = Job.CANCELLED
        job.save()
        call_command('expire_quotations', stdout=StringIO())
        self.req.refresh_from_db()
        self.assertEqual(self.req.status, 'reviewing')

    def test_a_site_duty_hold_keeps_the_handyman_and_the_job(self):
        q = self.submit()
        job = self.job(status=Job.ON_HOLD, waiting_on='admin_decision')
        decline_service_quotation(self.customer, q)
        self.assert_kept(q, 'on hold')
        job.refresh_from_db()
        self.assertEqual((job.status, job.waiting_on), (Job.ON_HOLD, 'admin_decision'))

    def test_a_confirmed_appointment_keeps_the_handyman(self):
        q = self.submit()
        Appointment.objects.create(service_request=self.req, handyman=self.handyman, appointment_type='service',
                                   appointment_date=timezone.localdate(), time_slot='morning', status='confirmed')
        decline_service_quotation(self.customer, q)
        self.assert_kept(q, 'appointment is confirmed')

    def test_money_and_invoices_keep_the_handyman(self):
        q = self.submit()
        invoice = Invoice.objects.create(request=self.req, invoice_type=Invoice.JOB, total_amount=Decimal('100'),
                                         due_date=timezone.localdate())
        decline_service_quotation(self.customer, q)
        self.assert_kept(q, 'invoice is open or paid')
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.ISSUED)

    def test_a_proposed_date_is_cancelled_and_kept(self):
        q = self.submit()
        visit = Appointment.objects.create(service_request=self.req, handyman=self.handyman, appointment_type='service',
                                           appointment_date=timezone.localdate(), time_slot='morning')
        decline_service_quotation(self.customer, q)
        visit.refresh_from_db()
        self.assertEqual(visit.status, 'cancelled')
        self.assertEqual(visit.events.count(), 1)

    def test_the_provider_is_confirmed_again_for_the_next_handyman(self):
        self.req.materials_provider = 'customer'
        self.req.materials_confirmed_by, self.req.materials_confirmed_at = self.admin, timezone.now()
        self.req.save()
        decline_service_quotation(self.customer, self.submit(materials=[]))
        self.req.refresh_from_db()
        self.assertEqual((self.req.materials_provider, self.req.materials_confirmed_at), ('customer', None))


class StageAndArchiveTests(ReviewBase):
    def stage(self):
        self.req.refresh_from_db()
        return stages.stage_of(self.req)

    def test_expired_then_the_next_handyman(self):
        q = self.late(self.submit())
        expire_quotation(q)
        stage = self.stage()
        self.assertEqual((stage.key, stage.short, stage.waiting_on),
                         (stages.DECLINED, 'Quotation expired · Choosing another', 'Customer'))
        self.assertEqual(stages.customer_stage(self.req).label, stage.label)
        self.assertEqual(stages.stage_of(stages.with_records(type(self.req).objects.all()).get()), stage)
        second = User.objects.create_user('han2', password='x', role='handyman')
        offer = Offer.objects.create(service_request=self.req, handyman=second, status='sent')
        type(self.req).objects.filter(pk=self.req.pk).update(status='submitted')      # as send_request leaves it
        self.assertEqual(self.stage().key, stages.SUBMITTED)
        Offer.objects.filter(pk=offer.pk).update(status='accepted')
        self.req.refresh_from_db()
        self.req.status = 'assigned'
        self.req.save()
        self.assertEqual(self.stage().key, stages.ASSIGNED)

    def test_declined_says_so(self):
        decline_service_quotation(self.customer, self.submit())
        self.assertEqual(self.stage().label, 'Quotation declined · Choosing another')

    def test_an_expired_quotation_can_be_archived_and_brought_back(self):
        q = self.late(self.submit())
        expire_quotation(q)
        q.refresh_from_db()
        self.assertTrue(archive.is_finished(archive.QUOTATIONS, q))
        archive.archive(archive.QUOTATIONS, q, self.customer)
        self.assertTrue(archive.is_archived(archive.QUOTATIONS, q, self.customer))
        archive.unarchive(archive.QUOTATIONS, q, self.customer)
        self.assertFalse(archive.is_archived(archive.QUOTATIONS, q, self.customer))


class AcceptAgainstExpiryTests(ReviewBase):
    """Two requests that loaded the same sent quotation: only the first one to write wins."""

    def test_expired_first(self):
        q = self.submit()
        stale = Quotation.objects.get(pk=q.pk)                       # loaded while it was still valid
        self.late(q)
        self.assertTrue(expire_quotation(q))
        with self.assertRaises(ValidationError):
            stale.accept(self.customer)
        with self.assertRaises(ValidationError):
            stale.decline(self.customer)
        q.refresh_from_db()
        self.assertEqual(q.status, 'expired')

    def test_accepted_first(self):
        q = self.submit()
        stale = Quotation.objects.get(pk=q.pk)
        q.accept(self.customer)
        Quotation.objects.filter(pk=q.pk).update(valid_until=timezone.localdate() - timedelta(days=1))
        self.assertFalse(expire_quotation(stale))
        q.refresh_from_db()
        self.assertEqual(q.status, 'accepted')
        self.assertEqual(Offer.objects.get().status, Offer.STATUS_ACCEPTED)

    def test_the_daily_runner_expires_quotations(self):
        q = self.late(self.submit())
        call_command('run_daily_tasks', stdout=StringIO(), stderr=StringIO())
        q.refresh_from_db()
        self.assertEqual(q.status, 'expired')


class LegacyRouteTests(ReviewBase):
    def test_admin_routes_cannot_send_or_edit_a_service_quotation_past_the_hours_check(self):
        q = self.submit(estimated_hours=None)
        self.assertEqual(q.status, 'held')
        self.login(self.admin)
        for name in ('quotation_send', 'quotation_edit', 'quotation_send_to_handyman'):
            self.client.post(reverse(f'payments:{name}', args=[q.pk]), {'total_amount': '1', 'work_description': 'x'})
            q.refresh_from_db()
            self.assertEqual(q.status, 'held', name)


@override_settings(MEDIA_ROOT=MEDIA)
class ReassignmentAndPhotoTests(ReviewBase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def test_whole_reassignment_through_the_pages(self):
        second = User.objects.create_user('han2', password='x', role='handyman')
        first = self.submit()
        self.login(self.customer)
        self.client.post(reverse('payments:quotation_detail', args=[first.pk]), {'decline': '1'})
        self.req.refresh_from_db()
        # Choosing is tested by the service itself: which handymen are listed depends on profiles and skills
        from unittest.mock import patch
        with patch('bookings.services.forward_block', return_value=''):
            offer = change_handyman(self.req, second)
        self.login(second)
        with patch('bookings.views._forward_block', return_value=''):
            self.client.post(reverse('bookings:handyman_respond', args=[offer.pk]), {'action': 'accept'})
        offer.refresh_from_db()
        self.assertEqual(offer.status, 'accepted')
        self.client.post(reverse('payments:estimate_submit', args=[self.req.pk]), {
            'service': self.any_service(), 'work_to_do': 'Replace the leaking kitchen tap and washer',
            'parts_or_areas': 'Kitchen sink', 'labour_amount': '1200', 'estimated_hours': '3'})
        new = Quotation.objects.get(labour_estimate__handyman=second)
        self.assertEqual(new.status, 'held')                               # confirmation starts again
        self.login(self.admin)
        self.client.post(reverse('payments:quotation_confirm_provider', args=[new.pk]), {'provider': 'handyman'})
        self.client.post(reverse('payments:quotation_check', args=[new.pk]), {'action': 'approve'})
        new.refresh_from_db()
        self.assertEqual(new.status, 'sent')
        self.login(self.customer)
        self.client.post(reverse('payments:quotation_detail', args=[new.pk]), {'accept': '1'})
        new.refresh_from_db(), first.refresh_from_db()
        self.assertEqual((first.status, new.status), ('declined', 'accepted'))
        self.assertEqual(Invoice.objects.get().total_amount, new.total_amount)
        self.login(self.handyman)
        self.assertEqual(self.client.get(reverse('payments:handyman_quotation_detail', args=[new.pk])).status_code, 404)

    def item(self):
        self.req.materials_provider = 'customer'
        self.req.save()
        q = self.submit(customer_materials=ITEMS, materials=[])
        q.accept(self.customer)
        return q.customer_materials.first()

    def test_the_file_address_itself_is_closed_to_everyone(self):
        item = self.item()
        save_material_photo(self.customer, item, photo())
        url = '/media/' + item.photo.name
        for user in (None, self.customer, self.handyman, self.admin):
            if user:
                self.login(user)
            for path in (url, url.replace('customer_material_photos/', 'x/../customer_material_photos/')):
                self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_only_the_customer_of_the_request_can_upload(self):
        item = self.item()
        url = reverse('payments:customer_material_upload', args=[item.pk])
        self.assertEqual(self.client.post(url, {'photo': photo()}).status_code, 302)        # sign in first
        stranger = User.objects.create_user('other', password='x', role='customer')
        for user in (stranger, self.handyman, self.admin):
            self.login(user)
            self.assertIn(self.client.post(url, {'photo': photo()}).status_code, (403, 404))
        item.refresh_from_db()
        self.assertFalse(item.photo)

    def test_site_duty_work_keeps_the_customer_material_record(self):
        item = self.item()
        save_material_photo(self.customer, item, photo())
        job = self.job(status=Job.ON_HOLD, waiting_on='admin_decision')
        with self.assertRaises(ValidationError):
            decline_service_quotation(self.customer, item.quotation)          # accepted: cannot be declined
        self.assertFalse(expire_quotation(item.quotation))
        job.refresh_from_db()
        self.assertEqual(job.status, Job.ON_HOLD)
        self.assertTrue(CustomerMaterial.objects.get(pk=item.pk).photo)
