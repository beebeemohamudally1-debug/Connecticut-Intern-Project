from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from jobs.models import Job, TimeLog, VisitAttempt
from notifications.models import Notification

from .models import Appointment, AppointmentEvent, RescheduleRequest, ServiceRequest, ServiceRequestAssignment
from .rescheduling import (answer_reschedule, open_request, panel_for, request_reschedule, why_not,
                           withdraw_reschedule)

User = get_user_model()
MORNING, AFTERNOON = ServiceRequest.SLOT_MORNING, ServiceRequest.SLOT_AFTERNOON


class RescheduleTests(TestCase):
    def setUp(self):
        mk = lambda name, role, **kw: User.objects.create_user(
            username=name, email=f'{name}@e.com', password='x12345678', role=role, **kw)
        self.customer, self.handyman = mk('rc', 'customer'), mk('rh', 'handyman')
        self.other_customer, self.admin = mk('rc2', 'customer'), mk('ra', 'admin', is_staff=True)
        self.sr = ServiceRequest.objects.create(customer=self.customer, problem_description='Leak',
                                                status=ServiceRequest.STATUS_BOOKED)
        self.day = timezone.localdate() + timedelta(days=5)
        self.new_day = timezone.localdate() + timedelta(days=9)
        self.appt = Appointment.objects.create(
            service_request=self.sr, handyman=self.handyman, appointment_type=Appointment.TYPE_SERVICE,
            appointment_date=self.day, time_slot=MORNING, status=Appointment.STATUS_CONFIRMED,
            customer_response=Appointment.CUSTOMER_ACCEPTED)
        ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=self.handyman,
                                                status=ServiceRequestAssignment.STATUS_ACCEPTED,
                                                responded_at=timezone.now())
        self.job = Job.objects.create(
            service_request=self.sr, customer=self.customer, handyman=self.handyman, service_name='Plumbing',
            description='Leak', address='x', due_date=self.day, scheduled_start=timezone.now() + timedelta(days=5))

    def titles(self, user):
        return list(Notification.objects.filter(recipient=user).values_list('title', flat=True))

    def ask(self, user=None, day=None, slot=AFTERNOON, reason=''):
        return request_reschedule(self.appt, user or self.customer, day or self.new_day, slot, reason)

    # ---- asking
    def test_customer_asks_and_the_handyman_is_told(self):
        rr = self.ask(reason='Away that day')
        self.assertEqual((rr.status, rr.old_date, rr.new_date), ('pending', self.day, self.new_day))
        self.assertIn('Request to reschedule', self.titles(self.handyman))
        self.assertIn('Reschedule requested', self.titles(self.admin))
        self.assertEqual(self.titles(self.customer), [])
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.appointment_date, self.day)          # nothing moves until the other side accepts

    def test_handyman_asks_and_the_customer_is_told(self):
        self.ask(self.handyman)
        self.assertIn('Request to reschedule', self.titles(self.customer))
        self.assertEqual(self.titles(self.handyman), [])

    def test_outsiders_and_admin_cannot_ask(self):
        for user in (self.other_customer, self.admin):
            with self.subTest(user=user.username), self.assertRaises(ValidationError):
                self.ask(user)

    def test_only_a_confirmed_service_visit(self):
        for status in (Appointment.STATUS_PENDING, Appointment.STATUS_CANCELLED, Appointment.STATUS_COMPLETED):
            with self.subTest(status=status):
                Appointment.objects.filter(pk=self.appt.pk).update(status=status)
                self.appt.refresh_from_db()
                with self.assertRaises(ValidationError):
                    self.ask()
        Appointment.objects.filter(pk=self.appt.pk).update(status='confirmed', appointment_type='inspection')
        self.appt.refresh_from_db()
        with self.assertRaises(ValidationError):
            self.ask()

    def test_not_once_the_work_has_started(self):
        for status in (Job.IN_PROGRESS, Job.ON_HOLD, Job.COMPLETED):
            with self.subTest(status=status):
                Job.objects.filter(pk=self.job.pk).update(status=status)
                self.assertTrue(why_not(self.appt))
                with self.assertRaises(ValidationError):
                    self.ask()
        Job.objects.filter(pk=self.job.pk).update(status=Job.ASSIGNED)
        VisitAttempt.objects.create(job=self.job, status=VisitAttempt.TRAVELLING)
        self.assertIn('work has started', why_not(self.appt))
        VisitAttempt.objects.all().update(status=VisitAttempt.ABSENT, reviewed_at=timezone.now())   # reviewed
        self.assertEqual(why_not(self.appt), '')

    def test_not_when_the_date_has_passed_or_request_closed(self):
        Appointment.objects.filter(pk=self.appt.pk).update(appointment_date=timezone.localdate() - timedelta(days=1))
        self.appt.refresh_from_db()
        with self.assertRaises(ValidationError):
            self.ask()
        Appointment.objects.filter(pk=self.appt.pk).update(appointment_date=self.day)
        ServiceRequest.objects.filter(pk=self.sr.pk).update(status='cancelled')
        self.appt.refresh_from_db()
        with self.assertRaises(ValidationError):
            self.ask()

    def test_bad_dates_and_slots(self):
        past, far = timezone.localdate() - timedelta(days=1), timezone.localdate() + timedelta(days=200)
        for day, slot in ((past, AFTERNOON), (far, AFTERNOON), (self.new_day, 'night'), (self.day, MORNING)):
            with self.subTest(day=day, slot=slot), self.assertRaises(ValidationError):
                self.ask(day=day, slot=slot)

    def test_reason_length(self):
        with self.assertRaises(ValidationError):
            self.ask(reason='x' * 301)

    def test_one_open_request_at_a_time(self):
        self.ask()
        for user in (self.customer, self.handyman):
            with self.assertRaises(ValidationError):
                self.ask(user, day=self.new_day + timedelta(days=1))
        self.assertEqual(RescheduleRequest.objects.filter(status='pending').count(), 1)

    def test_slot_must_be_free_for_the_handyman(self):
        other = ServiceRequest.objects.create(customer=self.other_customer, problem_description='B',
                                              status=ServiceRequest.STATUS_BOOKED)
        Appointment.objects.create(service_request=other, handyman=self.handyman, appointment_date=self.new_day,
                                   time_slot=AFTERNOON, status='confirmed', customer_response='accepted')
        for user in (self.customer, self.handyman):
            with self.subTest(user=user.username), self.assertRaises(ValidationError):
                self.ask(user)

    # ---- answering
    def test_accept_moves_the_visit_and_the_job_with_no_admin_step(self):
        rr = self.ask(self.handyman, reason='Van broke down')
        answer_reschedule(rr, self.customer, True)
        self.appt.refresh_from_db(); self.job.refresh_from_db(); rr.refresh_from_db()
        self.assertEqual((self.appt.appointment_date, self.appt.time_slot, self.appt.status),
                         (self.new_day, AFTERNOON, 'confirmed'))
        self.assertEqual(self.job.due_date, self.new_day)
        self.assertEqual(rr.status, 'accepted')
        self.sr.refresh_from_db()
        self.assertEqual(self.sr.status, ServiceRequest.STATUS_BOOKED)
        self.assertTrue(AppointmentEvent.objects.filter(appointment=self.appt, event_type='reschedule_accepted').exists())
        for user in (self.customer, self.handyman):
            self.assertIn('Visit rescheduled', self.titles(user))
        self.assertIn('Visit rescheduled', self.titles(self.admin))

    def test_decline_changes_nothing_and_tells_the_asker(self):
        rr = self.ask()
        answer_reschedule(rr, self.handyman, False)
        self.appt.refresh_from_db()
        self.assertEqual((self.appt.appointment_date, self.appt.time_slot), (self.day, MORNING))
        self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'declined')
        self.assertIn('Reschedule declined', self.titles(self.customer))
        self.ask()                                          # either side can ask again after a decline

    def test_the_asker_and_outsiders_cannot_answer(self):
        rr = self.ask()
        for user in (self.customer, self.other_customer, self.admin):
            with self.subTest(user=user.username), self.assertRaises(ValidationError):
                answer_reschedule(rr, user, True)

    def test_cannot_answer_twice(self):
        rr = self.ask()
        answer_reschedule(rr, self.handyman, False)
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)

    def test_accept_fails_when_the_handyman_has_since_been_booked_there(self):
        rr = self.ask()
        other = ServiceRequest.objects.create(customer=self.other_customer, problem_description='B',
                                              status=ServiceRequest.STATUS_BOOKED)
        Appointment.objects.create(service_request=other, handyman=self.handyman, appointment_date=self.new_day,
                                   time_slot=AFTERNOON, status='confirmed', customer_response='accepted')
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.appointment_date, self.day)

    def test_request_closes_when_the_administrator_changes_the_visit(self):
        rr = self.ask()
        Appointment.objects.filter(pk=self.appt.pk).update(time_slot=AFTERNOON, appointment_date=self.day)
        self.appt.refresh_from_db()
        self.assertIsNone(open_request(self.appt))
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)
        self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'lapsed')

    def test_request_closes_when_work_starts(self):
        rr = self.ask()
        Job.objects.filter(pk=self.job.pk).update(status=Job.IN_PROGRESS)
        self.assertIsNone(open_request(self.appt))
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)

    def test_asker_can_withdraw_but_not_the_other_side(self):
        rr = self.ask()
        with self.assertRaises(ValidationError):
            withdraw_reschedule(rr, self.handyman)
        withdraw_reschedule(rr, self.customer)
        self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'withdrawn')
        self.assertIn('Reschedule request withdrawn', self.titles(self.handyman))
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)

    def test_a_stale_request_makes_way_for_a_new_one(self):
        self.ask()
        Appointment.objects.filter(pk=self.appt.pk).update(time_slot=AFTERNOON)
        self.appt.refresh_from_db()
        rr = request_reschedule(self.appt, self.handyman, self.new_day, MORNING, '')
        self.assertEqual(RescheduleRequest.objects.filter(status='pending').count(), 1)
        self.assertEqual(RescheduleRequest.objects.filter(status='lapsed').count(), 1)
        self.assertEqual(open_request(self.appt).pk, rr.pk)

    def test_new_date_gets_its_own_work_reminder(self):
        from .models import WorkReminder
        from .reminders import send_work_reminders
        rr = self.ask()
        answer_reschedule(rr, self.handyman, True)
        self.assertEqual(send_work_reminders(today=self.day - timedelta(days=1)), [])      # nothing for the old date
        sent = send_work_reminders(today=self.new_day - timedelta(days=1))                 # one for the new date
        self.assertEqual([(r.pk, d) for r, d in sent], [(self.sr.pk, self.new_day)])
        self.assertEqual(WorkReminder.objects.get().work_date, self.new_day)

    def test_history_reads_the_new_date_and_a_decline_is_not_a_move(self):
        from .stages import _visit_days
        answer_reschedule(self.ask(), self.handyman, True)
        events = list(self.appt.events.order_by('pk'))
        self.assertEqual(events[-1].event_type, AppointmentEvent.RESCHEDULE_ACCEPTED)
        self.assertEqual(dict((e.pk, d) for e, d in _visit_days(self.appt, events))[events[-1].pk], self.new_day)
        self.appt.refresh_from_db()
        later = self.new_day + timedelta(days=1)
        answer_reschedule(request_reschedule(self.appt, self.customer, later, MORNING, ''), self.handyman, False)
        events = list(self.appt.events.order_by('pk'))
        self.assertEqual(events[-1].event_type, AppointmentEvent.RESCHEDULE_DECLINED)
        self.assertEqual(dict((e.pk, d) for e, d in _visit_days(self.appt, events))[events[-1].pk], self.new_day)

    def test_admin_history_text(self):
        from accounts.admin_appointments import _history
        answer_reschedule(self.ask(), self.handyman, True)
        self.appt.refresh_from_db()
        answer_reschedule(request_reschedule(self.appt, self.customer, self.new_day + timedelta(days=1), MORNING, ''),
                          self.handyman, False)
        labels = [step['label'] for step in _history(self.appt)]
        self.assertTrue(any(l.startswith('Visit moved by agreement') for l in labels))
        self.assertTrue(any(l.startswith('Move request declined') for l in labels))
        self.assertFalse(any('Alternative proposed' in l for l in labels))

    def test_a_request_closed_by_an_admin_change_cannot_come_back(self):
        rr = self.ask()
        self.appt.time_slot = AFTERNOON                     # the admin moves the visit
        self.appt.save()
        self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'lapsed')
        self.appt.time_slot = MORNING                       # ... and back to the original time
        self.appt.save()
        self.assertIsNone(open_request(self.appt))
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.appointment_date, self.day)

    def test_cancelling_the_visit_closes_the_request(self):
        rr = self.ask()
        self.appt.status = Appointment.STATUS_CANCELLED
        self.appt.save()
        self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'lapsed')

    def test_handyman_links_open_the_job_and_admins_hear_of_a_withdrawal(self):
        rr = self.ask()
        link = Notification.objects.filter(recipient=self.handyman).latest('pk').url
        self.assertEqual(link, reverse('bookings:reschedule_open', args=[self.appt.pk]))
        self.client.force_login(self.handyman)
        self.assertRedirects(self.client.get(link), reverse('dashboard:assigned_jobs') + f'?job=j{self.job.pk}',
                             fetch_redirect_response=False)
        withdraw_reschedule(rr, self.customer)
        self.assertEqual(Notification.objects.filter(recipient=self.admin, title='Reschedule request withdrawn').count(), 1)
        rr = request_reschedule(self.appt, self.handyman, self.new_day, AFTERNOON, '')
        answer_reschedule(rr, self.customer, True)

    def test_the_link_opens_the_right_job_not_the_first(self):
        other_sr = ServiceRequest.objects.create(customer=self.other_customer, problem_description='Other',
                                                 status=ServiceRequest.STATUS_BOOKED)
        ServiceRequestAssignment.objects.create(service_request=other_sr, handyman=self.handyman,
                                                status=ServiceRequestAssignment.STATUS_ACCEPTED,
                                                responded_at=timezone.now() + timedelta(days=1))   # listed first
        Job.objects.create(service_request=other_sr, customer=self.other_customer, handyman=self.handyman,
                           service_name='Roofing', description='Other', address='y', due_date=self.day)
        self.ask()
        link = Notification.objects.filter(recipient=self.handyman).latest('pk').url
        self.client.force_login(self.handyman)
        page = self.client.get(link, follow=True)
        self.assertEqual(page.context['current'].job.pk, self.job.pk)
        self.assertContains(page, 'asks to move this visit')

    def test_an_old_link_still_opens_the_new_job_after_the_visit_is_moved(self):
        self.ask()
        old_link = Notification.objects.filter(recipient=self.handyman).latest('pk').url
        Job.objects.filter(pk=self.job.pk).update(status=Job.CANCELLED)          # the admin moved the visit ...
        new_job = Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman,
                                     service_name='Plumbing', description='Leak', address='x', due_date=self.day)
        self.client.force_login(self.handyman)
        self.assertRedirects(self.client.get(old_link), reverse('dashboard:assigned_jobs') + f'?job=j{new_job.pk}',
                             fetch_redirect_response=False)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(old_link).status_code, 302)               # customers go to Appointments
        self.client.force_login(self.other_customer)
        self.assertEqual(self.client.get(old_link).status_code, 403)

    def test_an_old_jobs_absence_report_does_not_close_the_new_request(self):
        old_job = self.job
        VisitAttempt.objects.create(job=old_job, status=VisitAttempt.ABSENT)     # reported, not yet reviewed
        Job.objects.filter(pk=old_job.pk).update(status=Job.CANCELLED)           # the admin moves the visit
        new_job = Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman,
                                     service_name='Plumbing', description='Leak', address='x', due_date=self.day)
        rr = self.ask()                                                          # a new request on the new job
        attempt = old_job.visit_attempts.get()
        attempt.reviewed_at = timezone.now()                                     # the admin reviews the old report
        attempt.save()
        old_job.refresh_from_db()
        old_job.save()                                                           # saving the old job changes nothing
        self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'pending')
        answer_reschedule(rr, self.handyman, True)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.appointment_date, self.new_day)
        self.assertEqual(new_job.status, Job.ASSIGNED)

    def test_waiting_absence_report_leaves_the_decision_to_the_admin(self):
        attempt = VisitAttempt.objects.create(job=self.job, status=VisitAttempt.ABSENT)
        self.assertIn('admin', why_not(self.appt))
        with self.assertRaises(ValidationError):
            self.ask()
        self.assertIsNone(panel_for(self.appt, self.customer))
        attempt.reviewed_at = timezone.now()
        attempt.save()
        self.assertEqual(why_not(self.appt), '')

    def test_open_request_closes_when_an_absence_is_reported(self):
        rr = self.ask()
        attempt = VisitAttempt.objects.create(job=self.job, status=VisitAttempt.ABSENT)
        self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'lapsed')       # saved as closed
        self.assertIsNone(open_request(self.appt))
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)
        attempt.reviewed_at = timezone.now()                                              # the admin reviews it
        attempt.save()
        self.assertIsNone(open_request(self.appt))
        with self.assertRaises(ValidationError):
            answer_reschedule(rr, self.handyman, True)
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.appointment_date, self.day)

    def test_open_request_closes_for_good_when_travel_or_work_starts(self):
        for how in ('travel', 'job'):
            with self.subTest(how=how):
                RescheduleRequest.objects.all().delete()
                Job.objects.filter(pk=self.job.pk).update(status=Job.ASSIGNED)
                VisitAttempt.objects.all().delete()
                rr = self.ask()
                if how == 'travel':
                    VisitAttempt.objects.create(job=self.job, status=VisitAttempt.TRAVELLING)
                else:
                    self.job.refresh_from_db()
                    self.job.status = Job.IN_PROGRESS
                    self.job.save()
                self.assertEqual(RescheduleRequest.objects.get(pk=rr.pk).status, 'lapsed')

    # ---- pages
    def test_panel_shows_the_right_buttons(self):
        mine = panel_for(self.appt, self.customer)
        self.assertTrue(mine['can_ask'])
        self.assertIsNone(panel_for(self.appt, self.other_customer))
        self.assertIsNone(panel_for(self.appt, self.admin))
        self.ask()
        self.assertTrue(panel_for(self.appt, self.customer)['mine'])
        self.assertTrue(panel_for(self.appt, self.handyman)['can_answer'])

    def test_customer_appointments_page_flow(self):
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_portal:appointments'))
        self.assertContains(page, 'Ask to reschedule')
        response = self.client.post(reverse('bookings:reschedule_ask', args=[self.appt.pk]),
                                    {'date': self.new_day.isoformat(), 'slot': AFTERNOON, 'reason': 'Away',
                                     'next': reverse('customer_portal:appointments')}, follow=True)
        self.assertContains(response, 'You asked to move this visit')
        self.assertContains(response, 'Withdraw request')
        rr = RescheduleRequest.objects.get()
        self.client.force_login(self.handyman)
        page = self.client.get(reverse('dashboard:assigned_jobs'))
        self.assertContains(page, 'asks to move this visit')
        self.assertContains(page, 'Accept new time')
        self.client.post(reverse('bookings:reschedule_answer', args=[rr.pk]), {'action': 'accept'})
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.appointment_date, self.new_day)

    def test_views_reject_outsiders_and_bad_input(self):
        self.client.force_login(self.other_customer)
        self.assertEqual(self.client.post(reverse('bookings:reschedule_ask', args=[self.appt.pk]),
                                          {'date': self.new_day.isoformat(), 'slot': AFTERNOON}).status_code, 403)
        self.client.force_login(self.customer)
        response = self.client.post(reverse('bookings:reschedule_ask', args=[self.appt.pk]),
                                    {'date': 'nope', 'slot': AFTERNOON}, follow=True)
        self.assertContains(response, 'Choose a valid date.')
        self.assertEqual(RescheduleRequest.objects.count(), 0)
        self.assertEqual(self.client.get(reverse('bookings:reschedule_ask', args=[self.appt.pk])).status_code, 405)
        rr = self.ask()
        self.client.force_login(self.other_customer)
        self.assertEqual(self.client.post(reverse('bookings:reschedule_answer', args=[rr.pk]),
                                          {'action': 'accept'}).status_code, 403)

    def test_next_must_stay_on_this_site(self):
        self.client.force_login(self.customer)
        response = self.client.post(reverse('bookings:reschedule_ask', args=[self.appt.pk]),
                                    {'date': self.new_day.isoformat(), 'slot': AFTERNOON,
                                     'next': 'https://evil.example/x'})
        self.assertNotIn('evil.example', response['Location'])
