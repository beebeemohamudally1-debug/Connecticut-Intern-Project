from datetime import datetime, timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from jobs.models import Job
from notifications.models import Notification

from .models import Appointment, ServiceRequest, ServiceRequestAssignment, WorkReminder
from .reminders import send_work_reminders

User = get_user_model()


class ReminderTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username='c', email='c@e.com', password='x12345678', role='customer')
        self.handyman = User.objects.create_user(username='h', email='h@e.com', password='x12345678', role='handyman')
        self.sr = ServiceRequest.objects.create(customer=self.customer, problem_description='Leak')
        self.today = timezone.localdate()
        self.tomorrow = self.today + timedelta(days=1)

    def appointment(self, day, status=Appointment.STATUS_CONFIRMED):
        return Appointment.objects.create(service_request=self.sr, handyman=self.handyman, appointment_date=day,
                                          time_slot='morning', status=status, appointment_type='service')

    def test_reminds_both_once(self):
        self.appointment(self.tomorrow)
        self.assertEqual(len(send_work_reminders()), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.customer).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.handyman).count(), 1)
        self.assertEqual(send_work_reminders(), [])
        self.assertEqual(Notification.objects.count(), 2)

    def test_only_confirmed_appointments(self):
        self.appointment(self.tomorrow, status=Appointment.STATUS_PENDING)
        self.assertEqual(send_work_reminders(), [])

    def test_other_days_not_reminded(self):
        self.appointment(self.today + timedelta(days=3))
        self.assertEqual(send_work_reminders(), [])

    def test_cancelled_request_not_reminded(self):
        self.appointment(self.tomorrow)
        self.sr.status = ServiceRequest.STATUS_CANCELLED
        self.sr.save()
        self.assertEqual(send_work_reminders(), [])

    def test_job_and_appointment_same_day_one_reminder(self):
        self.appointment(self.tomorrow)
        start = timezone.make_aware(datetime.combine(self.tomorrow, datetime.min.time())) + timedelta(hours=9)
        Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman,
                           status=Job.ASSIGNED, scheduled_start=start)
        self.assertEqual(len(send_work_reminders()), 1)
        self.assertEqual(Notification.objects.count(), 2)

    def test_job_without_appointment(self):
        start = timezone.make_aware(datetime.combine(self.tomorrow, datetime.min.time())) + timedelta(hours=9)
        Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman,
                           status=Job.ASSIGNED, scheduled_start=start)
        self.assertEqual(len(send_work_reminders()), 1)

    def test_started_job_not_reminded(self):
        start = timezone.make_aware(datetime.combine(self.tomorrow, datetime.min.time())) + timedelta(hours=9)
        Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.handyman,
                           status=Job.IN_PROGRESS, scheduled_start=start)
        self.assertEqual(send_work_reminders(), [])

    @override_settings(WORK_REMINDER_DAYS_BEFORE=2)
    def test_setting_changes_lead_time(self):
        appt = self.appointment(self.tomorrow)
        self.assertEqual(send_work_reminders(), [])          # tomorrow is not two days out
        appt.appointment_date = self.today + timedelta(days=2)
        appt.save()
        self.assertEqual(len(send_work_reminders()), 1)

    @override_settings(WORK_REMINDER_DAYS_BEFORE='soon')
    def test_bad_setting_falls_back(self):
        self.appointment(self.tomorrow)
        self.assertEqual(len(send_work_reminders()), 1)

    def test_commands(self):
        self.appointment(self.tomorrow)
        call_command('send_work_reminders', stdout=StringIO())
        self.assertEqual(WorkReminder.objects.count(), 1)
        call_command('run_daily_tasks', stdout=StringIO(), stderr=StringIO())
        self.assertEqual(WorkReminder.objects.count(), 1)


class EdgeCaseTests(TestCase):
    """Started jobs, rescheduling, reassignment and cancellation, through the real scheduling services."""

    def setUp(self):
        from . import services
        self.services = services
        self.customer = User.objects.create_user(username='c', email='c@e.com', password='x12345678', role='customer',
                                                 first_name='Cora')
        self.h1 = User.objects.create_user(username='h1', email='h1@e.com', password='x12345678', role='handyman',
                                           first_name='Hari')
        self.h2 = User.objects.create_user(username='h2', email='h2@e.com', password='x12345678', role='handyman',
                                           first_name='Hugo')
        self.admin = User.objects.create_user(username='a', email='a@e.com', password='x12345678', role='admin',
                                              is_staff=True, is_superuser=True)
        self.sr = ServiceRequest.objects.create(customer=self.customer, problem_description='Leak',
                                                status=ServiceRequest.STATUS_ASSIGNED)
        for h in (self.h1, self.h2):
            ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=h,
                                                    status=ServiceRequestAssignment.STATUS_ACCEPTED)
        self.today = timezone.localdate()
        self.d1 = self.today + timedelta(days=1)
        self.d3 = self.today + timedelta(days=3)

    def confirmed_job(self, handyman=None, day=None):
        day = day or self.d1
        appt = Appointment.objects.create(
            service_request=self.sr, handyman=handyman or self.h1, appointment_date=day, time_slot='morning',
            appointment_type='service', status=Appointment.STATUS_PENDING, customer_response='accepted')
        return appt, self.confirm(appt)

    def confirm(self, appt):
        """What confirm_appointment does to the records, without its payment and acceptance preconditions
        (those are tested with that service): the appointment is confirmed and the job is created or moved."""
        appt.status = Appointment.STATUS_CONFIRMED
        appt.save()
        job = Job.objects.filter(service_request=self.sr).exclude(status=Job.CANCELLED).first()
        if job is None:
            job = Job.objects.create(service_request=self.sr, customer=self.customer, handyman=appt.handyman,
                                     service_name='Leak', description='Leak', address='1 Road',
                                     scheduled_start=self.services._slot_start(appt), due_date=appt.appointment_date)
        return job

    def count(self, user):
        return Notification.objects.filter(recipient=user, title__startswith='Reminder').count()

    def test_normal_flow_reminds_once(self):
        self.confirmed_job()
        self.assertEqual(len(send_work_reminders()), 1)
        self.assertEqual((self.count(self.customer), self.count(self.h1)), (1, 1))

    def test_started_or_finished_job_is_not_reminded(self):
        for status in (Job.IN_PROGRESS, Job.ON_HOLD, Job.COMPLETED):
            WorkReminder.objects.all().delete()
            Job.objects.all().delete()
            Appointment.objects.all().delete()
            appt, job = self.confirmed_job()
            Job.objects.filter(pk=job.pk).update(status=status)
            self.assertEqual(send_work_reminders(), [], status)
        self.assertEqual(Notification.objects.filter(title__startswith='Reminder').count(), 0)

    def test_reschedule_before_the_reminder(self):
        appt, job = self.confirmed_job()
        self.services.propose_reschedule(appt, day=self.d3, slot='afternoon', notes='', actor=self.admin)
        self.assertEqual(send_work_reminders(), [])                   # pending again, old job cancelled
        appt.refresh_from_db()
        appt.customer_response = 'accepted'
        self.confirm(appt)
        self.assertEqual(send_work_reminders(), [])                   # new date is three days out, not tomorrow
        sent = send_work_reminders(today=self.d3 - timedelta(days=1))
        self.assertEqual(len(sent), 1)
        message = Notification.objects.filter(recipient=self.customer, title__startswith='Reminder').get().message
        self.assertIn(f'{self.d3:%d %b %Y}', message)
        self.assertIn('Afternoon', message)

    def test_reschedule_after_the_reminder_reminds_for_the_new_date_only(self):
        appt, job = self.confirmed_job()
        send_work_reminders()                                         # reminded for d1
        self.services.propose_reschedule(appt, day=self.d3, slot='morning', notes='', actor=self.admin)
        appt.refresh_from_db()
        appt.customer_response = 'accepted'
        self.confirm(appt)
        self.assertEqual(send_work_reminders(), [])                   # d1 has no work any more
        self.assertEqual(len(send_work_reminders(today=self.d3 - timedelta(days=1))), 1)
        self.assertEqual(WorkReminder.objects.count(), 2)
        self.assertEqual((self.count(self.customer), self.count(self.h1)), (2, 2))
        self.assertEqual(send_work_reminders(today=self.d3 - timedelta(days=1)), [])

    def test_confirmed_appointment_with_a_cancelled_job_is_not_reminded(self):
        appt, job = self.confirmed_job()
        Job.objects.filter(pk=job.pk).update(status=Job.CANCELLED)       # appointment still says confirmed
        self.assertEqual(send_work_reminders(), [])
        self.assertEqual(Notification.objects.filter(title__startswith='Reminder').count(), 0)

    def test_a_new_job_after_a_cancelled_one_is_reminded(self):
        appt, job = self.confirmed_job()
        Job.objects.filter(pk=job.pk).update(status=Job.CANCELLED)
        Job.objects.create(service_request=self.sr, customer=self.customer, handyman=self.h1, service_name='Leak',
                           description='Leak', address='1 Road', scheduled_start=job.scheduled_start,
                           due_date=self.d1, status=Job.ASSIGNED)
        self.assertEqual(len(send_work_reminders()), 1)

    def test_rescheduled_appointment_with_started_job_cannot_exist(self):
        appt, job = self.confirmed_job()
        Job.objects.filter(pk=job.pk).update(status=Job.IN_PROGRESS)
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.services.propose_reschedule(appt, day=self.d3, slot='morning', notes='', actor=self.admin)

    def test_cancelled_appointment_is_not_reminded(self):
        appt, job = self.confirmed_job()
        self.services.cancel_appointment(appt, self.admin, 'Customer asked')
        self.assertEqual(send_work_reminders(), [])

    def test_reassigned_before_the_reminder_goes_to_the_new_handyman_only(self):
        appt, job = self.confirmed_job(handyman=self.h1)
        Job.objects.filter(pk=job.pk).update(handyman=self.h2)
        send_work_reminders()
        self.assertEqual((self.count(self.h1), self.count(self.h2)), (0, 1))
        self.assertIn('Hugo', Notification.objects.get(recipient=self.customer, title__startswith='Reminder').message)

    def test_reassigned_after_the_reminder_reminds_the_new_handyman_and_tells_the_customer(self):
        appt, job = self.confirmed_job(handyman=self.h1)
        send_work_reminders()
        Job.objects.filter(pk=job.pk).update(handyman=self.h2)
        sent = send_work_reminders()
        self.assertEqual(len(sent), 1)
        self.assertEqual((self.count(self.h1), self.count(self.h2)), (1, 1))     # h1 is not reminded again
        names = [n.message for n in Notification.objects.filter(recipient=self.customer, title__startswith='Reminder')]
        self.assertTrue(any('Hari' in m for m in names) and any('Hugo' in m for m in names))
        self.assertEqual(send_work_reminders(), [])

    def test_reminder_goes_to_the_customer_of_the_request_only(self):
        other = User.objects.create_user(username='o', email='o@e.com', password='x12345678', role='customer')
        self.confirmed_job()
        send_work_reminders()
        self.assertEqual(self.count(other), 0)
        self.assertEqual(Notification.objects.filter(recipient=self.admin).count(), 0)
