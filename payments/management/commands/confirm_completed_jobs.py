"""Confirm completed jobs the customer did not answer before the deadline (spec 6.3: silence counts as confirmed).

Run it every day, like send_overdue_reminders:   python manage.py confirm_completed_jobs
Running it again never confirms the same job twice."""
from django.core.management.base import BaseCommand

from payments.completion import confirm_overdue


class Command(BaseCommand):
    help = "Confirm completed jobs whose customer did not answer before the deadline."

    def handle(self, *args, **options):
        confirmed = confirm_overdue()
        self.stdout.write(f"{len(confirmed)} job(s) confirmed because the customer did not answer.")
