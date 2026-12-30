"""Run every daily task with one command, so the server needs just one scheduled job.

    python manage.py run_daily_tasks

It runs, in this order: send_work_reminders, send_unanswered_reminders, notify_waiting_customers, send_overdue_reminders, run_deadlines, run_subscriptions, confirm_completed_jobs,
expire_quotations, archive_tickets. A task that fails does not stop the others; the command ends with an error code
if any task failed, so the scheduler (Windows Task Scheduler, cron, the host) shows the failure. Running it twice in
one day is harmless, because each task already ignores work it has done.

expire_quotations belongs to the quotation validity work; where that is not installed yet its task is skipped and
said so, not counted as a failure. Add a new daily task to TASKS (name, optional).
"""
from django.core.management import call_command, get_commands
from django.core.management.base import BaseCommand, CommandError

TASKS = [
    ('send_work_reminders', False),
    ('send_unanswered_reminders', False),
    ('notify_waiting_customers', False),
    ('send_overdue_reminders', False),
    ('run_deadlines', False),
    ('run_subscriptions', False),
    ('confirm_completed_jobs', False),
    ('expire_quotations', True),
    ('archive_tickets', False),
]


class Command(BaseCommand):
    help = ('Run the daily tasks: work reminders, unanswered-request reminders, overdue reminders, subscriptions, job auto-confirmation, '
            'quotation expiry and ticket archive.')
    tasks, name = TASKS, 'daily'              # run_hourly_tasks has its own list

    def handle(self, *args, **options):
        failed, known = [], get_commands()
        for name, optional in self.tasks:
            self.stdout.write(f'--- {name}')
            if optional and name not in known:
                self.stdout.write(f'{name} is not installed here, skipped.')
                continue
            try:
                call_command(name, stdout=self.stdout, stderr=self.stderr)
            except Exception as error:                      # keep going: one bad task must not block the rest
                failed.append(name)
                self.stderr.write(f'{name} failed: {error}')
        if failed:
            raise CommandError('These tasks failed: ' + ', '.join(failed))
        self.stdout.write(self.style.SUCCESS(f'All {self.name} tasks finished.'))
