from django.core.management.base import BaseCommand, CommandError

from payments.subscriptions import run_daily


class Command(BaseCommand):
    help = ("Issue handyman subscription invoices (new, renewal and after a lapse) and send expiry reminders. "
            "Only approved, active handymen are invoiced. Run it once a day; running it again repeats nothing. "
            "It ends with an error code when a handyman could not be processed.")

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true',
                            help='Only list what would happen. Nothing is saved, numbered or sent.')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        result = run_daily(dry_run=dry_run)
        if dry_run:
            self.stdout.write('DRY RUN: nothing was saved or sent.')
        for line in result['lines']:
            self.stdout.write(f'  {line}')
        counts = (f"Subscriptions created: {result['subscriptions_created']}, invoices issued: {result['invoices_issued']}, "
                  f"messages sent: {result['messages_sent']}, not eligible: {result['not_eligible']}, "
                  f"emails not sent: {result['emails_failed']}, failed: {result['failed']}")
        if result['failed']:
            self.stdout.write(counts)
            raise CommandError(f"{result['failed']} handyman account(s) could not be processed. The details are in the "
                               "error log above. Run the command again after fixing the problem.")
        self.stdout.write(self.style.SUCCESS(counts))
