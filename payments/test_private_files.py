"""Private uploads (proofs of payment, receipts, evidence) open only through a view that checks the person."""
import os
import shutil
import tempfile
from unittest import skipUnless

from django.apps import apps
from django.conf import settings
from django.db import models
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from archive.records import _materials
from bookings.models import ServiceRequest
from complaints.models import Complaint, ComplaintEvidence
from config.urls import PRIVATE_MEDIA_FOLDERS, public_media
from jobs.models import WorkEvidence

from .models import AdditionalMaterialEvidence, InvoicePayment, MaterialReceipt
from .payouts import HandymanPayout
from .test_payouts import PayoutBase, User, image

PUBLIC_FOLDERS = {'site', 'service_images'}       # the company logo and the pictures of the services
PRIVATE_FOLDERS = {
    'handyman_documents', 'handyman_photos', 'service_request_photos', 'visit_attempt_evidence', 'transfers', 'receipts',
    'job_evidence', 'complaint_evidence', 'additional_material_evidence'}


class PublicMediaTests(TestCase):
    """The /media/ address, which exists only while DEBUG is on."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        media = override_settings(MEDIA_ROOT=self.root)
        media.enable()
        self.addCleanup(media.disable)

    def put(self, *parts):
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as file:
            file.write(b'secret')
        return path

    def status(self, path, user=None):
        request = RequestFactory().get(settings.MEDIA_URL + path)
        request.user = user
        try:
            response = public_media(request, path)
        except Http404:
            return 404
        response.close()
        return response.status_code

    def test_private_folders_are_closed_for_everybody(self):
        users = [None] + [User.objects.create_user(role, password='x', role=role) for role in ('customer', 'handyman', 'admin')]
        for folder in sorted(PRIVATE_FOLDERS):
            self.put(folder, '2026', 'x.png')
            for user in users:
                with self.subTest(folder=folder, user=user):
                    self.assertEqual(self.status(f'{folder}/2026/x.png', user), 404)

    def test_other_spellings_of_a_private_folder_are_closed(self):
        self.put('transfers', 'x.png')
        for path in ('TRANSFERS/x.png', 'transfers./x.png', 'site/../transfers/x.png', 'transfers\\x.png', './/transfers/x.png',
                     'transfers::$INDEX_ALLOCATION/x.png'):
            with self.subTest(path):
                self.assertEqual(self.status(path), 404)

    @skipUnless(os.name == 'nt', 'Windows only')
    def test_the_short_windows_name_of_a_private_folder_is_closed(self):
        import ctypes
        long_name = os.path.dirname(self.put('complaint_evidence', 'x.png'))
        buffer = ctypes.create_unicode_buffer(500)
        ctypes.windll.kernel32.GetShortPathNameW(long_name, buffer, 500)
        short = os.path.basename(buffer.value)
        if short.lower() == 'complaint_evidence':
            self.skipTest('this disk makes no short names')
        self.assertEqual(self.status(f'{short}/x.png'), 404)

    def test_the_logo_and_the_service_pictures_stay_public(self):
        for folder in sorted(PUBLIC_FOLDERS):
            self.put(folder, 'x.png')
            with self.subTest(folder):
                self.assertEqual(self.status(f'{folder}/x.png'), 200)

    def test_every_upload_folder_is_either_private_or_meant_to_be_public(self):
        """A new upload field fails here until somebody decides who may open its files."""
        folders = {field.upload_to.split('/')[0]: str(field) for model in apps.get_models()
                   for field in model._meta.get_fields() if isinstance(field, models.FileField)}
        self.assertEqual(PRIVATE_MEDIA_FOLDERS & PUBLIC_FOLDERS, set())
        self.assertEqual({f: name for f, name in folders.items() if f not in PRIVATE_MEDIA_FOLDERS | PUBLIC_FOLDERS}, {})
        self.assertLessEqual(PRIVATE_FOLDERS, PRIVATE_MEDIA_FOLDERS)


class PrivateFileViewTests(PayoutBase):
    """Every private file: who may open it, and the pages that link to it."""

    def setUp(self):
        super().setUp()
        self.other_customer = User.objects.create_user('cust2', password='x', role='customer')
        self.job = self.make_job()
        self.sr = self.job.service_request
        self.receipt = MaterialReceipt.objects.get()
        self.payout = HandymanPayout.record(self.admin, self.job, labour_amount=5000, materials_amount=850,
                                            date_paid=timezone.localdate(), method='bank_transfer')
        self.payout.confirm(self.handyman, image())

    def opens(self, url, *allowed):
        """Only the people in `allowed` get the file; the others get a 404, and a visitor goes to the login page."""
        people = [self.admin, self.customer, self.handyman, self.other_customer, self.other_handyman]
        for person in people:
            self.client.force_login(person)
            response = self.client.get(url)
            with self.subTest(url=url, person=person.username):
                self.assertEqual(response.status_code, 200 if person in allowed else 404)
                if person in allowed:
                    self.assertTrue(b''.join(response.streaming_content))
                    self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
                    self.assertEqual(response['Cache-Control'], 'private, no-store')
            response.close()
        self.client.logout()
        self.assertRedirects(self.client.get(url), f"{reverse(settings.LOGIN_URL)}?next={url}", fetch_redirect_response=False)

    def gone(self, url, file, person):
        """The record is there but its file is not: a 404, not an error page."""
        file.storage.delete(file.name)
        self.client.force_login(person)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_a_shop_receipt_opens_for_the_administrator_and_the_handyman_who_sent_it(self):
        url = reverse('payments:material_receipt_image', args=[self.receipt.pk])
        self.opens(url, self.admin, self.handyman)
        self.gone(url, self.receipt.image, self.admin)

    def test_a_payout_proof_opens_for_the_administrator_and_the_handyman_who_was_paid(self):
        url = reverse('payments:payout_proof', args=[self.payout.pk])
        self.opens(url, self.admin, self.handyman)
        self.gone(url, self.payout.proof_image, self.admin)

    def test_a_payout_without_a_proof_is_a_404(self):
        HandymanPayout.objects.update(proof_image='')
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse('payments:payout_proof', args=[self.payout.pk])).status_code, 404)

    def test_a_proof_of_transfer(self):
        payment = InvoicePayment.objects.first()
        payment.proof.save('proof.png', image())
        url = reverse('payments:transfer_proof', args=[payment.pk])
        for person, status in ((self.admin, 200), (self.customer, 200), (self.other_customer, 403), (self.handyman, 403)):
            self.client.force_login(person)
            response = self.client.get(url)
            with self.subTest(person=person.username):
                self.assertEqual(response.status_code, status)
                if status == 200:
                    self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
                    self.assertEqual(response['Cache-Control'], 'private, no-store')
            response.close()
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        self.gone(url, payment.proof, self.admin)

    def test_a_work_photo(self):
        User.objects.filter(pk=self.admin.pk).update(is_staff=True)
        photo = WorkEvidence.objects.create(job=self.job, uploaded_by=self.handyman, image=image())
        url = reverse('jobs:evidence_file', args=[photo.pk])
        self.opens(url, self.admin, self.customer, self.handyman)
        self.gone(url, photo.image, self.admin)

    def test_a_complaint_file(self):
        User.objects.filter(pk=self.admin.pk).update(is_staff=True)
        complaint = Complaint.objects.create(submitted_by=self.customer, against=self.handyman, job=self.job,
                                             subject='Leak', description='Still leaking')
        evidence = ComplaintEvidence.objects.create(complaint=complaint, uploaded_by=self.customer, file=image())
        url = reverse('complaints:evidence_file', args=[evidence.pk])
        self.opens(url, self.admin, self.customer)
        self.gone(url, evidence.file, self.admin)

    def test_a_photo_of_additional_materials(self):
        photo = AdditionalMaterialEvidence.objects.create(quotation=self.receipt.purchase_request.quotation,
                                                          uploaded_by=self.handyman, image=image())
        url = reverse('payments:additional_material_evidence', args=[photo.pk])
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.other_handyman)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.admin)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        response.close()

    # ---- the pages
    def shows(self, page, link, person):
        self.client.force_login(person)
        response = self.client.get(page)
        self.assertContains(response, f'"{link}"')
        self.assertNotContains(response, settings.MEDIA_URL + 'receipts')

    def test_the_admin_pages_link_to_the_checked_address(self):
        User.objects.filter(pk=self.admin.pk).update(is_staff=True)
        link = reverse('payments:material_receipt_image', args=[self.receipt.pk])
        self.shows(reverse('accounts_admin:payment_status', args=[self.sr.pk]), link, self.admin)
        MaterialReceipt.objects.update(status=MaterialReceipt.SUBMITTED)
        self.shows(reverse('payments:admin_materials'), link, self.admin)
        ServiceRequest.objects.update(status=ServiceRequest.STATUS_CANCELLED)
        self.shows(reverse('bookings:admin_request_detail', args=[self.sr.pk]), link, self.admin)

    def test_the_archive_links_to_the_checked_address(self):
        purchase = self.receipt.purchase_request
        files = [line.get('file') for line in _materials(purchase, 'admin')]
        self.assertIn(reverse('payments:material_receipt_image', args=[self.receipt.pk]), files)
        self.assertFalse(any(line.get('file') for line in _materials(purchase, 'handyman')))

    def test_the_payout_page_links_to_the_checked_address(self):
        page = reverse('payments:payout_detail', args=[self.payout.pk])
        link = reverse('payments:payout_proof', args=[self.payout.pk])
        for person in (self.admin, self.handyman):
            self.shows(page, link, person)
