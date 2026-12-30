"""My profile (handyman): details and photo are saved on the server, and the right people see them."""
import shutil
import tempfile
from io import BytesIO
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import HandymanProfile
from accounts.photos import SIDE
from accounts.validators import normalise_phone
from bookings.handymen import handyman_choices
from payments.subscriptions import HandymanSubscription
from services.models import ServiceArea, ServiceCategory
from django.utils import timezone

User = get_user_model()
URL = 'dashboard:handyman_profile'


def picture(size=(900, 600), kind='JPEG', name='me.jpg', colour='red', exif=None):
    out = BytesIO()
    Image.new('RGB', size, colour).save(out, kind, **({'exif': exif} if exif else {}))
    return SimpleUploadedFile(name, out.getvalue(), content_type='image/jpeg')


class ProfileBase(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        setting = override_settings(MEDIA_ROOT=self.media)
        setting.enable()
        self.addCleanup(setting.disable)
        make = User.objects.create_user
        self.admin = make('admin1', password='x', role='admin', is_staff=True)
        self.customer = make('cust1', password='x', role='customer')
        self.handyman = make('hand1', email='h@example.com', password='x', role='handyman', first_name='Marcus',
                             last_name='Reed', phone='5 731 1145')
        self.other = make('hand2', password='x', role='handyman')
        self.profile = HandymanProfile.objects.create(user=self.handyman, status=HandymanProfile.STATUS_ACTIVE)
        self.moka, _ = ServiceArea.objects.get_or_create(name='Moka')
        self.flacq, _ = ServiceArea.objects.get_or_create(name='Flacq')
        self.plumbing, _ = ServiceCategory.objects.get_or_create(name='Plumbing')
        self.profile.service_areas.set([self.moka])
        self.profile.categories.set([self.plumbing])
        HandymanSubscription.objects.create(handyman=self.handyman, expires_on=timezone.localdate())
        self.client.force_login(self.handyman)

    def data(self, **changes):
        return {'first_name': 'Marc', 'last_name': 'Reed-Low', 'phone': '59998888', 'availability': 'weekends',
                'years_experience': '12', 'bio': 'I fix leaks.', 'service_areas': [self.flacq.pk], **changes}

    def save(self, **changes):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse(URL), self.data(**changes))
        self.handyman.refresh_from_db()
        self.profile = HandymanProfile.objects.get(pk=self.profile.pk)
        return response

    def files(self):
        return [p for p in Path(self.media).rglob('*') if p.is_file()]


class SaveDetailsTests(ProfileBase):
    def test_every_field_is_saved_and_shown_again(self):
        self.assertRedirects(self.save(), reverse(URL))
        h, p = self.handyman, self.profile
        self.assertEqual((h.first_name, h.last_name, h.phone), ('Marc', 'Reed-Low', '59998888'))
        self.assertEqual((p.availability, p.years_experience, p.bio), ('weekends', 12, 'I fix leaks.'))
        self.assertEqual(list(p.service_areas.all()), [self.flacq])
        page = self.client.get(reverse(URL))
        self.assertContains(page, 'value="Marc"')
        self.assertContains(page, '<option value="weekends" selected>')
        self.assertEqual(page.context['chosen_regions'], [str(self.flacq.pk)])

    def test_optional_fields_can_be_empty(self):
        self.save(years_experience='', bio='')
        self.assertEqual((self.profile.years_experience, self.profile.bio), (None, ''))

    def test_phone_is_saved_as_eight_digits(self):
        for typed in ('5 999 8888', '+230 5999-8888', '00230 59998888', '(5999) 8888'):
            with self.subTest(typed=typed):
                self.assertEqual(normalise_phone(typed), '59998888')
        self.save(phone='+230 5 999 8888')
        self.assertEqual(self.handyman.phone, '59998888')
        self.assertContains(self.client.get(reverse(URL)), 'value="59998888"')

    def test_wrong_values_are_refused_next_to_their_field_and_nothing_is_saved(self):
        for field, value in (('first_name', ''), ('first_name', 'R2D2'), ('last_name', ' '), ('phone', '123'),
                             ('phone', 'abcdefgh'), ('availability', 'never'), ('years_experience', '-1'),
                             ('years_experience', '61'), ('years_experience', 'ten'), ('bio', 'x' * 401),
                             ('service_areas', []), ('service_areas', ['999999']), ('service_areas', ['abc'])):
            with self.subTest(field=field, value=value):
                response = self.save(**{field: value})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['form'].errors[field])
                self.assertContains(response, f'id="e-{field}"')
                self.assertEqual((self.handyman.first_name, self.profile.bio), ('Marcus', ''))
                self.assertEqual(list(self.profile.service_areas.all()), [self.moka])

    def test_a_line_break_counts_as_one_character(self):
        self.save(bio='\r\n'.join(['x' * 79] * 5))                  # 399 characters with the 4 line breaks
        self.assertEqual(len(self.profile.bio), 399)

    def test_fixed_details_cannot_be_changed_by_posting_them(self):
        self.save(username='boss', email='new@example.com', status='REJECTED', role='admin', categories=[])
        self.assertEqual((self.handyman.username, self.handyman.email, self.handyman.role), ('hand1', 'h@example.com', 'handyman'))
        self.assertEqual(self.profile.status, HandymanProfile.STATUS_ACTIVE)
        self.assertEqual(list(self.profile.categories.all()), [self.plumbing])

    def test_a_decision_taken_by_the_admin_meanwhile_is_not_undone(self):
        from .profile_form import HandymanProfileForm
        form = HandymanProfileForm(self.data(), instance=HandymanProfile.objects.get(pk=self.profile.pk))
        self.assertTrue(form.is_valid())
        HandymanProfile.objects.filter(pk=self.profile.pk).update(status=HandymanProfile.STATUS_REJECTED)
        form.save()
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.status, self.profile.bio), (HandymanProfile.STATUS_REJECTED, 'I fix leaks.'))

    def test_a_region_that_was_switched_off_is_kept_but_not_offered_to_others(self):
        ServiceArea.objects.filter(pk=self.moka.pk).update(is_active=False)
        self.assertContains(self.client.get(reverse(URL)), '> Moka</label>')
        self.save(service_areas=[self.moka.pk, self.flacq.pk])
        self.assertEqual(self.profile.service_areas.count(), 2)
        HandymanProfile.objects.create(user=self.other)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse(URL)), '> Moka</label>')

    def test_other_roles_and_visitors_cannot_use_the_page(self):
        for user in (self.customer, self.admin):
            self.client.force_login(user)
            self.assertEqual(self.client.post(reverse(URL), self.data()).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(reverse(URL), self.data()).status_code, 302)
        self.handyman.refresh_from_db()
        self.assertEqual(self.handyman.first_name, 'Marcus')

    def test_an_account_without_a_handyman_profile_gets_a_message(self):
        self.client.force_login(self.other)
        self.assertContains(self.client.get(reverse(URL)), 'not set up yet')
        self.assertContains(self.client.post(reverse(URL), self.data(), follow=True), 'not set up yet')

    def test_text_is_shown_as_text(self):
        self.save(bio='<script>alert(1)</script>')
        self.assertNotContains(self.client.get(reverse(URL)), '<script>alert(1)')

    def test_the_tab_is_in_the_address(self):
        self.assertEqual(self.client.get(reverse(URL), {'tab': 'history'}).context['tab'], 'history')
        self.assertEqual(self.client.get(reverse(URL), {'tab': 'nonsense'}).context['tab'], 'profile')


class PhotoTests(ProfileBase):
    def test_photo_is_turned_into_a_small_square_under_a_random_name(self):
        self.save(new_photo=picture())
        self.assertRegex(self.profile.photo.name, r'^handyman_photos/\d{4}/\d{2}/[0-9a-f]{32}\.jpg$')
        with Image.open(self.profile.photo) as image:
            self.assertEqual((image.format, image.size), ('JPEG', (SIDE, SIDE)))

    def test_a_phone_photo_is_turned_upright_and_loses_its_hidden_details(self):
        exif = Image.Exif()
        exif[0x0112] = 6                                     # "turn right to view"
        exif[0x010E] = 'secret place'
        upload = BytesIO()
        source = Image.new('RGB', (400, 400), 'blue')
        source.paste('red', (0, 0, 200, 400))                # red on the left: on top once it is upright
        source.save(upload, 'JPEG', exif=exif)
        self.save(new_photo=SimpleUploadedFile('p.jpg', upload.getvalue()))
        with Image.open(self.profile.photo) as image:
            self.assertFalse(dict(image.getexif()))
            self.assertGreater(image.getpixel((256, 60))[0], 200)
            self.assertGreater(image.getpixel((256, 450))[2], 200)

    def test_files_that_are_not_photos_are_refused(self):
        svg = SimpleUploadedFile('x.jpg', b'<svg onload="alert(1)"/>', content_type='image/jpeg')
        for upload in (svg, SimpleUploadedFile('x.png', b''), picture(kind='GIF', name='x.jpg'),
                       SimpleUploadedFile('x.jpg', picture().read()[:200])):
            with self.subTest(name=upload.name):
                response = self.save(new_photo=upload)
                self.assertTrue(response.context['form'].errors['new_photo'])
        self.assertEqual(self.files(), [])
        self.assertEqual(self.handyman.first_name, 'Marcus')

    def test_limits(self):
        big = SimpleUploadedFile('x.jpg', picture().read() + b'0' * (2 * 1024 * 1024))
        self.assertIn('larger than 2 MB', str(self.save(new_photo=big).context['form'].errors))
        wide = picture(size=(10001, 1), kind='PNG')
        self.assertIn('10,000 pixels', str(self.save(new_photo=wide).context['form'].errors))

    def test_a_new_photo_replaces_the_old_file_and_removing_deletes_it(self):
        self.save(new_photo=picture())
        first = self.profile.photo_url
        self.save(new_photo=picture(colour='blue'))
        self.assertNotEqual(self.profile.photo_url, first)
        self.assertEqual(len(self.files()), 1)
        self.save()                                          # saving other details keeps the photo
        self.assertEqual(len(self.files()), 1)
        self.save(remove_photo='on')
        self.assertEqual((self.profile.photo.name, self.profile.photo_url, self.files()), ('', '', []))

    def test_nothing_changes_when_the_disk_refuses_the_photo(self):
        self.save(new_photo=picture())
        before = self.profile.photo.name
        with mock.patch('django.core.files.storage.FileSystemStorage._save', side_effect=OSError), \
                self.assertLogs('dashboard.views', 'ERROR'):
            response = self.save(first_name='Zed', new_photo=picture())
        self.assertContains(response, 'could not be stored')
        self.assertEqual((self.handyman.first_name, self.profile.photo.name), ('Marc', before))

    def test_a_failed_save_leaves_no_file_behind(self):
        with mock.patch.object(HandymanProfile, 'save', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.save(new_photo=picture())
        self.assertEqual(self.files(), [])
        self.handyman.refresh_from_db()
        self.assertEqual(self.handyman.first_name, 'Marcus')

    def test_who_may_open_the_photo(self):
        self.save(new_photo=picture())
        url = reverse('dashboard:handyman_photo', args=[self.handyman.pk])

        def status(user):
            self.client.force_login(user)
            response = self.client.get(url)
            if response.status_code == 200:
                self.assertEqual((response['Content-Type'], response['X-Content-Type-Options']), ('image/jpeg', 'nosniff'))
                b''.join(response.streaming_content)
            return response.status_code
        people = (self.handyman, self.admin, self.customer, self.other)
        self.assertEqual([status(u) for u in people], [200, 200, 200, 200])
        HandymanProfile.objects.filter(pk=self.profile.pk).update(status=HandymanProfile.STATUS_PENDING)
        self.assertEqual([status(u) for u in people], [200, 200, 404, 404])
        HandymanProfile.objects.filter(pk=self.profile.pk).update(status=HandymanProfile.STATUS_ACTIVE)
        User.objects.filter(pk=self.handyman.pk).update(is_suspended=True)
        self.assertEqual(status(self.customer), 404)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_a_lost_file_is_a_404(self):
        self.save(new_photo=picture())
        self.files()[0].unlink()
        self.assertEqual(self.client.get(self.profile.photo_url).status_code, 404)


class WhoSeesItTests(ProfileBase):
    def test_customers_are_offered_the_new_regions_details_and_photo(self):
        self.save(new_photo=picture())
        choice, = [c for c in handyman_choices() if c['user'] == self.handyman]
        self.assertEqual((choice['regions'], choice['availability'], choice['experience'], choice['photo']),
                         (['Flacq'], 'Weekends', 12, self.profile.photo_url))
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_portal:new_request'))
        self.assertContains(page, 'Usually works: weekends · 12 years of experience')
        self.assertContains(page, self.profile.photo_url)

    def test_the_admin_sees_them(self):
        self.save(new_photo=picture())
        self.client.force_login(self.admin)
        page = self.client.get(reverse('accounts_admin:handyman_profile', args=[self.handyman.pk]))
        for text in ('Weekends', '12 years', 'I fix leaks.', 'Flacq', self.profile.photo_url):
            self.assertContains(page, text)

    def test_every_handyman_page_shows_the_saved_name_and_photo(self):
        self.save(new_photo=picture())
        for name in ('dashboard:handyman_profile', 'dashboard:notifications', 'dashboard:report_customer',
                     'dashboard:assigned_jobs', 'helpdesk:list'):
            with self.subTest(name=name):
                page = self.client.get(reverse(name))
                self.assertContains(page, f'<img src="{self.profile.photo_url}"')
                self.assertNotContains(page, "':profile'")          # no copy in the browser any more

    def test_only_handymen_cost_the_photo_query(self):
        from django.test import RequestFactory
        from .context_processors import handyman_user
        request = RequestFactory().get('/')
        for user, queries in ((self.customer, 0), (self.admin, 0), (self.handyman, 1)):
            request.user = User.objects.get(pk=user.pk)
            with self.assertNumQueries(queries):
                handyman_user(request)
