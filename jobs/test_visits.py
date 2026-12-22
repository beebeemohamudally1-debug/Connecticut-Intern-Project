"""On-site travel/absence and location-failure regression coverage."""
import io
from datetime import datetime, timedelta
from decimal import Decimal
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from jobs.models import Job, TimeLog, VisitAttempt, VisitLocationIssue
from notifications.models import Notification


def image(fmt='PNG', name='visit.png'):
    data = io.BytesIO()
    Image.new('RGB', (12, 12), 'white').save(data, fmt)
    return SimpleUploadedFile(name, data.getvalue(), content_type='image/png')


class VisitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        create = get_user_model().objects.create_user
        cls.handyman = create('visit_worker', role='handyman')
        cls.other = create('other_visit_worker', role='handyman')
        cls.customer = create('visit_customer', role='customer')
        cls.other_customer = create('other_visit_customer', role='customer')
        cls.admin = create('visit_admin', role='admin', is_staff=True)
        cls.job = Job.objects.create(
            customer=cls.customer, handyman=cls.handyman,
            service_name='Plumbing', address='12 Royal Road & Lane', description='Repair tap',
            scheduled_start=timezone.now(), due_date=timezone.localdate())
        cls.foreign_job = Job.objects.create(
            customer=cls.other_customer, handyman=cls.other,
            service_name='Electrical', scheduled_start=timezone.now())

    def setUp(self):
        self.media = TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        override = override_settings(MEDIA_ROOT=self.media.name)
        override.enable()
        self.addCleanup(override.disable)

    def url(self, action, pk=None):
        return reverse('jobs:' + action, args=[self.job.pk if pk is None else pk])

    def login(self, user):
        self.client.force_login(user)

    def location(self, **extra):
        return {'latitude': '-20.245678', 'longitude': '57.654321', 'accuracy': '15.5', **extra}

    def report(self, **extra):
        return self.client.post(self.url('customer_absent'), {
            **self.location(), 'note': 'No answer at the property.', 'photo': image(), **extra,
        })

    def admin_page(self):
        return self.client.get(reverse('accounts_admin:work_progress_job', args=[self.job.pk]))

    def test_departure_notifies_both_roles_and_links_to_actual_arrival(self):
        self.login(self.handyman)
        self.client.post(self.url('on_my_way'))
        self.client.post(self.url('on_my_way'))  # retry must not send duplicates
        attempt = self.job.visit_attempts.get()
        self.assertEqual(attempt.status, VisitAttempt.TRAVELLING)
        self.assertIsNotNone(attempt.departed_at)
        self.assertEqual(self.job.time_logs.count(), 0)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.ASSIGNED)
        for user in (self.customer, self.admin):
            self.assertEqual(Notification.objects.filter(recipient=user, title='Handyman on the way').count(), 1)
        self.login(self.customer)
        self.assertContains(self.client.get(self.url('detail')), 'Your professional is on the way')
        self.login(self.handyman)
        self.client.post(self.url('clock_in'), self.location())
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, VisitAttempt.ARRIVED)
        self.assertEqual(attempt.time_log, self.job.time_logs.get())
        self.assertLessEqual(attempt.departed_at, attempt.time_log.arrived_at)
        self.login(self.customer)
        page = self.client.get(self.url('detail'))
        self.assertNotContains(page, 'Your professional is on the way')
        self.assertContains(page, 'is on site')
        self.login(self.admin)
        self.assertContains(self.admin_page(), 'On the way:')
        self.assertContains(self.admin_page(), 'origin=-20.245678,57.654321&amp;destination=12%20Royal%20Road%20%26%20Lane')

    def test_multiple_visits_and_direct_clock_in_remain_supported(self):
        self.login(self.handyman)
        self.client.post(self.url('clock_in'), self.location())
        first = self.job.time_logs.get()
        self.assertEqual(self.job.visit_attempts.count(), 0)
        self.client.post(self.url('on_my_way'))  # already clocked in
        self.assertEqual(self.job.visit_attempts.count(), 0)
        self.client.post(self.url('clock_out'), self.location())
        for _ in range(2):
            self.client.post(self.url('on_my_way'))
            self.client.post(self.url('clock_in'), self.location())
            self.client.post(self.url('clock_out'), self.location())
        self.assertEqual(self.job.time_logs.count(), 3)
        self.assertEqual(self.job.visit_attempts.filter(status=VisitAttempt.ARRIVED).count(), 2)
        self.assertFalse(self.job.visit_attempts.filter(time_log=first).exists())
        self.assertTrue(all(a.time_log_id for a in self.job.visit_attempts.all()))

    def test_cancel_travel_update_preserves_booking_and_allows_next_departure(self):
        self.login(self.handyman)
        self.client.post(self.url('on_my_way'))
        self.client.post(self.url('cancel_travel'))
        self.client.post(self.url('cancel_travel'))
        old = self.job.visit_attempts.get()
        self.assertEqual(old.status, VisitAttempt.WITHDRAWN)
        self.assertIsNotNone(old.withdrawn_at)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.ASSIGNED)
        self.client.post(self.url('on_my_way'))
        self.assertEqual(self.job.visit_attempts.count(), 2)
        self.assertEqual(Notification.objects.filter(recipient=self.customer, title='Travel update cancelled').count(), 1)

    def test_unsuccessful_visit_stores_gps_photo_and_blocks_new_work_until_review(self):
        self.login(self.handyman)
        self.client.post(self.url('on_my_way'))
        departure = self.job.visit_attempts.get().departed_at
        self.report()
        self.report()  # duplicate report ignored
        attempt = self.job.visit_attempts.get()
        self.assertEqual(attempt.status, VisitAttempt.ABSENT)
        self.assertTrue(attempt.pending_review)
        self.assertEqual(attempt.departed_at, departure)
        self.assertEqual(attempt.latitude, Decimal('-20.245678'))
        self.assertEqual(attempt.longitude, Decimal('57.654321'))
        self.assertEqual(attempt.accuracy, 15.5)
        self.assertTrue(attempt.photo.storage.exists(attempt.photo.name))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.ASSIGNED)
        self.assertFalse(self.job.time_logs.exists())
        self.client.post(self.url('clock_in'), self.location())
        self.client.post(self.url('on_my_way'))
        self.assertFalse(self.job.time_logs.exists())
        self.assertEqual(self.job.visit_attempts.count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.customer, title='Unsuccessful visit reported').count(), 1)
        self.login(self.customer)
        page = self.client.get(self.url('detail'))
        self.assertContains(page, 'Unsuccessful visit reported')
        self.assertNotContains(page, self.url('visit_photo', attempt.pk))
        self.login(self.admin)
        page = self.admin_page()
        self.assertContains(page, 'Awaiting review')
        self.assertContains(page, self.url('visit_photo', attempt.pk))
        self.assertContains(page, 'View attempt on map')
        self.assertContains(page, 'Compare with job address on map')
        self.assertContains(page, 'automatic distance warnings are unavailable')
        self.assertContains(page, 'visit-admin-outline')
        overview = self.client.get(reverse('accounts_admin:work_progress'))
        self.assertContains(overview, 'Visit review')
        self.client.post(self.url('review_visit', attempt.pk), {'note': 'Access arranged; return tomorrow.'})
        attempt.refresh_from_db()
        self.assertFalse(attempt.pending_review)
        self.assertEqual(attempt.reviewed_by, self.admin)
        self.assertEqual(attempt.review_note, 'Access arranged; return tomorrow.')
        self.client.post(self.url('review_visit', attempt.pk), {'note': 'Do not replace the original review.'})
        attempt.refresh_from_db()
        self.assertEqual(attempt.review_note, 'Access arranged; return tomorrow.')
        self.login(self.handyman)
        self.client.post(self.url('on_my_way'))
        self.client.post(self.url('clock_in'), self.location())
        self.assertEqual(self.job.time_logs.count(), 1)
        self.assertEqual(self.job.visit_attempts.count(), 2)
        for user in (self.customer, self.handyman):
            self.assertEqual(Notification.objects.filter(recipient=user, title='Visit report reviewed').count(), 1)

    def test_absence_on_return_visit_blocks_completion_until_review(self):
        self.login(self.handyman)
        self.client.post(self.url('clock_in'), self.location())
        self.client.post(self.url('clock_out'), self.location())
        self.report()
        attempt = self.job.visit_attempts.get()
        self.assertIsNone(attempt.departed_at)
        self.client.post(self.url('complete'), {'completion_notes': 'Finished.'})
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.IN_PROGRESS)
        self.assertEqual(self.job.time_logs.count(), 1)
        self.login(self.admin)
        self.client.post(self.url('review_visit', attempt.pk), {'note': 'Return visit authorised.'})
        self.login(self.handyman)
        self.client.post(self.url('clock_in'), self.location())
        self.client.post(self.url('complete'), self.location(completion_notes='Finished.'))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.COMPLETED)
        self.assertEqual(self.job.time_logs.count(), 2)

    def test_review_needs_note_and_admin_role(self):
        self.login(self.handyman)
        self.report()
        attempt = self.job.visit_attempts.get()
        for user in (self.handyman, self.customer, self.other):
            self.login(user)
            self.assertEqual(self.client.post(self.url('review_visit', attempt.pk), {'note': 'Reply'}).status_code, 403)
        self.login(self.admin)
        self.client.post(self.url('review_visit', attempt.pk), {'note': '  '})
        attempt.refresh_from_db()
        self.assertTrue(attempt.pending_review)

    def test_wrong_files_invalid_gps_and_empty_report_are_rejected(self):
        self.login(self.handyman)
        for extra in (
            {'note': '  '}, {'latitude': '91'}, {'accuracy': 'NaN'},
            {'photo': None}, {'photo': SimpleUploadedFile('bad.png', b'not a photo')},
            {'photo': image('GIF', 'fake.png')},
            {'photo': SimpleUploadedFile('large.png', image().read() + b'0' * (5 * 1024 * 1024))},
        ):
            if extra.get('photo', False) is None:
                result = self.client.post(self.url('customer_absent'), self.location(note='Missing photo'))
            else:
                result = self.report(**extra)
            self.assertEqual(result.status_code, 302)
            self.assertFalse(self.job.visit_attempts.exists())
        self.assertFalse(self.job.time_logs.exists())

    def test_closed_held_unscheduled_and_clocked_in_jobs_reject_visit_actions(self):
        self.login(self.handyman)
        for status in (Job.COMPLETED, Job.CANCELLED, Job.ON_HOLD):
            Job.objects.filter(pk=self.job.pk).update(status=status)
            self.client.post(self.url('on_my_way'))
            self.report()
            self.assertFalse(self.job.visit_attempts.exists())
        Job.objects.filter(pk=self.job.pk).update(status=Job.ASSIGNED, scheduled_start=None)
        self.client.post(self.url('on_my_way'))
        self.report()
        self.assertFalse(self.job.visit_attempts.exists())
        Job.objects.filter(pk=self.job.pk).update(scheduled_start=timezone.now())
        self.client.post(self.url('clock_in'), self.location())
        self.report()
        self.assertFalse(self.job.visit_attempts.exists())

    def test_owner_only_actions_post_only_and_safe_redirects(self):
        for action in ('on_my_way', 'cancel_travel', 'customer_absent', 'location_issue'):
            self.login(self.other)
            self.assertEqual(self.client.post(self.url(action)).status_code, 404)
            self.login(self.customer)
            self.assertEqual(self.client.post(self.url(action)).status_code, 403)
            self.login(self.handyman)
            self.assertEqual(self.client.get(self.url(action)).status_code, 405)
        self.assertFalse(self.job.visit_attempts.exists())
        result = self.client.post(self.url('on_my_way'), {'next': 'https://evil.example/'})
        self.assertRedirects(result, self.url('detail'), fetch_redirect_response=False)

    def test_photo_is_private_to_assigned_handyman_and_admin(self):
        self.login(self.handyman)
        self.report()
        attempt = self.job.visit_attempts.get()
        photo_url = self.url('visit_photo', attempt.pk)
        for user in (self.other, self.customer, self.other_customer):
            self.login(user)
            self.assertIn(self.client.get(photo_url).status_code, (403, 404))
        for user in (self.handyman, self.admin):
            self.login(user)
            response = self.client.get(photo_url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Cache-Control'], 'private, no-store')
            self.assertTrue(b''.join(response.streaming_content).startswith(b'\x89PNG'))
        # Development media serving must not bypass the protected view.
        self.client.logout()
        with override_settings(DEBUG=True):
            from config.urls import public_media
            from django.test import RequestFactory
            from django.http import Http404
            with self.assertRaises(Http404):
                public_media(RequestFactory().get(settings.MEDIA_URL + attempt.photo.name), attempt.photo.name)

    def test_location_warnings_are_deduplicated_validated_and_never_create_work_time(self):
        self.login(self.handyman)
        data = {'action': 'clock_in', 'reason': 'denied'}
        for _ in range(2):
            self.assertEqual(self.client.post(self.url('location_issue'), data).json(), {'recorded': True})
        self.assertEqual(self.job.location_issues.count(), 1)
        self.assertEqual(self.job.time_logs.count(), 0)
        self.assertEqual(self.client.post(self.url('location_issue'), {'action': 'clock_in', 'reason': 'untrusted'}).status_code, 400)
        self.assertEqual(self.client.post(self.url('location_issue'), {'action': 'clock_out', 'reason': 'denied'}).status_code, 409)
        self.job.location_issues.update(recorded_at=timezone.now() - timedelta(minutes=6))
        self.client.post(self.url('location_issue'), data)
        self.assertEqual(self.job.location_issues.count(), 2)
        self.assertEqual(Notification.objects.filter(recipient=self.admin, title='Visit location warning').count(), 2)
        self.client.post(self.url('clock_in'), self.location())
        log = self.job.time_logs.get()
        self.client.post(self.url('location_issue'), {'action': 'clock_out', 'reason': 'timeout'})
        self.client.post(self.url('clock_out'), {})  # bad POST: separate warning, still clocked in
        log.refresh_from_db()
        self.assertIsNone(log.clocked_out_at)
        self.assertEqual(self.job.location_issues.filter(action=VisitLocationIssue.CLOCK_OUT).count(), 2)
        self.login(self.admin)
        self.assertContains(self.admin_page(), 'Location permission denied')
        self.assertContains(self.admin_page(), 'Location request timed out')
        self.assertFalse(self.job.is_flagged)  # not a manual misconduct flag
        self.assertContains(self.client.get(reverse('accounts_admin:work_progress')), 'Location warning')

    def test_real_handyman_pages_have_actions_and_pending_review_message(self):
        self.login(self.handyman)
        assigned = reverse('dashboard:assigned_jobs') + f'?job=j{self.job.pk}'
        self.client.get(assigned)  # subscription onboarding may redirect once
        page = self.client.get(assigned)
        self.assertContains(page, "I'm on my way")
        self.assertContains(page, 'Customer not at home')
        self.assertContains(page, 'Get directions to the job')
        self.assertContains(page, 'data-location-action="clock_in"')
        self.report()
        page = self.client.get(assigned)
        self.assertContains(page, 'Unsuccessful visit awaiting review')
        self.assertNotContains(page, "I'm on site: clock in")
        self.login(self.admin)
        attempt = self.job.visit_attempts.get()
        self.client.post(self.url('review_visit', attempt.pk), {'note': 'Try again.'})
        self.login(self.handyman)
        self.client.post(self.url('clock_in'), self.location())
        self.client.post(self.url('clock_out'), self.location())
        page = self.client.get(reverse('dashboard:job_in_progress') + f'?job=j{self.job.pk}')
        self.assertContains(page, "I'm on my way")
        self.assertContains(page, 'Administrator instructions')
        self.assertContains(page, 'Customer not at home')

    def test_rescheduling_keeps_previous_attempt_and_review_on_old_job(self):
        from bookings.models import Appointment, ServiceRequest, ServiceRequestAssignment
        from bookings.services import (create_appointment_proposal, confirm_appointment,
                                       propose_reschedule, respond_to_appointment)
        from payments.models import Payment, Quotation

        sr = ServiceRequest.objects.create(customer=self.customer, status=ServiceRequest.STATUS_ASSIGNED,
                                           service_address='Test address')
        ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.handyman,
                                               status=ServiceRequestAssignment.STATUS_ACCEPTED)
        quote = Quotation.objects.create(request=sr, quotation_type=Quotation.LABOUR,
                                         work_description='Labour', total_amount=Decimal('100.00'),
                                         status=Quotation.ACCEPTED, created_by=self.admin)
        Payment.objects.create(quotation=quote, amount=quote.total_amount,
                               date_received=timezone.localdate(), method='bank_transfer',
                               recorded_by=self.admin)
        day = timezone.localdate()
        appointment = create_appointment_proposal(
            service_request=sr, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            day=day, slot=ServiceRequest.SLOT_MORNING, notes='', actor=self.admin)
        respond_to_appointment(appointment, self.customer, True)
        appointment = confirm_appointment(appointment, self.admin)
        self.job = Job.objects.get(service_request=sr)
        self.login(self.handyman)
        self.report()
        attempt = self.job.visit_attempts.get()
        appointment = propose_reschedule(appointment, day=day + timedelta(days=1),
                                         slot=ServiceRequest.SLOT_AFTERNOON, notes='Access arranged',
                                         actor=self.admin)
        respond_to_appointment(appointment, self.customer, True)
        confirm_appointment(appointment, self.admin)
        replacement = Job.objects.get(service_request=sr, status=Job.ASSIGNED)
        self.assertNotEqual(replacement.pk, self.job.pk)
        self.assertFalse(replacement.visit_attempts.exists())
        self.login(self.admin)
        progress = reverse('accounts_admin:work_progress')
        self.assertContains(self.client.get(progress), self.job.reference)
        cancelled = self.client.get(progress, {'status': Job.CANCELLED})
        self.assertContains(cancelled, self.job.reference)
        self.assertContains(cancelled, 'Visit review')
        self.assertNotContains(cancelled, replacement.reference)
        self.client.post(self.url('review_visit', attempt.pk), {'note': 'New appointment confirmed.'})
        self.assertNotContains(self.client.get(progress), self.job.reference)
        attempt.refresh_from_db()
        self.assertFalse(attempt.pending_review)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.CANCELLED)
        self.assertFalse(self.job.time_logs.exists())
        self.login(self.handyman)
        self.client.post(self.url('on_my_way', replacement.pk))
        self.assertFalse(replacement.visit_attempts.exists())
        with patch('django.utils.timezone.now', return_value=replacement.scheduled_start):
            self.client.post(self.url('on_my_way', replacement.pk))
        self.assertEqual(replacement.visit_attempts.get().status, VisitAttempt.TRAVELLING)

    def test_visit_actions_start_on_booked_local_date_not_slot_time(self):
        zone = ZoneInfo('Indian/Mauritius')
        booked = datetime(2026, 12, 27, 13, 0, tzinfo=zone)
        before = datetime(2026, 12, 26, 23, 59, tzinfo=zone)
        start_of_day = datetime(2026, 12, 27, 0, 0, tzinfo=zone)
        Job.objects.filter(pk=self.job.pk).update(scheduled_start=booked)
        self.login(self.handyman)
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=before):
            page = self.client.get(self.url('detail'))
            self.assertNotContains(page, "I'm on my way")
            self.assertNotContains(page, 'name="photo" accept="image/jpeg,image/png"')
            self.assertContains(page, '27 Dec 2026 (the booked date)')
            for status in (Job.ASSIGNED, Job.IN_PROGRESS):
                Job.objects.filter(pk=self.job.pk).update(status=status)
                self.client.post(self.url('on_my_way'))
                self.report()
                self.assertEqual(self.client.post(self.url('location_issue'), {
                    'action': 'absence', 'reason': 'denied',
                }).status_code, 409)
            self.assertFalse(self.job.visit_attempts.exists())
            self.assertFalse(self.job.location_issues.exists())
            self.assertFalse(Notification.objects.filter(title__in=[
                'Handyman on the way', 'Unsuccessful visit reported']).exists())
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=start_of_day):
            self.client.post(self.url('on_my_way'))
            self.report()
        self.assertEqual(self.job.visit_attempts.get().status, VisitAttempt.ABSENT)

    def test_early_clock_in_blocked_on_all_pages_and_direct_posts(self):
        zone = ZoneInfo('Indian/Mauritius')
        booked = datetime(2026, 12, 27, 13, 0, tzinfo=zone)
        before = datetime(2026, 12, 26, 23, 59, tzinfo=zone)
        Job.objects.filter(pk=self.job.pk).update(scheduled_start=booked)
        self.login(self.handyman)
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=before):
            assigned = reverse('dashboard:assigned_jobs') + f'?job=j{self.job.pk}'
            progress = reverse('dashboard:job_in_progress') + f'?job=j{self.job.pk}'
            self.client.get(assigned)  # subscription onboarding may redirect once
            for status, dashboard_url in ((Job.ASSIGNED, assigned), (Job.IN_PROGRESS, progress)):
                with self.subTest(status=status):
                    Job.objects.filter(pk=self.job.pk).update(status=status)
                    for path in (dashboard_url, self.url('detail')):
                        page = self.client.get(path)
                        self.assertContains(page, '27 Dec 2026 (the booked date)')
                        self.assertNotContains(page, 'data-location-action="clock_in"')
                    for data in (self.location(), {}):
                        response = self.client.post(self.url('clock_in'), data, follow=True)
                        self.assertContains(response, 'Clock-in is available from the booked date.')
                    self.assertEqual(self.client.post(self.url('location_issue'), {
                        'action': 'clock_in', 'reason': 'denied',
                    }).status_code, 409)
                    self.job.refresh_from_db()
                    self.assertEqual(self.job.status, status)
                    self.assertFalse(self.job.time_logs.exists())
                    self.assertFalse(self.job.location_issues.exists())

    def test_clock_in_allowed_on_booked_local_date_and_later(self):
        zone = ZoneInfo('Indian/Mauritius')
        booked = datetime(2026, 12, 27, 13, 0, tzinfo=zone)
        start_of_day = booked.replace(hour=0)
        Job.objects.filter(pk=self.job.pk).update(scheduled_start=booked)
        self.login(self.handyman)
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=start_of_day):
            self.assertContains(self.client.get(self.url('detail')), 'data-location-action="clock_in"')
            self.client.post(self.url('clock_in'), self.location())
            first = self.job.time_logs.get()
            self.assertEqual(first.arrived_at, start_of_day)
            self.job.refresh_from_db()
            self.assertEqual(self.job.status, Job.IN_PROGRESS)
            self.client.post(self.url('clock_out'), self.location())
        later = start_of_day + timedelta(days=1)
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=later):
            self.client.post(self.url('clock_in'), self.location())
        self.assertEqual(self.job.time_logs.count(), 2)
        self.assertEqual(self.job.time_logs.get(clocked_out_at__isnull=True).arrived_at, later)

    def test_existing_early_active_visit_can_still_clock_out(self):
        zone = ZoneInfo('Indian/Mauritius')
        now = datetime(2026, 12, 26, 12, 0, tzinfo=zone)
        Job.objects.filter(pk=self.job.pk).update(
            scheduled_start=now + timedelta(days=1), status=Job.IN_PROGRESS)
        log = TimeLog.objects.create(job=self.job, arrived_at=now - timedelta(minutes=30))
        self.login(self.handyman)
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=now):
            progress = reverse('dashboard:job_in_progress') + f'?job=j{self.job.pk}'
            self.client.get(progress)
            for path in (progress, self.url('detail')):
                self.assertContains(self.client.get(path), 'data-location-action="clock_out"')
            self.client.post(self.url('clock_out'), self.location())
            log.refresh_from_db()
            self.assertEqual(log.clocked_out_at, now)
            self.assertEqual(self.job.time_logs.count(), 1)

    def test_expired_travel_is_not_current_and_new_departure_can_be_recorded(self):
        zone = ZoneInfo('Indian/Mauritius')
        day = datetime(2026, 12, 27, 23, 59, tzinfo=zone)
        tomorrow = day + timedelta(minutes=1)
        Job.objects.filter(pk=self.job.pk).update(scheduled_start=day)
        self.login(self.handyman)
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=day):
            self.client.post(self.url('on_my_way'))
        old = self.job.visit_attempts.get()
        with timezone.override(zone), patch('django.utils.timezone.now', return_value=tomorrow):
            self.login(self.customer)
            page = self.client.get(self.url('detail'))
            self.assertNotContains(page, 'Your professional is on the way')
            self.assertContains(page, 'Travel update expired')
            old.refresh_from_db()
            self.assertEqual(old.status, VisitAttempt.TRAVELLING)  # rendering is read-only
            self.login(self.handyman)
            self.assertContains(self.client.get(self.url('detail')), "I'm on my way")
            self.client.post(self.url('on_my_way'))
            old.refresh_from_db()
            self.assertEqual(old.status, VisitAttempt.EXPIRED)
            self.assertIsNone(old.withdrawn_at)
            new = self.job.visit_attempts.get(status=VisitAttempt.TRAVELLING)
            self.client.post(self.url('clock_in'), self.location())
            new.refresh_from_db()
            self.assertEqual(new.status, VisitAttempt.ARRIVED)
            self.assertIsNotNone(new.time_log_id)
        old.refresh_from_db()
        self.assertIsNone(old.time_log_id)

    def test_stale_departures_are_not_attached_to_direct_arrival_or_absence(self):
        yesterday = timezone.now() - timedelta(days=1)
        old = VisitAttempt.objects.create(job=self.job, departed_at=yesterday)
        self.login(self.handyman)
        self.client.post(self.url('clock_in'), self.location())
        old.refresh_from_db()
        self.assertEqual(old.status, VisitAttempt.EXPIRED)
        self.assertIsNone(old.time_log_id)
        self.client.post(self.url('clock_out'), self.location())
        old2 = VisitAttempt.objects.create(job=self.job, departed_at=yesterday)
        self.report()
        old2.refresh_from_db()
        self.assertEqual(old2.status, VisitAttempt.EXPIRED)
        self.assertIsNone(self.job.visit_attempts.get(status=VisitAttempt.ABSENT).departed_at)
        self.assertEqual(self.job.time_logs.count(), 1)

    def test_legacy_premature_departure_is_not_shown_as_current(self):
        Job.objects.filter(pk=self.job.pk).update(scheduled_start=timezone.now() + timedelta(days=3))
        old = VisitAttempt.objects.create(job=self.job, departed_at=timezone.now())
        self.login(self.customer)
        page = self.client.get(self.url('detail'))
        self.assertNotContains(page, 'Your professional is on the way')
        self.assertContains(page, 'Travel update expired')
        self.login(self.handyman)
        self.client.post(self.url('cancel_travel'))
        old.refresh_from_db()
        self.assertEqual(old.status, VisitAttempt.EXPIRED)
        self.assertEqual(Notification.objects.filter(title='Travel update cancelled').count(), 0)

    def test_expired_travel_does_not_block_completion(self):
        self.login(self.handyman)
        self.client.post(self.url('clock_in'), self.location())
        self.client.post(self.url('clock_out'), self.location())
        old = VisitAttempt.objects.create(job=self.job, departed_at=timezone.now() - timedelta(days=1))
        self.client.post(self.url('complete'), {'completion_notes': 'Finished.'})
        old.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(old.status, VisitAttempt.EXPIRED)
        self.assertEqual(self.job.status, Job.COMPLETED)

    def test_archived_cancelled_pending_review_remains_discoverable(self):
        from archive.models import ArchiveEntry
        from archive.services import unarchive
        self.login(self.handyman)
        self.report()
        attempt = self.job.visit_attempts.get()
        Job.objects.filter(pk=self.job.pk).update(status=Job.CANCELLED)
        ArchiveEntry.objects.create(kind=ArchiveEntry.JOBS, object_id=self.job.pk,
                                    archived_at=timezone.now())
        self.login(self.admin)
        progress = reverse('accounts_admin:work_progress')
        page = self.client.get(progress)
        self.assertContains(page, self.job.reference)
        self.assertContains(page, 'Unarchive to review')
        self.assertContains(self.admin_page(), 'Unarchive this job')
        self.client.post(self.url('review_visit', attempt.pk), {'note': 'Cancel.'})
        attempt.refresh_from_db()
        self.assertTrue(attempt.pending_review)
        self.job.refresh_from_db()
        unarchive(ArchiveEntry.JOBS, self.job, self.admin)
        self.client.post(self.url('review_visit', attempt.pk), {'note': 'Cancel.'})
        self.assertNotContains(self.client.get(progress), self.job.reference)
