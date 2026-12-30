from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from archive.services import archive_after_days, run_archive


class Command(BaseCommand):
    help = ('Archive finished records older than ARCHIVE_AFTER_DAYS (30 days) in the three portals. The website does this by '
            'itself every 30 days; this command does it now. Nothing is deleted, and running it again changes nothing.')

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Only show what would happen. Nothing is saved.')
        parser.add_argument('--days', type=int, default=None, help='Use another age, in days, for this run.')

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        days = archive_after_days() if options['days'] is None else options['days']
        try:
            result = run_archive(days=days, dry_run=dry_run)
        except ValidationError as error:
            raise CommandError(' '.join(error.messages))
        if dry_run:
            self.stdout.write('DRY RUN: nothing was saved.')
        for reference, why in result['kept']:
            self.stdout.write(f"  {reference} stays in the administrator's lists: {why}.")
        self.stdout.write(f"{'Would archive' if dry_run else 'Archived'} (finished more than {days} days ago):")
        for role, name in (('admin', 'Admin portal'), ('customer', 'Customer portal'), ('handyman', 'Handyman portal')):
            counts = ', '.join(f'{kind}: {count}' for kind, count in result[role].items())
            self.stdout.write(f'  {name}: {counts}')
        if result['back']:
            self.stdout.write(f"  Back in the normal lists: {result['back']}")
        if result['failed']:
            raise CommandError(f"It failed for {result['failed']} account(s). The details are in the error log above. "
                               'Run the command again after fixing the problem.')
        self.stdout.write(self.style.SUCCESS('Done.'))
