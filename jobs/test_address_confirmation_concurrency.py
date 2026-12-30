"""Submit an identical address version from two independent admin sessions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages.storage.cookie import CookieStorage
from django.db import connection, connections
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .distance_checks import confirmation_token
from .models import Job, JobAddressLocation
from .visit_views import confirm_job_address


@override_settings(ARCHIVE_AUTOMATIC=False)
class ConcurrentAddressConfirmationTests(TransactionTestCase):
    def setUp(self):
        create = get_user_model().objects.create_user
        self.admins = [create('pin_admin_' + str(i), role='admin', is_staff=True)
                       for i in range(2)]
        self.job = Job.objects.create(
            customer=create('pin_customer', role='customer'),
            handyman=create('pin_worker', role='handyman'),
            service_name='Plumbing', address='12 Royal Road', status=Job.ASSIGNED,
        )

    def burst(self, correction):
        if correction:
            JobAddressLocation.objects.create(
                job=self.job, latitude=0, longitude=0, address_snapshot=self.job.address,
                confirmed_at=timezone.now() - timedelta(days=1), confirmed_by=self.admins[0],
            )
        token = confirmation_token(Job.objects.get(pk=self.job.pk))
        url = reverse('jobs:confirm_job_address', args=[self.job.pk])
        start, write_gate = Barrier(2), Barrier(2)
        original = JobAddressLocation.objects.update_or_create

        def concurrent_write(*args, **kwargs):
            # SQLite lacks row locks, so force both requests to read the same
            # token before either tries to write. Other DBs serialize on Job.
            write_gate.wait(timeout=10)
            return original(*args, **kwargs)

        def send(i, wait=True):
            request = RequestFactory().post(url, {
                'address_snapshot': self.job.address,
                'confirmation_token': token,
                'latitude': '-20.16089123456789',
                'longitude': str(57 + i),
                'confirmed': 'on',
            })
            request.user = self.admins[i]
            request._messages = CookieStorage(request)
            try:
                if wait:
                    start.wait(timeout=10)
                response = confirm_job_address(request, self.job.pk)
                return response.status_code, [str(m) for m in request._messages]
            finally:
                if wait:
                    connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            if connection.vendor == 'sqlite':
                with patch.object(JobAddressLocation.objects, 'update_or_create', concurrent_write):
                    futures = [pool.submit(send, i) for i in range(2)]
                    outcomes = [future.result(timeout=25) for future in futures]
            else:
                futures = [pool.submit(send, i) for i in range(2)]
                outcomes = [future.result(timeout=25) for future in futures]

        success = 'Address location confirmed.'
        for status, msgs in outcomes:
            self.assertEqual(status, 302, outcomes)
            self.assertTrue(any(success in m or 'Refresh the page' in m
                                or 'confirmation has changed' in m for m in msgs), outcomes)
        winners = [i for i, (_, msgs) in enumerate(outcomes) if any(success in m for m in msgs)]
        self.assertLessEqual(len(winners), 1, outcomes)
        if not winners:
            # Shared-cache SQLite can reject both upgrades. Neither may
            # change the pin; after contention clears, a retry must work.
            self.assertEqual(confirmation_token(Job.objects.get(pk=self.job.pk)), token)
            status, msgs = send(0, wait=False)
            self.assertEqual(status, 302)
            self.assertTrue(any(success in m for m in msgs), msgs)
            winners = [0]
        self.assertEqual(JobAddressLocation.objects.filter(job=self.job).count(), 1)
        pin = JobAddressLocation.objects.get(job=self.job)
        self.assertEqual(pin.latitude, Decimal('-20.160891'))
        self.assertEqual(pin.longitude, Decimal(57 + winners[0]))
        self.assertEqual(pin.confirmed_by, self.admins[winners[0]])
        self.assertNotEqual(pin.confirmed_at.isoformat(), token)
        # The other admin cannot subsequently overwrite a newer confirmation
        # with the already-open form, even after the database lock clears.
        status, msgs = send(1 - winners[0], wait=False)
        self.assertEqual(status, 302)
        self.assertTrue(any('confirmation has changed' in m for m in msgs), msgs)
        self.assertEqual(confirmation_token(Job.objects.get(pk=self.job.pk)), pin.confirmed_at.isoformat())

    def test_simultaneous_first_confirmations(self):
        self.burst(correction=False)

    def test_simultaneous_corrections(self):
        self.burst(correction=True)
