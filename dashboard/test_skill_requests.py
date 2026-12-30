"""Skill requests end to end: the handyman asks on My profile, the administrator decides, the profile changes."""
import io
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from PIL import Image
from unittest.mock import patch

from accounts.models import HandymanProfile, ProviderDocument
from accounts.skill_requests import details
from bookings.models import HandymanProfileRequest as Request
from config.urls import public_media
from notifications.models import Notification
from services.models import ServiceCategory, Skill

User = get_user_model()
WHY = 'Five years of paid work and a licence.'


class SkillRequestTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.media = tempfile.mkdtemp()
        cls.settings_ = override_settings(MEDIA_ROOT=cls.media)
        cls.settings_.enable()
        cls.addClassCleanup(shutil.rmtree, cls.media, ignore_errors=True)
        cls.addClassCleanup(cls.settings_.disable)

    def setUp(self):
        make = User.objects.create_user
        self.admin = make('admin1', password='x', role='admin', is_staff=True)
        self.customer = make('cust1', password='x', role='customer')
        self.handyman = make('hand1', password='x', role='handyman', first_name='Mo', last_name='Reed')
        self.profile = HandymanProfile.objects.create(user=self.handyman, status=HandymanProfile.STATUS_ACTIVE)
        self.category = ServiceCategory.objects.create(name='Test solar')
        self.mine, self.new, self.off = [Skill.objects.create(name=n, category=self.category, is_active=a) for n, a in
                                         (('Test leaks', True), ('Test panels', True), ('Test old', False))]
        self.profile.skills.add(self.mine)
        self.client.force_login(self.handyman)
        self.url = reverse('dashboard:skill_request')

    def ask(self, **data):
        return self.client.post(self.url, {'skill': self.new.pk, 'reason': WHY, **data})

    def ask_custom(self, name='Test batteries', category='Test solar', **data):
        return self.ask(skill='custom', custom_skill=name, category=category, **data)

    def request_(self, action=Request.ACTION_ADD, current='', requested='', **more):
        return Request.objects.create(handyman=self.handyman, request_type=Request.TYPE_SKILL, action=action,
                                      current_value=current, requested_value=requested, reason=WHY, **more)

    def decide(self, r, decision='approve', **data):
        self.client.force_login(self.admin)
        page = self.client.post(reverse('accounts_admin:skill_request_detail', args=[r.pk]), {'decision': decision, **data})
        r.refresh_from_db()
        return page

    def names(self):
        return sorted(self.profile.skills.values_list('name', flat=True))

    # ------------------------------------------------------------ asking
    def test_a_request_is_saved_and_the_administrators_are_told(self):
        self.assertRedirects(self.ask(), reverse('dashboard:handyman_profile') + '?tab=skills')
        r = Request.objects.get()
        self.assertEqual((r.handyman, r.request_type, r.action, r.requested_value, r.reason, r.status),
                         (self.handyman, 'skill', 'add', 'Test panels', WHY, 'pending'))
        self.assertEqual(self.names(), ['Test leaks'])                     # not before the approval
        note = Notification.objects.get(recipient=self.admin)
        self.assertIn('Mo Reed asked to add the skill Test panels', note.message)
        self.assertEqual(note.url, reverse('accounts_admin:skill_request_detail', args=[r.pk]))
        page = self.client.get(reverse('dashboard:handyman_profile') + '?tab=skills')
        self.assertContains(page, 'Pending review')
        self.assertContains(page, 'Test panels (already yours or requested)')

    def test_wrong_requests_save_nothing_and_keep_what_was_typed(self):
        self.ask()
        cases = (
            ({'skill': ''}, 'Choose a skill or add your own.'), ({'skill': '999999'}, 'Choose a skill from the list.'),
            ({'skill': 'abc'}, 'Choose a skill from the list.'), ({'skill': '²'}, 'Choose a skill from the list.'),
            ({'skill': self.off.pk}, 'Choose a skill from the list.'),
            ({'skill': self.mine.pk}, 'Test leaks is already on your profile.'),
            ({}, 'You already asked for Test panels.'), ({'reason': ''}, 'Say why you have this skill.'),
            ({'reason': '  short  '}, 'Write at least 20 characters.'), ({'reason': 'x' * 301}, 'Keep it to 300 characters.'),
            ({'skill': 'custom', 'custom_skill': '  '}, 'Enter the skill name'),
            ({'skill': 'custom', 'custom_skill': 'Test batteries'}, 'Choose the category of your skill.'),
            ({'skill': 'custom', 'custom_skill': 'Test batteries', 'category': 'Nope'}, 'Choose a category from the list.'),
            ({'skill': 'custom', 'custom_skill': 'TEST  leaks', 'category': 'Test solar'}, 'Test leaks is already on your profile.'),
            ({'skill': 'custom', 'custom_skill': 'test OLD', 'category': 'Test solar'}, 'Test old is not offered at the moment.'),
        )
        for data, message in cases:
            with self.subTest(data=data):
                page = self.ask(**{'reason': WHY + ' typed', **data})
                self.assertContains(page, message)
                self.assertEqual(page.context['tab'], 'skills')
                if 'reason' not in data:
                    self.assertContains(page, WHY + ' typed')
                self.assertEqual(Request.objects.count(), 1)

    def test_line_breaks_count_as_one_character(self):
        self.assertEqual(self.ask(reason='a' * 149 + '\r\n' + 'b' * 150).status_code, 302)

    def test_a_skill_that_is_not_in_the_catalogue_keeps_its_category(self):
        self.ask_custom('  Test   batteries ')
        r = Request.objects.get()
        self.assertEqual(r.requested_value, 'Test batteries')
        self.assertEqual(details(r), {'reason': WHY, 'category': 'Test solar', 'document': None})
        self.assertFalse(Skill.objects.filter(name='Test batteries').exists())

    def test_only_a_handyman_with_a_profile_can_ask(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.force_login(self.customer)
        self.assertEqual(self.ask().status_code, 403)
        self.client.logout()
        self.assertEqual(self.ask().status_code, 302)
        self.client.force_login(self.handyman)
        self.profile.delete()
        self.assertContains(self.ask(), 'Your handyman profile is not set up yet.')
        self.assertFalse(Request.objects.exists())

    # ------------------------------------------------------------ certificate
    def image(self, name='licence.png'):
        out = io.BytesIO()
        Image.new('RGB', (20, 20), 'white').save(out, 'PNG')
        return SimpleUploadedFile(name, out.getvalue(), 'image/png')

    def test_a_certificate_is_private_and_linked_to_the_request(self):
        for upload, extension in ((self.image('my [1].exe'), '.png'),
                                  (SimpleUploadedFile('licence.pdf', b'%PDF-1.4 test'), '.pdf')):
            Request.objects.all().delete()
            self.ask(certificate=upload)
            document = details(Request.objects.get())['document']
            self.assertTrue(document.file.name.startswith('handyman_documents/'))
            self.assertTrue(document.file.name.endswith(extension))
        detail = reverse('accounts_admin:skill_request_detail', args=[Request.objects.get().pk])
        file = reverse('accounts_admin:handyman_document_file', args=[document.pk])
        self.assertEqual(self.client.get(file).status_code, 403)            # not even the handyman
        self.client.force_login(self.admin)
        page = self.client.get(detail)
        self.assertContains(page, 'licence.pdf')
        self.assertContains(page, file)
        self.assertNotContains(page, '[document')
        answer = self.client.get(file)
        self.assertEqual(answer['Content-Type'], 'application/pdf')
        answer.close()

    def test_only_administrators_can_open_a_certificate(self):
        self.ask(certificate=self.image())
        document = details(Request.objects.get())['document']
        file = reverse('accounts_admin:handyman_document_file', args=[document.pk])
        make = User.objects.create_user
        refused = {
            'the handyman who sent it': self.handyman,
            'another handyman': make('hand2', password='x', role='handyman'),
            'a customer': self.customer,
            'staff who are not administrators': make('staff1', password='x', role='customer', is_staff=True),
            'the administrator role without staff access': make('admin2', password='x', role='admin'),
        }
        for who, user in refused.items():
            with self.subTest(who=who):
                self.client.force_login(user)
                self.assertEqual(self.client.get(file).status_code, 403)
        self.client.logout()
        self.assertRedirects(self.client.get(file), f"{reverse('accounts:login')}?next={file}", fetch_redirect_response=False)

        with self.assertRaises(Http404):                     # nor with the address of the file itself
            public_media(RequestFactory().get('/'), document.file.name)

        self.client.force_login(self.admin)
        answer = self.client.get(file)
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer['Cache-Control'], 'private, no-store')           # no copy stays on a shared computer
        answer.close()

    def test_wrong_files_are_refused(self):
        for upload in (SimpleUploadedFile('a.png', b'not an image'), SimpleUploadedFile('a.pdf', b'<html>'),
                       SimpleUploadedFile('a.pdf', b'%PDF-' + b'x' * (5 * 1024 * 1024))):
            self.assertContains(self.ask(certificate=upload), 'Attach a JPG, PNG or PDF file of 5 MB or less.')
        self.assertContains(self.ask(certificate=SimpleUploadedFile('a.png', b'')), 'The file is empty.')
        self.assertFalse(Request.objects.exists() or ProviderDocument.objects.exists())

    def test_a_storage_problem_or_a_late_error_leaves_nothing_behind(self):
        with patch('django.core.files.storage.FileSystemStorage._save', side_effect=OSError('disk')), self.assertLogs('dashboard', 'ERROR'):
            self.assertContains(self.ask(certificate=self.image()), 'Your file could not be stored')
        with patch('django.core.files.storage.FileSystemStorage.delete') as delete, \
                patch('accounts.skill_requests.notify_admins', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.ask(certificate=self.image())
        delete.assert_called_once()
        self.assertFalse(Request.objects.exists() or ProviderDocument.objects.exists())

    def test_another_handymans_document_is_never_linked(self):
        other = HandymanProfile.objects.create(user=User.objects.create_user('hand2', password='x', role='handyman'))
        document = ProviderDocument.objects.create(profile=other, kind='certificate', file='x.png', original_name='x.png')
        self.ask(reason=f'{WHY}\n\nCertificate: x.png [document {document.pk}]')
        self.assertIsNone(details(Request.objects.get())['document'])

    # ------------------------------------------------------------ deciding
    def test_approving_adds_the_skill_and_tells_the_handyman(self):
        self.ask()
        r = Request.objects.get()
        self.assertEqual(self.decide(r, admin_note='Welcome').status_code, 302)
        self.assertEqual((r.status, r.admin_note, r.reviewed_by), ('approved', 'Welcome', self.admin))
        self.assertIsNotNone(r.reviewed_at)
        self.assertEqual(self.names(), ['Test leaks', 'Test panels'])
        told = Notification.objects.get(recipient=self.handyman)
        self.assertEqual(told.title, 'Skill request approved')
        self.client.force_login(self.handyman)
        page = self.client.get(told.url)
        self.assertEqual(page.context['tab'], 'skills')
        self.assertContains(page, 'Welcome')

    def test_approving_a_new_skill_needs_a_category_and_adds_it_to_the_catalogue(self):
        self.ask_custom()
        r = Request.objects.get()
        page = self.decide(r, admin_note='Keep this')
        self.assertContains(page, 'Choose its category to add it.')
        self.assertContains(page, 'Keep this')
        self.assertContains(page, '<option value="Test solar" selected>')   # what the handyman suggested
        self.assertEqual(r.status, 'pending')
        self.decide(r, category='Test solar')
        self.assertEqual(r.status, 'approved')
        self.assertEqual(Skill.objects.get(name='Test batteries').category, self.category)
        self.assertIn('Test batteries', self.names())

    def test_rejecting_needs_a_reason_and_changes_no_skill(self):
        self.ask()
        r = Request.objects.get()
        self.assertContains(self.decide(r, 'reject', admin_note='  '), 'Give a reason before rejecting.')
        self.assertEqual(r.status, 'pending')
        self.decide(r, 'reject', admin_note='No proof')
        self.assertEqual((r.status, r.admin_note), ('rejected', 'No proof'))
        self.assertEqual(self.names(), ['Test leaks'])
        self.client.force_login(self.handyman)
        self.assertEqual(self.ask().status_code, 302)                       # may ask again after a rejection

    def test_change_and_remove(self):
        self.decide(self.request_(Request.ACTION_MODIFY, 'Test leaks', 'Test panels'))
        self.assertEqual(self.names(), ['Test panels'])
        r = self.request_(Request.ACTION_MODIFY, 'Test leaks', 'Test batteries')
        self.assertContains(self.decide(r, category='Test solar'), 'Test leaks is no longer on this profile')
        self.assertEqual((r.status, Skill.objects.filter(name='Test batteries').exists()), ('pending', False))
        self.decide(self.request_(Request.ACTION_REMOVE, 'Test panels'))
        self.assertEqual(self.names(), [])
        self.assertTrue(Skill.objects.filter(name='Test panels').exists())  # the catalogue keeps it

    def test_a_decision_is_final_and_bad_posts_are_refused(self):
        r = self.request_(requested='Test panels')
        self.assertContains(self.decide(r, 'maybe'), 'Choose approve or reject.')
        self.assertContains(self.decide(r, admin_note='x' * 1001), 'Keep the note to 1000 characters.')
        self.assertContains(self.decide(self.request_(requested='Test old')), 'deactivated')
        self.assertContains(self.decide(self.request_(requested='Test leaks')), 'already on this profile')
        self.decide(r)
        self.assertContains(self.decide(r, 'reject', admin_note='Changed my mind'), 'already been answered')
        self.assertEqual(r.status, 'approved')
        self.client.force_login(self.handyman)
        url = reverse('accounts_admin:skill_request_detail', args=[r.pk])
        self.assertEqual(self.client.post(url, {'decision': 'approve'}).status_code, 403)

    def test_the_handyman_can_withdraw_a_request_nobody_answered(self):
        self.ask()
        r = Request.objects.get()
        url = reverse('dashboard:skill_withdraw', args=[r.pk])
        self.assertContains(self.client.get(reverse('dashboard:handyman_profile'), {'tab': 'skills'}), url)
        self.assertEqual(self.client.get(url).status_code, 405)
        other = User.objects.create_user('hand2', password='x', role='handyman')
        self.client.force_login(other)
        self.assertContains(self.client.post(url, follow=True), 'was not found')
        self.client.force_login(self.handyman)
        self.assertContains(self.client.post(url, follow=True), 'was withdrawn')
        r.refresh_from_db()
        self.assertEqual(r.status, 'withdrawn')
        self.assertContains(self.client.post(url, follow=True), 'already answered')
        self.assertContains(self.decide(r), 'already been answered')         # the administrator's old page
        self.client.force_login(self.admin)
        for name, args in (('skill_requests', []), ('skill_request_detail', [r.pk])):
            self.assertContains(self.client.get(reverse(f'accounts_admin:{name}', args=args)), 'Withdrawn')
        self.client.force_login(self.handyman)
        self.assertEqual(self.ask().status_code, 302)                        # may ask again
        self.assertEqual(Request.objects.filter(status='pending').count(), 1)

    # ------------------------------------------------------------ lists
    def test_both_lists_have_pages_of_five(self):
        self.profile.skills.add(*[Skill.objects.create(name=f'Test s{i}') for i in range(6)])
        for i in range(6):
            self.request_(requested=f'Test r{i}')
        page = self.client.get(reverse('dashboard:handyman_profile'), {'tab': 'skills', 'requests_page': 2, 'skills_page': 2})
        self.assertEqual([len(page.context[k]['page']) for k in ('skills', 'skill_requests')], [2, 1])
        link = page.context['skills']['previous_url']
        for part in ('tab=skills', 'requests_page=2', '#my-skills'):
            self.assertIn(part, link)
