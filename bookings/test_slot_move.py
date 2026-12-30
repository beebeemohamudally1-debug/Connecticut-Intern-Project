"""Morning jobs booked when the slot still started at 08:00 move to 09:00 (jobs migration 0008)."""
from datetime import datetime, time, timedelta
from importlib import import_module

from django.apps import apps
from django.utils import timezone

from jobs.models import Job, TimeLog

from .models import Appointment
from .test_cancellation import Base

move = import_module('jobs.migrations.0008_morning_jobs_start_at_nine').move


class MoveTests(Base):
    def setUp(self):
        super().setUp()
        self.paid()
        self.job = self.book()
        self.start(8)

    def start(self, hour):
        day = timezone.localdate() + timedelta(days=3)
        Job.objects.filter(pk=self.job.pk).update(scheduled_start=timezone.make_aware(datetime.combine(day, time(hour))))

    def hour(self):
        move(apps, None)
        return timezone.localtime(Job.objects.get(pk=self.job.pk).scheduled_start).hour

    def test_a_booked_morning_job_moves_once(self):
        self.assertEqual((self.hour(), self.hour()), (9, 9))

    def test_other_jobs_stay(self):
        Appointment.objects.update(time_slot='afternoon')
        self.assertEqual(self.hour(), 8)                          # 08:00 typed in by hand, not a morning slot
        Appointment.objects.update(time_slot='morning')
        TimeLog.objects.create(job=self.job, arrived_at=timezone.now())
        self.assertEqual(self.hour(), 8)                          # work has started: history is not rewritten
