"""Run every daily task with one command, so the server needs just one scheduled job.

    python manage.py run_daily_tasks

It runs, in this order: send_overdue_reminders, run_subscriptions, confirm_completed_jobs, archive_tickets.
A task that fails does not stop the others; the command ends with an error code if any task failed, so the
scheduler (Windows Task Scheduler, cron, the host) shows the failure. Running it twice in one day is harmless,
because each task already ignores work it has done.
"""
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

TASKS = ['send_overdue_reminders', 'run_subscriptions', 'confirm_completed_jobs', 'archive_tickets']


class Command(BaseCommand):
    help = 'Run the daily tasks: overdue reminders, subscriptions, job auto-confirmation and ticket archive.'

    def handle(self, *args, **options):
        failed = []
        for name in TASKS:
            self.stdout.write(f'--- {name}')
            try:
                call_command(name, stdout=self.stdout, stderr=self.stderr)
            except Exception as error:                      # keep going: one bad task must not block the rest
                failed.append(name)
                self.stderr.write(f'{name} failed: {error}')
        if failed:
            raise CommandError('These tasks failed: ' + ', '.join(failed))
        self.stdout.write(self.style.SUCCESS('All daily tasks finished.'))
