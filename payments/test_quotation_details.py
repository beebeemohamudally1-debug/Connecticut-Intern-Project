"""Quotation details and checks (T11): estimated hours, hours against price, the confirmed materials provider,
the validity date with its expiry command, the request reopening after a decline or expiry, and the items the
customer supplies with a photo of each."""
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import User
from bookings.models import ServiceRequestAssignment as Offer
from bookings.services import can_choose_another, request_inspection
from notifications.models import Notification
from services.models import Service
from site_settings.models import SiteSettings

from .models import MaterialPurchaseRequest, Quotation
from .quotations import (approve_held, confirm_materials_provider, decline_service_quotation, expire_quotation,
                         return_held, save_material_photo)
from .test_service_quotation import ServiceFlowBase

MEDIA = tempfile.mkdtemp(prefix='quotation-details-tests-')
ITEMS = [{'description': 'Mixer tap', 'quantity': '1'}, {'description': 'Hose', 'quantity': '2'},
         {'description': '', 'quantity': ''}]


def photo(name='tap.png'):
    buffer = BytesIO()
    Image.new('RGB', (20, 20), '#2563EB').save(buffer, 'PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


class Base(ServiceFlowBase):
    def configure(self, **values):
        SiteSettings(**values).save()

    def login(self, user):
        self.client.force_login(user)

    def any_service(self):
        return str(Service.objects.get(name='Tap replacement').pk)          # matches the work described below

    def form(self, **over):
        """What the handyman's quotation page posts."""
        data = {'service': self.any_service(), 'work_to_do': 'Replace the leaking kitchen tap and washer',
                'parts_or_areas': 'Kitchen sink', 'labour_amount': '1000', 'estimated_hours': '2', 'note': ''}
        data.update(over)
        return self.client.post(reverse('payments:estimate_submit', args=[self.req.pk]), data)

    def told(self, user, start):
        return Notification.objects.filter(recipient=user, title__startswith=start).count()


class HoursTests(Base):
    def test_missing_hours_are_held(self):
        q = self.submit(estimated_hours=None)
        self.assertEqual(q.status, 'held')
        self.assertIn('Missing hours', q.hold_reasons)
        self.assertEqual(self.told(self.customer, ''), 0)

    def test_the_form_holds_empty_hours_and_sends_filled_ones(self):
        self.login(self.handyman)
        self.form(estimated_hours='')
        self.assertIn('Missing hours', Quotation.objects.get().hold_reasons)
        return_held(self.admin, Quotation.objects.get(), 'Add the hours')
        old = Quotation.objects.get()
        self.client.post(reverse('payments:handyman_quotation_revise', args=[old.pk]), {
            'service': self.any_service(), 'work_to_do': 'Replace the leaking kitchen tap and washer',
            'parts_or_areas': 'Kitchen sink', 'labour_amount': '1000', 'estimated_hours': '2.5'})
        new = Quotation.objects.get(previous=old)
        self.assertEqual((new.status, new.estimated_hours), ('sent', Decimal('2.50')))

    def test_wrong_hours_are_refused(self):
        for bad in ('0', '-1', '1000', 'two', 'NaN', 'Infinity', '0.001'):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                self.submit(estimated_hours=bad)
        self.assertFalse(Quotation.objects.exists())

    def test_hours_against_price(self):
        self.configure(hourly_rate_min=Decimal('300'), hourly_rate_max=Decimal('800'))
        for hours, held in (('2', False), ('1.25', False), ('1.24', True), ('3.33', False), ('3.34', True)):
            with self.subTest(hours=hours):                    # labour 1000: 1.25 h is exactly 800 an hour
                q = self.submit(estimated_hours=hours)
                self.assertEqual('Hours and price' in q.hold_reasons, held, q.hold_reasons)
                q.cancel(self.admin)

    def test_no_range_means_no_rate_check_and_one_side_is_enough(self):
        self.assertEqual(self.submit(estimated_hours='0.5').status, 'sent')
        Quotation.objects.get().cancel(self.admin)
        self.configure(hourly_rate_max=Decimal('800'))
        self.assertIn('up to MUR 800.00 an hour', self.submit(estimated_hours='0.5').hold_reasons)

    def test_high_amount_uses_the_settings_page(self):
        self.configure(quotation_hold_amount=Decimal('2000'))
        self.assertIn('High amount', self.submit(estimated_hours='2').hold_reasons)      # total 2050

    def test_hours_show_on_every_side(self):
        q = self.submit(estimated_hours='2.5')
        for user, url in ((self.customer, 'quotation_detail'), (self.handyman, 'handyman_quotation_detail'),
                          (self.admin, 'quotation_detail_admin')):
            self.login(user)
            self.assertContains(self.client.get(reverse(f'payments:{url}', args=[q.pk])), '2.5 hours')
        self.assertEqual(self.client.get(reverse('payments:quotation_pdf', args=[q.pk])).status_code, 200)


class ReopenTests(Base):
    """Declined or expired: the same request is open for another handyman."""

    def setUp(self):
        super().setUp()
        self.req.status = 'assigned'
        self.req.chosen_handyman = self.handyman
        self.req.save()

    def late(self, q, days=1):
        Quotation.objects.filter(pk=q.pk).update(valid_until=timezone.localdate() - timedelta(days=days))
        q.refresh_from_db()
        return q

    def run_command(self):
        out = StringIO()
        call_command('expire_quotations', stdout=out)
        return out.getvalue()

    def test_decline_reopens_the_request(self):
        q = self.submit()
        self.login(self.customer)
        page = self.client.post(reverse('payments:quotation_detail', args=[q.pk]), {'decline': '1'}, follow=True)
        q.refresh_from_db(), self.req.refresh_from_db()
        self.assertEqual((q.status, self.req.status), ('declined', 'reviewing'))
        self.assertEqual(Offer.objects.get().status, Offer.STATUS_RELEASED)
        self.assertTrue(can_choose_another(self.req))
        link = reverse('customer_portal:request_submitted', args=[self.req.pk])
        self.assertContains(page, link + '#choose')
        self.assertContains(self.client.get(link), 'You declined the quotation from')
        self.assertContains(self.client.get(reverse('customer_portal:requests')), 'Quotation declined')
        self.assertEqual(self.told(self.handyman, 'Quotation declined'), 1)
        self.assertEqual(MaterialPurchaseRequest.objects.get().quotation, q)     # the material record is kept

    def test_admin_request_pages_open_after_a_decline(self):
        decline_service_quotation(self.customer, self.submit())
        self.login(self.admin)
        self.assertContains(self.client.get(reverse('bookings:admin_requests')), 'Choosing another')
        self.assertContains(self.client.get(reverse('bookings:admin_request_detail', args=[self.req.pk])),
                            'can now choose another handyman')

    def test_the_next_handyman_can_inspect_and_quote(self):
        decline_service_quotation(self.customer, self.submit())
        second = User.objects.create_user('han2', password='x', role='handyman')
        Offer.objects.create(service_request=self.req, handyman=second, status='accepted')
        self.req.refresh_from_db()
        self.req.status = 'assigned'
        self.req.save()
        with self.assertRaises(ValidationError):
            self.submit()                                                  # the first handyman is out
        request_inspection(self.req, second, 'I need to see the pipes')
        self.handyman = second
        q = self.submit(estimated_hours='2')
        self.assertEqual((q.status, q.handyman), ('held', second))       # confirmation starts again
        confirm_materials_provider(self.admin, q, 'handyman')
        q = approve_held(self.admin, q)
        self.assertEqual((q.status, q.handyman), ('sent', second))
        self.assertTrue(q.number.endswith('-2'))

    def test_valid_until_is_set_when_sent(self):
        today = timezone.localdate()
        self.assertEqual(self.submit().valid_until, today + timedelta(days=14))
        Quotation.objects.get().cancel(self.admin)
        self.configure(quotation_valid_days=5)
        held = self.submit(work_to_do='Fix')
        self.assertIsNone(held.valid_until)                                # the days start when the customer gets it
        held = approve_held(self.admin, held)
        self.assertEqual(held.valid_until, today + timedelta(days=5))

    def test_command_expires_only_late_unanswered_quotations(self):
        q = self.late(self.submit(), days=0)                               # the last day still counts
        self.assertIn('0 quotation(s) expired', self.run_command())
        self.late(q)
        self.assertIn('1 quotation(s) expired', self.run_command())
        self.assertIn('0 quotation(s) expired', self.run_command())        # running it again does nothing
        q.refresh_from_db(), self.req.refresh_from_db()
        self.assertEqual((q.status, self.req.status), ('expired', 'reviewing'))
        self.assertTrue(can_choose_another(self.req))
        for user in (self.customer, self.handyman, self.admin):
            self.assertEqual(self.told(user, 'Quotation expired'), 1)

    def test_accepted_or_changes_asked_never_expire(self):
        q = self.submit()
        q.request_revision(self.customer, 'Cheaper')
        self.late(q)
        self.assertIn('0 quotation(s) expired', self.run_command())
        self.assertFalse(expire_quotation(q))

    def test_a_late_quotation_cannot_be_accepted_before_the_command_runs(self):
        q = self.late(self.submit())
        self.assertRaises(ValidationError, q.accept, self.customer)
        self.login(self.customer)
        url = reverse('payments:quotation_detail', args=[q.pk])
        self.assertNotContains(self.client.get(url), 'name="accept"')
        self.client.post(url, {'accept': '1'})
        q.refresh_from_db()
        self.assertEqual(q.status, 'expired')
        self.assertFalse(self.req.invoices.exists())

    def test_command_reopens_requests_stuck_by_an_older_decline(self):
        self.submit().decline(self.customer)                               # how a decline was saved before
        self.assertFalse(can_choose_another(self.req))
        self.assertIn('1 request(s) reopened', self.run_command())
        self.req.refresh_from_db()
        self.assertTrue(can_choose_another(self.req))

    def test_command_leaves_a_newer_quotation_alone(self):
        self.submit().decline(self.customer)
        self.submit()
        self.assertIn('0 request(s) reopened', self.run_command())


class MaterialsProviderTests(Base):
    def setUp(self):
        super().setUp()
        self.req.materials_provider = 'customer'
        self.req.materials_confirmed_at = None
        self.req.save()

    def test_on_by_default(self):
        self.assertFalse(SiteSettings.objects.exists())
        q = self.submit(estimated_hours='2', materials=[])
        self.assertEqual(q.status, 'held')
        self.assertIn('confirm who provides', q.hold_reasons)

    def test_can_be_switched_off(self):
        self.configure(confirm_materials_provider=False)
        self.assertEqual(self.submit(estimated_hours='2', materials=[]).status, 'sent')

    def test_confirm_then_approve(self):
        self.configure(confirm_materials_provider=True)
        q = self.submit(estimated_hours='2', materials=[])
        self.assertIn('confirm who provides', q.hold_reasons)
        with self.assertRaises(ValidationError):
            approve_held(self.admin, q)
        self.login(self.handyman)
        url = reverse('payments:quotation_confirm_provider', args=[q.pk])
        self.assertEqual(self.client.post(url, {'provider': 'customer'}).status_code, 403)
        self.login(self.admin)
        self.assertContains(self.client.get(reverse('payments:quotation_detail_admin', args=[q.pk])), url)
        self.client.post(url, {'provider': 'nobody'})
        self.req.refresh_from_db()
        self.assertIsNone(self.req.materials_confirmed_at)
        self.client.post(url, {'provider': 'customer'})
        self.client.post(reverse('payments:quotation_check', args=[q.pk]), {'action': 'approve'})
        q.refresh_from_db(), self.req.refresh_from_db()
        self.assertEqual((q.status, self.req.materials_confirmed_by), ('sent', self.admin))
        self.assertEqual(self.told(self.customer, 'Materials for'), 0)      # nothing changed, nobody is told

    def test_a_correction_is_told_to_both_and_must_match_the_quotation(self):
        self.configure(confirm_materials_provider=True)
        q = self.submit(estimated_hours='2', customer_materials=ITEMS, materials=[])
        self.assertTrue(confirm_materials_provider(self.admin, q, 'handyman'))
        for user in (self.customer, self.handyman):
            self.assertEqual(self.told(user, 'Materials for'), 1)
        with self.assertRaises(ValidationError):                            # it still lists customer items
            approve_held(self.admin, q)


@override_settings(MEDIA_ROOT=MEDIA)
class CustomerMaterialTests(Base):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        super().setUp()
        self.req.materials_provider = 'customer'
        self.req.save()

    def test_form_saves_the_list_and_a_new_version_keeps_it(self):
        self.login(self.handyman)
        self.assertContains(self.client.get(reverse('payments:estimate_submit', args=[self.req.pk])), 'supply_description')
        self.form(supply_description=['Mixer tap', ''], supply_quantity=['1', ''])
        q = Quotation.objects.get()
        self.assertEqual([str(m) for m in q.customer_materials.all()], ['1 x Mixer tap'])
        self.assertEqual(q.total_amount, Decimal('1150.00'))                # not in the price
        q.request_revision(self.customer, 'Change it')
        self.assertContains(self.client.get(reverse('payments:handyman_quotation_revise', args=[q.pk])), 'value="Mixer tap"')

    def test_wrong_rows_are_refused(self):
        for row in ({'description': '', 'quantity': '2'}, {'description': 'Tap', 'quantity': ''},
                    {'description': 'Tap', 'quantity': '0'}, {'description': 'Tap', 'quantity': '1.5'},
                    {'description': 'x' * 201, 'quantity': '1'}):
            with self.subTest(row=row), self.assertRaises(ValidationError):
                self.submit(customer_materials=[row])

    def test_not_when_the_handyman_buys(self):
        self.req.materials_provider = 'handyman'
        self.req.save()
        with self.assertRaises(ValidationError):
            self.submit(customer_materials=ITEMS)
        self.login(self.handyman)
        self.assertNotContains(self.client.get(reverse('payments:estimate_submit', args=[self.req.pk])), 'supply_description')

    def test_photos_after_approval_and_the_handyman_is_told_once(self):
        q = self.submit(customer_materials=ITEMS, materials=[])
        tap, hose = q.customer_materials.all()
        url = reverse('payments:customer_material_upload', args=[tap.pk])
        self.login(self.customer)
        self.client.post(url, {'photo': photo()})
        tap.refresh_from_db()
        self.assertFalse(tap.photo)                                         # approve first
        q.accept(self.customer)
        self.client.post(url, {'photo': SimpleUploadedFile('tap.png', b'not a picture', content_type='image/png')})
        tap.refresh_from_db()
        self.assertFalse(tap.photo)
        self.client.post(url, {'photo': photo('../../evil.png')})
        tap.refresh_from_db()
        self.assertTrue(tap.photo.name.startswith('customer_material_photos/'))
        self.assertNotIn('evil', tap.photo.name)
        self.assertEqual(self.told(self.handyman, "Customer's materials ready"), 0)     # the hose is missing
        self.client.post(reverse('payments:customer_material_upload', args=[hose.pk]), {'photo': photo()})
        self.client.post(url, {'photo': photo()})                            # replacing does not tell them again
        self.assertEqual(self.told(self.handyman, "Customer's materials ready"), 1)

    def test_replacing_deletes_the_old_file(self):
        q = self.submit(customer_materials=ITEMS, materials=[])
        q.accept(self.customer)
        item = q.customer_materials.first()
        save_material_photo(self.customer, item, photo())
        first, storage = item.photo.name, item.photo.storage
        with self.captureOnCommitCallbacks(execute=True):
            save_material_photo(self.customer, item, photo())
        self.assertFalse(storage.exists(first))
        self.assertTrue(storage.exists(item.photo.name))

    def test_photo_is_private(self):
        q = self.submit(customer_materials=ITEMS, materials=[])
        q.accept(self.customer)
        item = q.customer_materials.first()
        save_material_photo(self.customer, item, photo())
        view, upload = (reverse(f'payments:customer_material_{name}', args=[item.pk]) for name in ('photo', 'upload'))
        self.assertEqual(self.client.get(view).status_code, 302)             # log in first
        for user in (self.customer, self.handyman, self.admin):
            self.login(user)
            response = self.client.get(view)
            self.assertEqual(response.status_code, 200)
            response.close()
        for role in ('customer', 'handyman'):
            self.login(User.objects.create_user(f'other_{role}', password='x', role=role))
            self.assertEqual(self.client.get(view).status_code, 404)
            self.assertIn(self.client.post(upload, {'photo': photo()}).status_code, (403, 404))

    def test_list_and_photos_show_on_every_side(self):
        q = self.submit(customer_materials=ITEMS, materials=[])
        q.accept(self.customer)
        save_material_photo(self.customer, q.customer_materials.first(), photo())
        link = reverse('payments:customer_material_photo', args=[q.customer_materials.first().pk])
        for user, name in ((self.customer, 'quotation_detail'), (self.handyman, 'handyman_quotation_detail'),
                           (self.admin, 'quotation_detail_admin')):
            self.login(user)
            page = self.client.get(reverse(f'payments:{name}', args=[q.pk]))
            self.assertContains(page, link)
            self.assertContains(page, '2 x Hose')
        self.login(self.handyman)
        self.assertContains(self.client.get(reverse('dashboard:assigned_jobs')), '1 of 2 with a photo')


class SettingsTests(Base):
    def post(self, **values):
        self.login(self.admin)
        return self.client.post(reverse('site_settings:settings'), {'tab': 'payments', **values})

    def test_save_and_show(self):
        self.post(hourly_rate_min='300', hourly_rate_max='900', quotation_valid_days='7', confirm_materials_provider='on')
        row = SiteSettings.objects.get()
        self.assertEqual((row.hourly_rate_min, row.hourly_rate_max, row.quotation_valid_days, row.confirm_materials_provider),
                         (Decimal('300'), Decimal('900'), 7, True))

    def test_wrong_values_are_refused(self):
        for bad in ({'hourly_rate_min': '900', 'hourly_rate_max': '300'}, {'hourly_rate_min': '0'},
                    {'quotation_valid_days': '0'}, {'quotation_valid_days': '366'}):
            with self.subTest(bad=bad):
                response = self.post(**bad)
                self.assertEqual((response.status_code, response.context['tab']), (200, 'payments'))
        self.assertFalse(SiteSettings.objects.exists())
