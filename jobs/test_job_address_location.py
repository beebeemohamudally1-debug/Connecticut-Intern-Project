from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError, IntegrityError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from archive.models import ArchiveEntry
from jobs.distance_checks import confirmation_token
from jobs.models import Job, JobAddressLocation, TimeLog, VisitAttempt


class JobAddressLocationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        create = get_user_model().objects.create_user
        cls.admin = create('distance_admin', role='admin', is_staff=True)
        cls.handyman = create('distance_worker', role='handyman')
        cls.customer = create('distance_customer', role='customer')
        cls.job = Job.objects.create(customer=cls.customer, handyman=cls.handyman,
                                     service_name='Plumbing', address='12 Royal Road & Lane',
                                     description='Repair tap', scheduled_start=timezone.now(),
                                     status=Job.IN_PROGRESS)
        now = timezone.now()
        cls.log = TimeLog.objects.create(job=cls.job, arrived_at=now - timedelta(hours=1),
                                         clocked_out_at=now,
                                         clock_in_latitude=0, clock_in_longitude='.003',
                                         clock_in_accuracy=20,
                                         clock_out_latitude=0, clock_out_longitude='.001',
                                         clock_out_accuracy=20)
        cls.attempt = VisitAttempt.objects.create(job=cls.job, status=VisitAttempt.ABSENT,
                                                  reported_at=now - timedelta(days=1),
                                                  latitude=0, longitude='.006', accuracy=50)

    def setUp(self):
        self.client.force_login(self.admin)
        self.url = reverse('jobs:confirm_job_address', args=[self.job.pk])
        self.detail = reverse('accounts_admin:work_progress_job', args=[self.job.pk])
        self.overview = reverse('accounts_admin:work_progress')

    def values(self, **extra):
        job = Job.objects.get(pk=self.job.pk)
        return {'address_snapshot': job.address, 'latitude': '0', 'longitude': '0',
                'confirmed': 'on', 'confirmation_token': confirmation_token(job), **extra}

    def confirm(self, **extra):
        response = self.client.post(self.url, self.values(**extra))
        self.assertRedirects(response, self.detail + '#job-address-location', fetch_redirect_response=False)

    def test_confirm_and_show_all_readings_without_mutating_visits(self):
        response = self.client.get(self.detail)
        self.assertContains(response, 'automatic distance warnings are unavailable')
        self.assertNotContains(self.client.get(self.overview), 'Distance warning (')
        self.confirm()
        pin = JobAddressLocation.objects.get(job=self.job)
        self.assertEqual(pin.latitude, Decimal('0'))
        self.assertEqual(pin.confirmed_by, self.admin)
        self.assertEqual(pin.address_snapshot, self.job.address)
        response = self.client.get(self.detail)
        self.assertContains(response, 'Distance warning:', count=2)
        self.assertContains(response, 'Within tolerance:', count=1)
        self.assertContains(response, 'destination=0.000000,0.000000')
        self.assertContains(self.client.get(self.overview), 'Distance warning (2)')
        self.log.refresh_from_db()
        self.attempt.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(self.log.duration, timedelta(hours=1))
        self.assertEqual(self.attempt.status, VisitAttempt.ABSENT)
        self.assertIsNone(self.attempt.reviewed_at)
        self.assertEqual(self.job.status, Job.IN_PROGRESS)
        self.assertFalse(self.job.is_flagged)

    def test_bad_accuracy_and_open_clock_out_not_counted(self):
        self.confirm()
        TimeLog.objects.filter(pk=self.log.pk).update(clock_in_accuracy=101,
                                                       clocked_out_at=None)
        VisitAttempt.objects.filter(pk=self.attempt.pk).update(accuracy=None)
        response = self.client.get(self.detail)
        self.assertContains(response, 'GPS accuracy insufficient:', count=2)
        self.assertNotContains(response, 'Distance warning:')
        self.assertNotContains(self.client.get(self.overview), 'Distance warning (')

    def test_address_change_and_replacement_job_require_confirmation(self):
        self.confirm()
        old_values = self.values()
        Job.objects.filter(pk=self.job.pk).update(address='Different booked address')
        response = self.client.get(self.detail)
        self.assertContains(response, 'previous confirmation does not match')
        self.assertNotContains(response, 'Distance warning:')
        self.client.post(self.url, old_values)
        self.assertEqual(JobAddressLocation.objects.get(job=self.job).address_snapshot, self.job.address)
        self.confirm(longitude='.003')
        self.assertEqual(JobAddressLocation.objects.get(job=self.job).address_snapshot, 'Different booked address')
        replacement = Job.objects.create(customer=self.customer, handyman=self.handyman,
                                         service_name='Plumbing', address='Different booked address')
        self.assertFalse(JobAddressLocation.objects.filter(job=replacement).exists())

    def test_correction_updates_one_pin_and_rejects_stale_forms(self):
        self.confirm()
        old_values = self.values()
        self.confirm(longitude='.003')
        self.client.post(self.url, old_values)
        self.assertEqual(JobAddressLocation.objects.filter(job=self.job).count(), 1)
        self.assertEqual(JobAddressLocation.objects.get(job=self.job).longitude, Decimal('.003'))
        self.assertContains(self.client.get(self.overview), 'Distance warning (2)')

    def test_invalid_and_unconfirmed_input(self):
        for data in ({'latitude': '91'}, {'longitude': '181'}, {'latitude': 'NaN'},
                     {'longitude': 'Infinity'}, {'latitude': '90.00000001'},
                     {'longitude': '-180.00000001'}, {'latitude': 'not-a-number'},
                     {'confirmed': ''}, {'address_snapshot': 'other'}):
            with self.subTest(data=data):
                self.confirm(**data)
                self.assertFalse(JobAddressLocation.objects.exists())
        Job.objects.filter(pk=self.job.pk).update(address='')
        self.confirm()
        self.assertFalse(JobAddressLocation.objects.exists())

    def test_full_precision_map_coordinates_are_rounded(self):
        from jobs.forms import JobAddressLocationForm

        form = JobAddressLocationForm()
        for field in ('latitude', 'longitude'):
            self.assertEqual(form.fields[field].widget.attrs['step'], 'any')
        self.confirm(latitude='-20.16089123456789', longitude='57.123456789')
        pin = JobAddressLocation.objects.get(job=self.job)
        self.assertEqual(pin.latitude, Decimal('-20.160891'))
        self.assertEqual(pin.longitude, Decimal('57.123457'))
        self.confirm(latitude='-89.9999999', longitude='179.9999999')
        pin.refresh_from_db()
        self.assertEqual(pin.latitude, Decimal('-90.000000'))
        self.assertEqual(pin.longitude, Decimal('180.000000'))

    def test_busy_confirmation_does_not_claim_success(self):
        for correction in (False, True):
            with self.subTest(correction=correction):
                JobAddressLocation.objects.all().delete()
                if correction:
                    self.confirm()
                    self.client.get(self.detail)  # consume previous success message
                token = confirmation_token(Job.objects.get(pk=self.job.pk))
                with patch.object(JobAddressLocation.objects, 'update_or_create',
                                  side_effect=OperationalError('database is locked')):
                    self.confirm(longitude='1')
                self.assertEqual(confirmation_token(Job.objects.get(pk=self.job.pk)), token)
                response = self.client.get(self.detail)
                self.assertContains(response, 'The system is busy. The address location was not saved.')
                self.assertNotContains(response, 'Address location confirmed. Distance checks have been recalculated.')

    def test_unique_conflict_and_unrelated_database_errors(self):
        with patch.object(JobAddressLocation.objects, 'update_or_create',
                          side_effect=IntegrityError('UNIQUE constraint failed: jobs_jobaddresslocation.job_id')):
            self.confirm()
        self.assertContains(self.client.get(self.detail), 'Another administrator confirmed this address.')
        self.assertFalse(JobAddressLocation.objects.exists())
        with patch.object(JobAddressLocation.objects, 'update_or_create',
                          side_effect=OperationalError('unrelated database failure')):
            with self.assertRaises(OperationalError):
                self.client.post(self.url, self.values())

    def test_role_method_archive_and_csrf(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        for user in (self.customer, self.handyman):
            self.client.force_login(user)
            self.assertEqual(self.client.post(self.url, self.values()).status_code, 403)
        self.client.force_login(self.admin)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        self.assertEqual(csrf_client.post(self.url, self.values()).status_code, 403)
        ArchiveEntry.objects.create(kind=ArchiveEntry.JOBS, object_id=self.job.pk,
                                    archived_at=timezone.now())
        self.assertNotContains(self.client.get(self.detail), 'Save confirmed location')
        self.confirm()
        self.assertFalse(JobAddressLocation.objects.exists())

    def test_customer_and_handyman_do_not_see_admin_pin_or_assessment(self):
        self.confirm(latitude='-20.123456', longitude='57.234567')
        for user in (self.customer, self.handyman):
            self.client.force_login(user)
            response = self.client.get(reverse('jobs:detail', args=[self.job.pk]))
            self.assertNotContains(response, 'Confirmed address location:')
            self.assertNotContains(response, '-20.123456')
            self.assertNotContains(response, 'Distance warning:')
            self.assertEqual(self.client.get(self.detail).status_code, 403)

    @override_settings(VISIT_DISTANCE_TOLERANCE_METRES=1000, VISIT_MAX_GPS_ACCURACY_METRES=100)
    def test_policy_overrides(self):
        self.confirm()
        self.assertNotContains(self.client.get(self.overview), 'Distance warning (')
        self.assertContains(self.client.get(self.detail), 'Within tolerance:', count=3)

    @override_settings(VISIT_DISTANCE_TOLERANCE_METRES=-1)
    def test_bad_policy_fails_closed(self):
        self.confirm()
        self.assertContains(self.client.get(self.detail), 'distance settings are invalid')
        self.assertNotContains(self.client.get(self.overview), 'Distance warning (')
