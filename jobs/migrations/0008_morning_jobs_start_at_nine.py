"""The morning slot starts at 09:00 (bookings/slots.py), as customers were told when they booked. Jobs booked earlier
were saved with 08:00, so a handyman who came at 09:00 counted as late. Only booked jobs that have not started move."""
from datetime import time

from django.db import migrations
from django.utils import timezone


def move(apps, schema_editor):
    Job, Appointment = apps.get_model('jobs', 'Job'), apps.get_model('bookings', 'Appointment')
    for job in Job.objects.filter(status='assigned', scheduled_start__isnull=False, service_request__isnull=False,
                                  time_logs__isnull=True):
        start = timezone.localtime(job.scheduled_start)
        if start.time() == time(8) and Appointment.objects.filter(
                service_request_id=job.service_request_id, handyman_id=job.handyman_id, appointment_type='service',
                status='confirmed', time_slot='morning', appointment_date=start.date()).exists():
            Job.objects.filter(pk=job.pk).update(scheduled_start=start.replace(hour=9))


class Migration(migrations.Migration):
    dependencies = [
        ('jobs', '0007_alter_visitattempt_status'),
        ('bookings', '0013_merge_20261223_1107'),
    ]
    operations = [migrations.RunPython(move, migrations.RunPython.noop)]
