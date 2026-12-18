"""Every job that has to run once a day, in one command:

    python manage.py run_daily_tasks

    send_overdue_reminders   remind customers of invoices past their due date (spec 3.8)
    run_subscriptions        invoice and remind handyman subscriptions before they end
    confirm_completed_jobs   silence counts as confirmation after the deadline (spec 6.3)
    expire_quotations        quotations not answered by their validity date (spec 2.10)
    archive_tickets          archive closed Help Centre tickets

Schedule this one command (see SCHEDULING.md). A task that fails does not stop the others: the rest still run,
and the command ends with an error naming the ones that failed, so the scheduler shows the failure.
Every task is safe to run again, so running the command twice in a day changes nothing the second time."""
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

TASKS = ['send_overdue_reminders', 'run_subscriptions', 'confirm_completed_jobs', 'expire_quotations',
         'archive_tickets']


class Command(BaseCommand):
    help = "Run every daily task: overdue reminders, subscriptions, job confirmations, quotation expiry, ticket archive."

    def handle(self, *args, **options):
        failed = []
        for name in TASKS:
            self.stdout.write(f"--- {name}")
            try:
                call_command(name, stdout=self.stdout, stderr=self.stderr)
            except Exception as error:      # one failing task must not stop the others
                failed.append(name)
                self.stderr.write(f"{name} failed: {error}")
        if failed:
            raise CommandError("These daily tasks failed: " + ', '.join(failed))
        self.stdout.write("All daily tasks done.")
