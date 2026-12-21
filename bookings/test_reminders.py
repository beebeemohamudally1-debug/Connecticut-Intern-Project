from datetime import date, datetime, timedelta

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from jobs.models import Job
from notifications.models import Notification

from .models import Appointment, ServiceRequest, WorkReminder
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
        call_command('send_work_reminders')
        self.assertEqual(WorkReminder.objects.count(), 1)
        call_command('run_daily_tasks')
        self.assertEqual(WorkReminder.objects.count(), 1)
