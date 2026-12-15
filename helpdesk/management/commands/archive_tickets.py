from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from helpdesk.services import archive_closed_tickets


class Command(BaseCommand):
    help = 'Archive eligible closed Help Centre tickets.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--retention-days',
            type=int,
            default=None,
            help='Minimum age in days after ticket closure.',
        )

    def handle(self, *args, **options):
        try:
            count = archive_closed_tickets(
                retention_days=options['retention_days'],
            )
        except ValidationError as exc:
            raise CommandError(' '.join(exc.messages)) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f'Successfully archived {count} ticket(s).'
            )
        )