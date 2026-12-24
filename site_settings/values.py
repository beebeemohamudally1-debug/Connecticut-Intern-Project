"""Read the Settings page values.

Every field on the Settings page is optional. When the admin leaves one empty, the old value from
config/settings.py is used instead, so a fresh database (and the tests that use override_settings)
work exactly as before the Settings page existed.

    current()   -> Site, with every value already worked out
"""
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders

from .models import SiteSettings

# The temporary logo (orange square with a white house) as a picture, for the PDFs.
# The web pages draw the same logo with their own SVG until a logo is uploaded.
DEFAULT_LOGO = 'site_settings/img/default_logo.png'


def _setting(name, default=''):
    return getattr(settings, name, default)


def _decimal(value, fallback_name, fallback):
    if value is not None:
        return value
    raw = _setting(fallback_name, fallback)
    return None if raw in (None, '') else Decimal(str(raw))


class Site:
    """The values pages and PDFs use. Built from the saved row (or an empty one)."""

    def __init__(self, row):
        self.row = row
        self.company_name = row.company_name or _setting('PAYMENT_DOCUMENT_COMPANY_NAME', 'HandyConnect') or 'HandyConnect'
        self.address = row.address
        self.phone = row.phone
        self.email = row.email
        self.support_hours = row.support_hours
        self.brn = row.brn or _setting('COMPANY_BRN', 'Not configured')
        self.vat_number = row.vat_number or _setting('COMPANY_VAT_NUMBER', 'Not configured')
        self.bank_name = row.bank_name or _setting('PAYMENT_BANK_NAME', '[BANK NAME]')
        self.account_number = row.account_number or _setting('PAYMENT_ACCOUNT_NUMBER', '[ACCOUNT NUMBER]')
        self.processing_fee_percent = _decimal(row.processing_fee_percent, 'PROCESSING_FEE_PERCENT', '15.00')
        self.inspection_fee = _decimal(row.inspection_fee, 'INSPECTION_FEE', '500.00')
        self.quotation_hold_amount = _decimal(row.quotation_hold_amount, 'QUOTATION_HOLD_AMOUNT', None)
        self.hourly_rate_min = _decimal(row.hourly_rate_min, 'HOURLY_RATE_MIN', None)      # None: no limit
        self.hourly_rate_max = _decimal(row.hourly_rate_max, 'HOURLY_RATE_MAX', None)
        self.quotation_valid_days = row.quotation_valid_days or int(_setting('QUOTATION_VALID_DAYS', 14))
        self.confirm_materials_provider = row.confirm_materials_provider

    @property
    def has_logo(self):
        return bool(self.row.logo)

    @property
    def logo_url(self):
        """URL of the uploaded logo, or '' (the pages then keep drawing the temporary logo)."""
        if not self.row.logo:
            return ''
        try:
            return self.row.logo.url
        except ValueError:
            return ''

    @property
    def logo_path(self):
        """File the PDFs draw: the uploaded logo, else PAYMENT_DOCUMENT_LOGO, else the temporary logo."""
        if self.row.logo:
            try:
                path = Path(self.row.logo.path)
                if path.exists():
                    return str(path)
            except (ValueError, NotImplementedError):
                pass
        configured = _setting('PAYMENT_DOCUMENT_LOGO', '')
        if configured:
            return configured
        return finders.find(DEFAULT_LOGO) or ''

    @property
    def footer_lines(self):
        """Two lines for the PDF footer: name and address, then phone and email."""
        first = ' · '.join(p for p in (self.company_name, self.address) if p)
        second = ' · '.join(p for p in (self.phone, self.email) if p)
        if not (self.address or second or self.row.company_name):
            first = _setting('PAYMENT_DOCUMENT_FOOTER', '') or self.company_name
        return [first, second]


def current():
    """The saved settings, or empty ones (all fallbacks) if the admin has never saved the page."""
    row = SiteSettings.objects.filter(pk=1).first() or SiteSettings(pk=1)
    return Site(row)
