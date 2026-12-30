"""Fill the Settings page with test details, so the logo, footer, PDFs and Contact page can be checked.

    python manage.py seed_settings           fill the test details
    python manage.py seed_settings --logo    also upload the home logo (orange house) as the logo
    python manage.py seed_settings --clear   remove the test details (and the test logo) again
    python manage.py seed_settings --force   fill them even over details already saved on the page

Every value is marked as test data. The real details, when known, are typed in on the Settings page.
Details already saved on the page are never replaced unless --force is given, and --clear only removes
values that are still the test ones.
The fee %, inspection fee and hold amount are never touched: the team has not decided them yet
(spec, "Open decisions"), so they keep whatever is on the page (empty = the current defaults).
"""
from django.contrib.staticfiles import finders
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from site_settings.models import SiteSettings
from site_settings.values import DEFAULT_LOGO

TEST_DETAILS = {
    'company_name': 'HandyConnect',
    'address': '1 Test Street, Port Louis (test address)',
    'phone': '+230 5000 0000',
    'email': 'support@handyconnect.test',
    'support_hours': 'Mon to Fri, 8:00 to 16:30',
    'brn': 'C00000000 (test)',
    'vat_number': '00000000 (test)',
    'bank_name': 'Test Bank',
    'account_number': '000 000 000 (test)',
}
TEST_LOGO = 'test_logo.png'          # saved as site/test_logo*.png, so --clear knows it is the test one


def _test_logo():
    """The home logo (orange square with the white house), uploaded as if the admin had chosen it."""
    with open(finders.find(DEFAULT_LOGO), 'rb') as f:
        return ContentFile(f.read(), name=TEST_LOGO)


def _is_test_logo(row):
    return bool(row.logo) and row.logo.name.rsplit('/', 1)[-1].startswith('test_logo')


class Command(BaseCommand):
    help = 'Fill the admin Settings page with test details (or remove them with --clear).'

    def add_arguments(self, parser):
        parser.add_argument('--logo', action='store_true', help='Also upload the home logo (orange house).')
        parser.add_argument('--clear', action='store_true', help='Remove the test details and the test logo.')
        parser.add_argument('--force', action='store_true', help='Replace details already saved on the page.')

    def handle(self, *args, **options):
        row = SiteSettings.objects.filter(pk=1).first() or SiteSettings(pk=1)
        storage = SiteSettings._meta.get_field('logo').storage

        if options['clear']:
            cleared = [name for name, value in TEST_DETAILS.items() if getattr(row, name) == value]
            for name in cleared:
                setattr(row, name, '')
            old_logo = row.logo.name if _is_test_logo(row) else ''
            if old_logo:
                row.logo = None
            if SiteSettings.objects.filter(pk=1).exists():
                row.save()
            if old_logo:
                storage.delete(old_logo)
            self.stdout.write(self.style.SUCCESS(
                f'Removed {len(cleared)} test detail(s){" and the test logo" if old_logo else ""}. '
                'Anything else saved on the Settings page was kept.'))
            return

        real = [name for name, value in TEST_DETAILS.items() if getattr(row, name) and getattr(row, name) != value]
        if options['logo'] and row.logo and not _is_test_logo(row):
            real.append('logo')
        if real and not options['force']:
            labels = ', '.join(str(SiteSettings._meta.get_field(name).verbose_name) for name in real)
            raise CommandError(
                f'These are already saved on the Settings page: {labels}. Nothing was changed. '
                'Run with --force to replace them with test details.')

        old_logo = row.logo.name if row.logo else ''
        for name, value in TEST_DETAILS.items():
            setattr(row, name, value)
        if options['logo']:
            row.logo = _test_logo()
        row.updated_by = None                 # not an administrator: the page says "Last changed on …"
        row.updated_at = timezone.now()
        row.save()
        if options['logo'] and old_logo and old_logo != row.logo.name:
            storage.delete(old_logo)
        self.stdout.write(self.style.SUCCESS(
            'Test details saved' + (' with the home logo' if options['logo'] else '') +
            '. Open Admin > Settings to see or change them.'))
