"""The BRN document: asked for at registration, needed before approval, and uploaded later by a handyman
who registered before it was asked for."""
import io
import os
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.admin.sites import site
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, transaction
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from accounts import auth_messages as M
from accounts.admin import HandymanProfileAdmin
from accounts.models import HandymanProfile, ProviderDocument, User
from accounts.views import _save_missing
from notifications.models import Notification

MEDIA = tempfile.mkdtemp()
ID, BRN, CERTIFICATE = ProviderDocument.KIND_ID, ProviderDocument.KIND_BRN, ProviderDocument.KIND_CERTIFICATE


def picture(name='brn.png', kind='PNG'):
    buffer = io.BytesIO()
    Image.new('RGB', (20, 20), 'white').save(buffer, kind)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=f'image/{kind.lower()}')


@override_settings(MEDIA_ROOT=MEDIA)
class Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.admin = User.objects.create_user('boss', 'boss@example.com', 'x', role='admin', is_staff=True)
        self.handyman = User.objects.create_user('han', 'han@example.com', 'x', role='handyman',
                                                 first_name='Amir', last_name='Patel')
        self.profile = HandymanProfile.objects.create(user=self.handyman)
        self.status_url = reverse('accounts:provider_status')
        self.verify_url = reverse('accounts_admin:handyman_verify', args=[self.handyman.pk])
        self.decide_url = reverse('accounts_admin:handyman_decide', args=[self.handyman.pk])

    def add(self, *kinds):
        if BRN in kinds:
            HandymanProfile.objects.filter(pk=self.profile.pk).update(brn_number='C07012345')
        for kind in kinds:
            ProviderDocument.objects.create(profile=self.profile, kind=kind, file=picture(), original_name=f'{kind}.png')

    def status(self):
        self.profile.refresh_from_db()
        return self.profile.status


class ApprovalTests(Base):
    def decide(self, decision, notes=''):
        self.client.force_login(self.admin)
        return self.client.post(self.decide_url, {'decision': decision, 'notes': notes})

    def test_approve_is_refused_until_both_documents_are_there(self):
        for kinds, missing in ((), 'ID card photo, BRN document, BRN number'), ((ID, CERTIFICATE), 'BRN document, BRN number'):
            self.add(*kinds)
            response = self.decide('approve')
            self.assertEqual(response.context['applicant']['error'], f'Cannot approve yet. Missing: {missing}.')
            self.assertEqual(self.status(), HandymanProfile.STATUS_PENDING)
        self.add(BRN)
        self.assertRedirects(self.decide('approve'), self.verify_url)
        self.assertEqual(self.status(), HandymanProfile.STATUS_ACTIVE)

    def test_missing_id_alone_also_blocks(self):
        self.add(BRN, CERTIFICATE)
        self.assertIn('Missing: ID card photo.', self.decide('approve').context['applicant']['error'])

    def test_missing_number_alone_also_blocks(self):
        self.add(ID, BRN)
        HandymanProfile.objects.update(brn_number='')
        self.assertIn('Missing: BRN number.', self.decide('approve').context['applicant']['error'])

    def test_reject_works_without_the_documents(self):
        self.decide('reject', 'No BRN')
        self.assertEqual(self.status(), HandymanProfile.STATUS_REJECTED)

    def test_page_shows_the_checklist_and_disables_approve(self):
        self.add(ID)
        self.client.force_login(self.admin)
        page = self.client.get(self.verify_url)
        self.assertEqual([r['ok'] for r in page.context['applicant']['required']], [True, False, False])
        self.assertContains(page, 'value="approve" disabled')
        self.add(BRN)
        self.assertNotContains(self.client.get(self.verify_url), 'value="approve" disabled')

    def test_documents_are_listed_id_then_brn_then_certificates(self):
        self.add(CERTIFICATE, BRN, ID)
        self.client.force_login(self.admin)
        titles = [d['title'] for d in self.client.get(self.verify_url).context['applicant']['documents']]
        self.assertEqual(titles, ['ID card photo', 'BRN document: C07012345', 'Certificate 1'])

    def test_django_admin_action_follows_the_same_rule(self):
        ready = HandymanProfile.objects.create(brn_number='C0701', user=User.objects.create_user('r', 'r@example.com', 'x', role='handyman'))
        for kind in (ID, BRN):
            ProviderDocument.objects.create(profile=ready, kind=kind, file=picture(), original_name='a.png')
        with patch.object(HandymanProfileAdmin, 'message_user') as message:
            HandymanProfileAdmin(HandymanProfile, site).approve_selected(
                RequestFactory().post('/'), HandymanProfile.objects.all())
        ready.refresh_from_db()
        self.assertEqual((ready.status, self.status()), (HandymanProfile.STATUS_ACTIVE, HandymanProfile.STATUS_PENDING))
        self.assertIn('1 not approved', message.call_args[0][1])


class LaterUploadTests(Base):
    def setUp(self):
        super().setUp()
        self.add(ID, CERTIFICATE)
        self.client.force_login(self.handyman)

    def test_upload_then_approve(self):
        self.assertContains(self.client.get(self.status_url), 'name="brn"')
        response = self.client.post(self.status_url, {'brn': picture('my brn.jpg', 'JPEG'), 'brn_number': 'c07012345'}, follow=True)
        self.assertContains(response, 'we received it')
        self.assertNotContains(response, 'name="brn"')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.brn_number, 'C07012345')
        document = self.profile.documents.get(kind=BRN)
        self.assertEqual(document.original_name, 'my brn.jpg')
        self.assertNotIn('my', document.file.name)                        # stored under a random name
        self.assertNotContains(self.client.get(self.status_url), 'we received it')   # shown once
        self.client.force_login(self.admin)
        self.client.post(self.decide_url, {'decision': 'approve'})
        self.assertEqual(self.status(), HandymanProfile.STATUS_ACTIVE)

    def test_admins_are_told_with_a_link_to_the_registration(self):
        self.client.post(self.status_url, {'brn': picture(), 'brn_number': 'C07012345'})
        note = Notification.objects.get()
        self.assertEqual((note.recipient, note.url), (self.admin, self.verify_url))
        self.assertIn('Amir Patel added: BRN document, BRN number', note.message)

    def test_bad_or_missing_file_is_refused(self):
        big = SimpleUploadedFile('big.png', b'x' * (M.DOC_MAX_MB * 1024 * 1024 + 1), content_type='image/png')
        for data, text in (({}, M.DOC_ERRORS['brn']), ({'brn': picture(), 'brn_number': '!'}, M.DOC_ERRORS['brn_number']),
                           ({'brn': big}, M.FILE_SIZE_ERROR),
                           ({'brn': SimpleUploadedFile('b.png', b'no')}, M.FILE_TYPE_ERROR)):
            self.assertContains(self.client.post(self.status_url, data), text)
        self.assertFalse(self.profile.documents.filter(kind=BRN).exists() or Notification.objects.exists())

    def test_sent_twice_is_saved_once(self):
        for _ in range(2):
            self.client.post(self.status_url, {'brn': picture(), 'brn_number': 'C07012345'})
        self.assertEqual(self.profile.documents.filter(kind=BRN).count(), 1)
        self.assertEqual(Notification.objects.count(), 1)

    def test_only_while_pending(self):
        for status in (HandymanProfile.STATUS_ACTIVE, HandymanProfile.STATUS_REJECTED):
            HandymanProfile.objects.update(status=status)
            self.assertNotContains(self.client.get(self.status_url), 'name="brn"')
            self.client.post(self.status_url, {'brn': picture(), 'brn_number': 'C07012345'})
        self.assertFalse(self.profile.documents.filter(kind=BRN).exists())

    def test_other_people_cannot_upload(self):
        self.client.force_login(User.objects.create_user('cus', 'cus@example.com', 'x', role='customer'))
        self.assertNotEqual(self.client.post(self.status_url, {'brn': picture(), 'brn_number': 'C07012345'}).status_code, 200)
        self.client.logout()
        self.client.post(self.status_url, {'brn': picture(), 'brn_number': 'C07012345'})
        self.assertFalse(self.profile.documents.filter(kind=BRN).exists())

    def test_failed_save_keeps_nothing(self):
        with patch('accounts.views._store_document', side_effect=OSError), self.assertLogs('accounts.views', 'ERROR'):
            self.assertContains(self.client.post(self.status_url, {'brn': picture(), 'brn_number': 'C07012345'}), M.FILE_UPLOAD_FAILED)
        self.assertFalse(Notification.objects.exists())


class DjangoAdminEditTests(Base):
    """Changing the status of one profile by hand in Django admin."""

    def setUp(self):
        super().setUp()
        self.root = User.objects.create_superuser('root', 'root@example.com', 'x')
        self.client.force_login(self.root)

    def edit(self, **changes):
        self.profile.refresh_from_db()
        data = {'user': self.handyman.pk, 'status': self.profile.status, 'brn_number': self.profile.brn_number,
                'rejection_reason': '', 'decided_at_0': '', 'decided_at_1': '', 'decision_notes': '', 'bio': '',
                'availability': self.profile.availability}
        data.update(changes)
        return self.client.post(reverse('admin:accounts_handymanprofile_change', args=[self.profile.pk]), data)

    def test_active_is_refused_while_something_is_missing(self):
        for before in (HandymanProfile.STATUS_PENDING, HandymanProfile.STATUS_REJECTED):
            HandymanProfile.objects.update(status=before)
            response = self.edit(status='ACTIVE')
            self.assertContains(response, 'Cannot approve yet. Missing: ID card photo, BRN document, BRN number.')
            self.assertEqual(self.status(), before)

    def test_typing_only_the_number_is_not_enough(self):
        self.add(ID)
        self.assertContains(self.edit(status='ACTIVE', brn_number='C07012345'), 'Missing: BRN document.')
        self.assertEqual(self.status(), HandymanProfile.STATUS_PENDING)

    def test_active_is_accepted_when_everything_is_there(self):
        self.add(ID, BRN)
        self.assertEqual(self.edit(status='ACTIVE').status_code, 302)
        self.assertEqual(self.status(), HandymanProfile.STATUS_ACTIVE)

    def test_removing_the_number_while_approving_is_refused(self):
        self.add(ID, BRN)
        self.assertContains(self.edit(status='ACTIVE', brn_number=''), 'Missing: BRN number.')

    def test_handyman_approved_before_the_brn_can_still_be_edited(self):
        HandymanProfile.objects.update(status='ACTIVE')
        self.assertEqual(self.edit(bio='Plumber').status_code, 302)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.bio, self.profile.status), ('Plumber', 'ACTIVE'))

    def test_other_changes_are_still_possible(self):
        self.assertEqual(self.edit(bio='New').status_code, 302)
        self.assertEqual(self.edit(status='REJECTED').status_code, 302)

    def test_new_profile_cannot_start_active(self):
        other = User.objects.create_user('o', 'o@example.com', 'x', role='handyman')
        data = {'user': other.pk, 'status': 'ACTIVE', 'brn_number': 'C07012345'}
        self.assertContains(self.client.post(reverse('admin:accounts_handymanprofile_add'), data), 'Cannot approve yet')
        self.assertFalse(HandymanProfile.objects.filter(user=other).exists())


class SameMomentTests(Base):
    """Two uploads that both saw the BRN as missing before either was saved."""

    def send(self):
        return _save_missing(self.profile, {BRN: picture()}, 'C07012345')

    def test_second_one_saves_and_sends_nothing(self):
        self.add(ID)
        stale = HandymanProfile.objects.get(pk=self.profile.pk)
        self.assertTrue(self.send())
        self.profile = stale
        self.assertTrue(self.send())
        self.assertEqual((self.profile.documents.filter(kind=BRN).count(), Notification.objects.count()), (1, 1))

    def test_upload_after_a_decision_is_ignored(self):
        HandymanProfile.objects.filter(pk=self.profile.pk).update(status=HandymanProfile.STATUS_REJECTED)
        self.assertTrue(self.send())
        self.assertFalse(self.profile.documents.exists() or Notification.objects.exists())

    def test_database_refuses_a_second_id_or_brn_but_not_certificates(self):
        self.add(ID, BRN, CERTIFICATE, CERTIFICATE)
        for kind in (ID, BRN):
            with self.assertRaises(IntegrityError), transaction.atomic():
                self.add(kind)


class FileCleanUpTests(Base):
    """After a failed save, no document stays on disk and nothing stays in the database."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.handyman)
        self.data = {'id_photo': picture(), 'brn': picture(), 'brn_number': 'C07012345'}

    def files(self):
        return sorted(os.path.join(folder, name) for folder, _, names in os.walk(MEDIA) for name in names)

    def assert_nothing_kept(self, before):
        self.assertEqual(self.files(), before)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.documents.exists() or Notification.objects.exists() or self.profile.brn_number)

    def test_file_written_but_record_refused(self):
        before, real, calls = self.files(), ProviderDocument._do_insert, []

        def second_fails(document, *args, **kwargs):
            calls.append(document)
            if len(calls) == 2:
                raise DatabaseError('refused')
            return real(document, *args, **kwargs)

        with patch.object(ProviderDocument, '_do_insert', second_fails), self.assertLogs('accounts.views', 'ERROR'):
            self.assertContains(self.client.post(self.status_url, self.data), M.FILE_UPLOAD_FAILED)
        self.assertEqual(len(calls), 2)
        self.assert_nothing_kept(before)

    def test_disk_full_halfway_through_a_file(self):
        before = self.files()

        def half(storage, name, content):
            path = storage.path(name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as f:
                f.write(b'half')
            raise OSError('No space left on device')

        with patch.object(FileSystemStorage, '_save', half), self.assertLogs('accounts.views', 'ERROR'):
            self.assertContains(self.client.post(self.status_url, self.data), M.FILE_UPLOAD_FAILED)
        self.assert_nothing_kept(before)

    def test_failure_after_the_files_are_saved(self):
        before = self.files()
        with patch('accounts.views.notify_admins', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.client.post(self.status_url, self.data)
        self.assert_nothing_kept(before)

    def test_can_be_sent_again_after_a_failure(self):
        with patch('accounts.views.notify_admins', side_effect=DatabaseError), self.assertLogs('accounts.views', 'ERROR'):
            self.client.post(self.status_url, self.data)
        self.client.post(self.status_url, {'id_photo': picture(), 'brn': picture(), 'brn_number': 'C07012345'})
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.missing_requirements(), [])
