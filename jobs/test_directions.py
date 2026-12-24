"""Directions for handymen: the link, who sees it, and the optional map preview."""
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequest, ServiceRequestAssignment

from .directions import directions_url, map_place, map_preview_url
from .models import Job

BUTTON = 'google.com/maps/dir/'
MAP = 'class="map-preview"'
NOTE = 'No address, so no directions'


def destination(url):
    return parse_qs(urlparse(url).query)['destination'][0]


class DirectionsLinkTests(SimpleTestCase):
    def test_every_character_of_the_address_arrives(self):
        for address in ('12 Rue de l\'Église, Curepipe', 'Flat 3 & 4, Block #7, Ebène', 'Lot 5+6, 100% Centre; Port-Louis?',
                        'Résidence Bénarès / Bâtiment Ç'):
            url = directions_url(address)
            self.assertTrue(url.startswith('https://www.google.com/maps/dir/?api=1&destination='), url)
            self.assertEqual(destination(url), address + ', Mauritius')

    def test_country_is_added_only_when_missing(self):
        self.assertEqual(map_place('Royal Road, Moka'), 'Royal Road, Moka, Mauritius')
        self.assertEqual(map_place('Royal Road, Moka, MAURITIUS.'), 'Royal Road, Moka, MAURITIUS.')
        self.assertEqual(map_place('Mauritius Street, Port Louis'), 'Mauritius Street, Port Louis, Mauritius')

    def test_lines_and_spaces_are_joined(self):
        self.assertEqual(map_place('  Royal Road,\r\n  Moka , '), 'Royal Road, Moka, Mauritius')

    def test_no_address_no_link(self):
        for address in ('', None, '   \n', ' , '):
            self.assertEqual(directions_url(address), '')

    @override_settings(GOOGLE_MAPS_EMBED_KEY='')
    def test_no_key_no_preview(self):
        self.assertEqual(map_preview_url('Moka'), '')

    @override_settings(GOOGLE_MAPS_EMBED_KEY='test-key')
    def test_preview_with_a_key(self):
        query = parse_qs(urlparse(map_preview_url('Moka & Ebène')).query)
        self.assertEqual((query['key'], query['q']), (['test-key'], ['Moka & Ebène, Mauritius']))
        self.assertEqual(map_preview_url(''), '')


@override_settings(GOOGLE_MAPS_EMBED_KEY='')
class DirectionsPagesTests(TestCase):
    def setUp(self):
        U = get_user_model()
        def user(name, role, **extra):
            return U.objects.create_user(name, f'{name}@test.mu', 'Pass-12345', role=role, first_name=name.title(), **extra)
        self.customer, self.handyman, self.other = user('cust', 'customer'), user('handy', 'handyman'), user('other', 'handyman')
        self.admin = user('boss', 'admin', is_staff=True)
        self.sr = ServiceRequest.objects.create(customer=self.customer, service_category='Plumbing', status='booked',
                                                service_address='3 Rue Dauphine & Fils, Rose Hill')
        ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=self.handyman, status='accepted',
                                                responded_at=timezone.now())
        self.job = Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman,
                                      service_name='Plumbing', description='Fix', address=self.sr.service_address,
                                      scheduled_start=timezone.now() + timezone.timedelta(days=1))

    def page(self, user, name, *args):
        if self.client.session.get('_auth_user_id') != str(user.pk):
            self.client.force_login(user)
        return self.client.get(reverse(name, args=args))

    def test_one_directions_link_on_every_handyman_page(self):
        """Review: one button is enough. Once the job exists, the link of jobs/_visit_actions.html is the one."""
        self.page(self.handyman, 'dashboard:handyman_dashboard')       # the first visit opens the plans instead
        for name, args in (('dashboard:assigned_jobs', []), ('dashboard:handyman_dashboard', []), ('jobs:detail', [self.job.pk])):
            response = self.page(self.handyman, name, *args)
            self.assertContains(response, BUTTON, count=1, msg_prefix=name)
            self.assertContains(response, 'target="_blank" rel="noopener noreferrer"')
            self.assertContains(response, 'Rue%20Dauphine%20%26%20Fils')
        Job.objects.update(status=Job.IN_PROGRESS)
        self.assertContains(self.page(self.handyman, 'dashboard:job_in_progress'), BUTTON, count=1)

    def test_before_the_job_is_booked(self):
        self.job.delete()
        ServiceRequest.objects.update(status='assigned')
        self.assertContains(self.page(self.handyman, 'dashboard:assigned_jobs'), BUTTON)

    def test_nobody_else_sees_it(self):
        self.assertNotContains(self.page(self.customer, 'jobs:detail', self.job.pk), BUTTON)
        self.assertNotContains(self.page(self.admin, 'jobs:detail', self.job.pk), BUTTON)
        self.assertEqual(self.page(self.other, 'jobs:detail', self.job.pk).status_code, 404)
        self.assertNotContains(self.page(self.other, 'dashboard:assigned_jobs'), BUTTON)

    def test_no_address_shows_a_note(self):
        ServiceRequest.objects.update(service_address='')
        Job.objects.update(address='')
        for name, args in (('dashboard:assigned_jobs', []), ('jobs:detail', [self.job.pk])):
            response = self.page(self.handyman, name, *args)
            self.assertNotContains(response, BUTTON)
            self.assertContains(response, NOTE)

    def test_a_finished_job_has_no_directions(self):
        Job.objects.update(status=Job.COMPLETED)
        response = self.page(self.handyman, 'jobs:detail', self.job.pk)
        self.assertNotContains(response, BUTTON)
        self.assertNotContains(response, NOTE)

    def test_preview_only_with_a_key_and_only_for_the_handyman(self):
        self.assertNotContains(self.page(self.handyman, 'jobs:detail', self.job.pk), MAP)
        with self.settings(GOOGLE_MAPS_EMBED_KEY='test-key'):
            response = self.page(self.handyman, 'jobs:detail', self.job.pk)
            self.assertContains(response, MAP)
            self.assertContains(response, 'title="Map of 3 Rue Dauphine &amp; Fils, Rose Hill" loading="lazy"')
            self.assertNotContains(self.page(self.customer, 'jobs:detail', self.job.pk), 'test-key')
