import io
import os
import shutil
import tempfile
from datetime import date, timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts.models import HandymanProfile, User
from payments.subscriptions import HandymanSubscription
from services.models import ServiceArea, ServiceCategory

from . import attachments
from .models import ServiceRequest, ServiceRequestAssignment, ServiceRequestAttachment

TEMP_MEDIA = tempfile.mkdtemp()
PASSWORD = 'Str0ngPass!word'


def png(name='photo.png', size=(12, 12)):
    buffer = io.BytesIO()
    Image.new('RGB', size, 'white').save(buffer, 'PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


def a_weekday():
    """A working day at least three days ahead: a handyman who works weekdays cannot be asked for a weekend."""
    day = date.today() + timedelta(days=3)
    while day.weekday() > 4:
        day += timedelta(days=1)
    return day


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class RequestPhotoTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def setUp(self):
        make = lambda name, role, **kw: User.objects.create_user(
            username=name, email=name + '@example.com', password=PASSWORD, role=role, **kw)
        self.customer = make('pc1', 'customer')
        self.other = make('pc2', 'customer')
        self.admin = make('pa1', 'admin', is_staff=True)
        self.handyman = make('ph1', 'handyman')
        self.stranger = make('ph2', 'handyman')
        profile = HandymanProfile.objects.create(user=self.handyman, status=HandymanProfile.STATUS_ACTIVE)
        profile.categories.add(ServiceCategory.objects.get_or_create(name='Plumbing')[0])
        profile.service_areas.add(ServiceArea.objects.get_or_create(name='Moka')[0])
        HandymanSubscription.objects.create(handyman=self.handyman, expires_on=date.today() + timedelta(days=30))
        self.client.force_login(self.customer)

    def submit(self, files):
        data = {'service_category': 'Plumbing', 'region': 'Moka', 'handyman': str(self.handyman.pk), 'title': 'Leaking tap',
                'problem_description': 'The kitchen tap leaks.', 'service_address': '1 Rue Royale',
                'contact_name': 'Pat Customer', 'contact_phone': '57123456',
                'preferred_date': a_weekday().isoformat(),
                'preferred_slot': 'morning', 'access_notes': '', 'materials_provider': 'customer',
                'attachments': files}
        return self.client.post(reverse('customer_portal:new_request'), data)

    def make_request_with_photo(self):
        sr = ServiceRequest.objects.create(customer=self.customer, service_category='Plumbing',
                                           problem_description='Leak')
        photo = ServiceRequestAttachment.objects.create(service_request=sr, image=png(), original_name='leak.png')
        return sr, photo

    def open_photo(self, user, photo):
        self.client.force_login(user)
        return self.client.get(reverse('bookings:attachment_file', args=[photo.pk]))

    # ---- saving
    def test_photos_are_saved_with_the_request(self):
        r = self.submit([png('a.png'), png('b.png')])
        sr = ServiceRequest.objects.get(customer=self.customer)
        self.assertRedirects(r, reverse('customer_portal:request_submitted', args=[sr.pk]) + '?sent=1',
                             fetch_redirect_response=False)
        photos = list(sr.attachments.all())
        self.assertEqual(len(photos), 2)
        self.assertEqual(sorted(p.original_name for p in photos), ['a.png', 'b.png'])
        self.assertTrue(all(os.path.basename(p.image.name) not in ('a.png', 'b.png') for p in photos))

    def test_a_request_without_photos_still_works(self):
        self.assertEqual(self.submit([]).status_code, 302)
        self.assertEqual(ServiceRequestAttachment.objects.count(), 0)

    def test_a_fake_image_is_refused_and_nothing_is_saved(self):
        r = self.submit([SimpleUploadedFile('leak.png', b'this is not an image', content_type='image/png')])
        self.assertEqual(r.status_code, 200)
        self.assertIn('attachments', r.context['errors'])
        self.assertFalse(ServiceRequest.objects.exists())

    def test_a_pdf_is_refused(self):
        r = self.submit([SimpleUploadedFile('quote.pdf', b'%PDF-1.4 fake', content_type='application/pdf')])
        self.assertIn('attachments', r.context['errors'])
        self.assertFalse(ServiceRequest.objects.exists())

    def test_too_many_photos_are_refused(self):
        r = self.submit([png('p%d.png' % i) for i in range(attachments.MAX_PHOTOS + 1)])
        self.assertIn('attachments', r.context['errors'])
        self.assertFalse(ServiceRequest.objects.exists())

    def test_an_oversized_photo_is_refused(self):
        big = SimpleUploadedFile('big.png', b'0' * (attachments.MAX_MB * 1024 * 1024 + 1), content_type='image/png')
        r = self.submit([big])
        self.assertIn('attachments', r.context['errors'])
        self.assertFalse(ServiceRequest.objects.exists())

    # ---- retrieval
    def test_owner_admin_and_the_handyman_who_was_sent_the_request_can_open_a_photo(self):
        sr, photo = self.make_request_with_photo()
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman)
        for user in (self.customer, self.admin, self.handyman):
            r = self.open_photo(user, photo)
            self.assertEqual(r.status_code, 200, user.username)
            self.assertTrue(b''.join(r.streaming_content).startswith(b'\x89PNG'))
            self.assertEqual(r['Cache-Control'], 'private, no-store')

    def test_other_people_cannot_open_a_photo(self):
        sr, photo = self.make_request_with_photo()
        for user in (self.other, self.stranger):
            self.assertEqual(self.open_photo(user, photo).status_code, 404, user.username)
        self.client.logout()
        r = self.client.get(reverse('bookings:attachment_file', args=[photo.pk]))
        self.assertEqual(r.status_code, 302)

    def test_the_customer_page_shows_the_photos(self):
        sr, photo = self.make_request_with_photo()
        r = self.client.get(reverse('customer_portal:request_submitted', args=[sr.pk]))
        self.assertContains(r, reverse('bookings:attachment_file', args=[photo.pk]))

    def test_the_admin_page_shows_the_photos_or_none(self):
        sr, photo = self.make_request_with_photo()
        empty = ServiceRequest.objects.create(customer=self.customer, service_category='Plumbing')
        self.client.force_login(self.admin)
        r = self.client.get(reverse('bookings:admin_request_detail', args=[sr.pk]))
        self.assertContains(r, reverse('bookings:attachment_file', args=[photo.pk]))
        r = self.client.get(reverse('bookings:admin_request_detail', args=[empty.pk]))
        self.assertContains(r, 'No attachments')

    def test_the_photo_folder_is_not_served_publicly(self):
        from config.urls import public_media
        with self.assertRaises(Http404):
            public_media(RequestFactory().get('/media/x'), 'service_request_photos/2026/11/x.png')