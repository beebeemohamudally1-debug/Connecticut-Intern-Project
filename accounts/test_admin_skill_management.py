"""The custom admin portal saves catalogue skills without losing profile memberships."""
from datetime import datetime, timedelta, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from bookings.models import HandymanProfileRequest as Request
from services.models import ServiceCategory, Skill


class AdminSkillManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        make = get_user_model().objects.create_user
        cls.admin = make('skill-admin', role='admin', is_staff=True)
        cls.handyman = make('skill-handyman', role='handyman')
        cls.customer = make('skill-customer', role='customer')
        cls.profile = HandymanProfile.objects.create(
            user=cls.handyman, status=HandymanProfile.STATUS_ACTIVE,
        )
        cls.category = ServiceCategory.objects.create(name='Test catalogue plumbing')
        cls.other_category = ServiceCategory.objects.create(name='Test catalogue carpentry')
        cls.skill = Skill.objects.create(name='Pipe fitting', category=cls.category)
        cls.profile.skills.add(cls.skill)

    def setUp(self):
        self.client.force_login(self.admin)
        self.add_url = reverse('accounts_admin:skill_add')
        self.edit_url = self.url('skill_edit')
        self.detail_url = self.url('skill_detail')
        self.availability_url = self.url('skill_availability')

    def url(self, name, pk=None):
        return reverse('accounts_admin:' + name, args=[pk if pk is not None else self.skill.pk])

    def data(self, **overrides):
        return {'name': 'New skill', 'category': self.category.name, 'is_active': 'true', **overrides}

    def test_add_saves_and_appears_in_catalogue(self):
        page = self.client.get(self.add_url)
        self.assertNotContains(page, 'data-demo=')
        self.assertEqual(page.context['form']['is_active'].value(), 'true')
        response = self.client.post(self.add_url, self.data(name='  Tap   repair  '), follow=True)
        saved = Skill.objects.get(name='Tap repair')
        self.assertEqual(saved.category, self.category)
        self.assertTrue(saved.is_active)
        self.assertRedirects(response, self.url('skill_detail', saved.pk))
        self.assertContains(response, 'Tap repair added.')
        listing = self.client.get(reverse('accounts_admin:skills'), {'q': 'Tap repair'})
        self.assertEqual(listing.context['page']['rows'][0]['name'], saved.name)

    def test_create_inactive_without_category(self):
        self.client.post(self.add_url, self.data(category='', is_active='false'))
        saved = Skill.objects.get(name='New skill')
        self.assertIsNone(saved.category)
        self.assertFalse(saved.is_active)

    def test_edit_updates_same_record_and_keeps_handymen(self):
        form = self.client.get(self.edit_url).context['form']
        self.assertEqual(form['name'].value(), self.skill.name)
        self.assertEqual(form['category'].value(), self.category.name)
        self.assertEqual(form['is_active'].value(), 'true')
        response = self.client.post(
            self.edit_url, self.data(name='Water pipe fitting', category=self.other_category.name, is_active='false'),
            follow=True,
        )
        self.assertRedirects(response, self.detail_url)
        self.assertContains(response, 'Water pipe fitting updated.')
        self.skill.refresh_from_db()
        self.assertEqual((self.skill.name, self.skill.category, self.skill.is_active),
                         ('Water pipe fitting', self.other_category, False))
        self.assertTrue(self.profile.skills.filter(pk=self.skill.pk).exists())
        self.assertEqual(Skill.objects.count(), 1)
        self.assertEqual(self.client.get(self.edit_url).context['form']['is_active'].value(), 'false')

    def test_edit_can_keep_own_name_and_remove_category(self):
        response = self.client.post(self.edit_url, self.data(name=self.skill.name, category=''))
        self.assertRedirects(response, self.detail_url)
        self.skill.refresh_from_db()
        self.assertIsNone(self.skill.category)

    def test_duplicate_names_refused_on_create_and_edit(self):
        other = Skill.objects.create(name='Door repair', is_active=False)
        for name in ('Pipe fitting', 'PIPE FITTING', ' Pipe   fitting '):
            with self.subTest(name=name):
                response = self.client.post(self.add_url, self.data(name=name))
                self.assertContains(response, 'A skill with this name already exists.')
                self.assertEqual(Skill.objects.count(), 2)
        response = self.client.post(self.url('skill_edit', other.pk), self.data(name='pipe fitting'))
        self.assertContains(response, 'A skill with this name already exists.')
        other.refresh_from_db()
        self.assertEqual(other.name, 'Door repair')

    def test_invalid_fields_leave_records_unchanged(self):
        cases = [
            ({'name': '   '}, 'name'),
            ({'name': 'x' * 101}, 'name'),
            ({'category': 'Unknown category'}, 'category'),
            ({'is_active': 'yes'}, 'is_active'),
            ({'is_active': ''}, 'is_active'),
        ]
        for overrides, field in cases:
            for url in (self.add_url, self.edit_url):
                with self.subTest(overrides=overrides, url=url):
                    response = self.client.post(url, self.data(**overrides))
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(field, response.context['form'].errors)
                    self.skill.refresh_from_db()
                    self.assertEqual((self.skill.name, self.skill.category, self.skill.is_active),
                                     ('Pipe fitting', self.category, True))
                    self.assertEqual(Skill.objects.count(), 1)

    def test_pending_requests_prevent_rename_until_resolved(self):
        for action, current, requested in (
            (Request.ACTION_ADD, '', 'pipe fitting'),
            (Request.ACTION_MODIFY, 'PIPE FITTING', 'Another skill'),
            (Request.ACTION_REMOVE, 'Pipe fitting', ''),
        ):
            with self.subTest(action=action):
                req = Request.objects.create(
                    handyman=self.handyman, request_type=Request.TYPE_SKILL,
                    action=action, current_value=current, requested_value=requested,
                    reason='A request for the skill catalogue.',
                )
                self.assertEqual(self.client.get(self.detail_url).context['page']['pending'], 1)
                response = self.client.post(self.edit_url, self.data(name='Renamed skill'))
                self.assertContains(response, 'Resolve the pending requests for this skill before renaming it.')
                self.skill.refresh_from_db()
                self.assertEqual(self.skill.name, 'Pipe fitting')
                # Other fields remain editable while a request is pending.
                self.assertRedirects(self.client.post(
                    self.edit_url, self.data(name=self.skill.name, category=self.other_category.name)),
                    self.detail_url)
                req.status = Request.STATUS_REJECTED
                req.save(update_fields=['status'])
        self.assertRedirects(self.client.post(self.edit_url, self.data(name='Renamed skill')), self.detail_url)
        self.skill.refresh_from_db()
        self.assertEqual(self.skill.name, 'Renamed skill')
        self.assertTrue(self.profile.skills.filter(pk=self.skill.pk).exists())

    def test_availability_is_post_only_validated_and_idempotent(self):
        self.assertContains(self.client.get(self.detail_url), self.availability_url)
        self.assertEqual(self.client.get(self.availability_url).status_code, 405)
        response = self.client.post(self.availability_url, {'is_active': 'wrong'}, follow=True)
        self.assertContains(response, 'Choose Active or Inactive.')
        self.skill.refresh_from_db()
        self.assertTrue(self.skill.is_active)
        for value, desired in [('false', False), ('false', False), ('true', True), ('true', True)]:
            response = self.client.post(self.availability_url, {'is_active': value}, follow=True)
            self.assertRedirects(response, self.detail_url)
            self.skill.refresh_from_db()
            self.assertEqual(self.skill.is_active, desired)
            self.assertTrue(self.profile.skills.filter(pk=self.skill.pk).exists())
            self.assertContains(response, 'Deactivate Skill' if desired else 'Reactivate Skill')

    def test_inactive_skill_cannot_be_requested_or_approved(self):
        handyman = get_user_model().objects.create_user('other-skill-handyman', role='handyman')
        profile = HandymanProfile.objects.create(user=handyman, status=HandymanProfile.STATUS_ACTIVE)
        req = Request.objects.create(
            handyman=handyman, request_type=Request.TYPE_SKILL, action=Request.ACTION_ADD,
            requested_value=self.skill.name, reason='A legitimate request for this skill.',
        )
        self.client.post(self.availability_url, {'is_active': 'false'})
        decision_url = self.url('skill_request_detail', req.pk)
        response = self.client.post(decision_url, {'decision': 'approve'})
        self.assertContains(response, 'deactivated in the skill catalogue')
        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_PENDING)
        self.assertFalse(profile.skills.filter(pk=self.skill.pk).exists())
        # A different handyman without a pending request cannot select the inactive skill.
        third = get_user_model().objects.create_user('third-skill-handyman', role='handyman')
        HandymanProfile.objects.create(user=third, status=HandymanProfile.STATUS_ACTIVE)
        self.client.force_login(third)
        ask_url = reverse('dashboard:skill_request')
        response = self.client.post(ask_url, {'skill': self.skill.pk, 'reason': 'Years of experience in this trade.'})
        self.assertContains(response, 'Choose a skill from the list.')
        response = self.client.post(ask_url, {
            'skill': 'custom', 'custom_skill': self.skill.name, 'reason': 'Years of experience in this trade.',
        })
        self.assertContains(response, 'not offered at the moment')
        self.assertEqual(Request.objects.count(), 1)
        self.client.force_login(self.admin)
        self.client.post(self.availability_url, {'is_active': 'true'})
        self.assertRedirects(self.client.post(decision_url, {'decision': 'approve'}), decision_url)
        req.refresh_from_db()
        self.assertEqual(req.status, Request.STATUS_APPROVED)
        self.assertTrue(profile.skills.filter(pk=self.skill.pk).exists())

    def test_non_admins_cannot_write_or_access_forms(self):
        for user in (self.handyman, self.customer):
            self.client.force_login(user)
            for url in (self.add_url, self.edit_url, self.detail_url):
                self.assertEqual(self.client.get(url).status_code, 403)
            for url, data in ((self.add_url, self.data()), (self.edit_url, self.data()),
                              (self.availability_url, {'is_active': 'false'})):
                self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.post(self.add_url, self.data()).status_code, 302)
        self.skill.refresh_from_db()
        self.assertTrue(self.skill.is_active)
        self.assertEqual(self.skill.name, 'Pipe fitting')
        self.assertEqual(Skill.objects.count(), 1)

    def test_invalid_id_and_csrf(self):
        self.assertEqual(self.client.post(self.url('skill_edit', 999999), self.data()).status_code, 404)
        self.assertEqual(self.client.post(self.url('skill_availability', 999999), {'is_active': 'false'}).status_code, 404)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(self.add_url, self.data()).status_code, 403)
        self.assertEqual(client.post(self.edit_url, self.data()).status_code, 403)
        self.assertEqual(client.post(self.availability_url, {'is_active': 'false'}).status_code, 403)
        self.skill.refresh_from_db()
        self.assertTrue(self.skill.is_active)

    def test_updated_date_for_new_skill_and_local_display(self):
        before = timezone.now()
        response = self.client.post(self.add_url, self.data(name='New catalogue skill'))
        saved = Skill.objects.get(name='New catalogue skill')
        self.assertRedirects(response, self.url('skill_detail', saved.pk))
        self.assertLessEqual(before, saved.updated_at)
        self.assertLessEqual(saved.updated_at, timezone.now())

        # A UTC evening is already the following day in Mauritius.
        stamp = datetime(2026, 12, 20, 21, 30, tzinfo=dt_timezone.utc)
        Skill.objects.filter(pk=saved.pk).update(updated_at=stamp)
        with timezone.override('Indian/Mauritius'):
            listing = self.client.get(reverse('accounts_admin:skills'), {'q': saved.name})
            row = listing.context['page']['rows'][0]
            self.assertEqual(row['updated_at'], stamp)
            self.assertContains(listing, '21 Dec 2026')
            self.assertContains(listing, '21 Dec 2026, 01:30')
            self.assertNotContains(listing, 'Not recorded yet')

    def test_edit_deactivate_and_reactivate_update_the_timestamp(self):
        old = timezone.now() - timedelta(days=3)
        for url, data in (
            (self.edit_url, self.data(name='Renamed pipe fitting')),
            (self.availability_url, {'is_active': 'false'}),
            (self.availability_url, {'is_active': 'true'}),
        ):
            with self.subTest(url=url, data=data):
                Skill.objects.filter(pk=self.skill.pk).update(updated_at=old)
                self.assertRedirects(self.client.post(url, data), self.detail_url)
                self.skill.refresh_from_db()
                self.assertGreater(self.skill.updated_at, old)
                self.assertLessEqual(self.skill.updated_at, timezone.now())
                self.assertTrue(self.profile.skills.filter(pk=self.skill.pk).exists())
        last = self.skill.updated_at
        # A repeat request for the existing status is not a new availability change.
        self.client.post(self.availability_url, {'is_active': 'true'})
        self.skill.refresh_from_db()
        self.assertEqual(self.skill.updated_at, last)

    def test_unknown_date_stays_unknown_on_reads_and_rejected_actions(self):
        Skill.objects.filter(pk=self.skill.pk).update(updated_at=None)
        listing = self.client.get(reverse('accounts_admin:skills'), {'q': self.skill.name})
        self.assertContains(listing, 'title="Not recorded yet"')
        self.assertIsNone(listing.context['page']['rows'][0]['updated_at'])
        self.client.get(self.edit_url)
        self.client.get(self.detail_url)
        self.client.post(self.edit_url, self.data(name=''))
        self.client.post(self.availability_url, {'is_active': 'invalid'})
        self.client.post(self.availability_url, {'is_active': 'true'})
        self.skill.refresh_from_db()
        self.assertIsNone(self.skill.updated_at)
        self.client.post(self.edit_url, self.data(name='Edited historical skill'))
        self.skill.refresh_from_db()
        self.assertIsNotNone(self.skill.updated_at)

    def test_skill_request_creation_is_dated_but_membership_change_is_not(self):
        known = Skill.objects.create(name='Existing wiring skill', category=self.category)
        old = timezone.now() - timedelta(days=7)
        Skill.objects.filter(pk=known.pk).update(updated_at=old)
        for name in (known.name, 'New wiring skill'):
            req = Request.objects.create(
                handyman=self.handyman, request_type=Request.TYPE_SKILL,
                action=Request.ACTION_ADD, requested_value=name,
                reason='A legitimate request for this skill.',
            )
            url = self.url('skill_request_detail', req.pk)
            self.assertRedirects(self.client.post(url, {
                'decision': 'approve', 'category': self.category.name,
            }), url)
            self.assertTrue(self.profile.skills.filter(name=name).exists())
        known.refresh_from_db()
        self.assertEqual(known.updated_at, old)
        self.assertIsNotNone(Skill.objects.get(name='New wiring skill').updated_at)
