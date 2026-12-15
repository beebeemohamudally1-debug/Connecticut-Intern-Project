"""Fill the Settings page with test details, so the logo, footer, PDFs and Contact page can be checked.

    python manage.py seed_settings           fill the test details (keeps an uploaded logo)
    python manage.py seed_settings --logo    also upload the home logo (orange house) as the logo
    python manage.py seed_settings --clear   empty every field again (back to the config/settings.py values)

Every value is marked as test data. The real details, when known, are typed in on the Settings page.
The fee %, inspection fee and hold amount are not touched: the team has not decided them yet
(spec, "Open decisions"), so they keep whatever is on the page (empty = the current defaults).
"""
from django.contrib.staticfiles import finders
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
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


def _test_logo():
    """The home logo (orange square with the white house), uploaded as if the admin had chosen it."""
    with open(finders.find(DEFAULT_LOGO), 'rb') as f:
        return ContentFile(f.read(), name='logo.png')


class Command(BaseCommand):
    help = 'Fill the admin Settings page with test details (or empty it with --clear).'

    def add_arguments(self, parser):
        parser.add_argument('--logo', action='store_true', help='Also upload the home logo (orange house).')
        parser.add_argument('--clear', action='store_true', help='Empty every field, including the logo.')

    def handle(self, *args, **options):
        row = SiteSettings.objects.filter(pk=1).first() or SiteSettings(pk=1)
        old_logo = row.logo.name if row.logo else ''
        storage = SiteSettings._meta.get_field('logo').storage

        if options['clear']:
            for field in SiteSettings._meta.fields:
                if field.name not in ('id', 'updated_by'):
                    setattr(row, field.name, None if field.null else '')
            row.logo = None
            row.updated_by = None
            row.save()
            if old_logo:
                storage.delete(old_logo)
            self.stdout.write(self.style.SUCCESS('Settings emptied. The config/settings.py values are used again.'))
            return

        for name, value in TEST_DETAILS.items():
            setattr(row, name, value)
        if options['logo']:
            row.logo = _test_logo()
        row.updated_at = timezone.now()
        row.save()
        if options['logo'] and old_logo and old_logo != row.logo.name:
            storage.delete(old_logo)
        self.stdout.write(self.style.SUCCESS(
            'Test details saved' + (' with the home logo' if options['logo'] else '') +
            '. Open Admin > Settings to see or change them.'))
