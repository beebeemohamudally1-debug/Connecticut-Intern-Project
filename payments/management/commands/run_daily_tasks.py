from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

# One command for the scheduler (see SCHEDULING.md). Each task is safe to run twice on the same day.
TASKS = [
    'send_work_reminders',         # remind customer and handyman before the work date
    'send_overdue_reminders',      # invoices past their due date
    'run_subscriptions',           # plan renewals and their reminders
    'confirm_completed_jobs',      # jobs the customer has not confirmed in time
    'archive_tickets',             # old help-centre tickets
]


class Command(BaseCommand):
    help = 'Run every daily task in turn. One failing task does not stop the others.'

    def handle(self, *args, **options):
        failed = []
        for name in TASKS:
            self.stdout.write(f'-- {name}')
            try:
                call_command(name, stdout=self.stdout, stderr=self.stderr)
            except Exception as error:      # keep going: the later tasks still matter
                failed.append(name)
                self.stderr.write(self.style.ERROR(f'{name} failed: {error}'))
        if failed:
            raise CommandError('Failed: ' + ', '.join(failed))
        self.stdout.write(self.style.SUCCESS('All daily tasks done.'))
