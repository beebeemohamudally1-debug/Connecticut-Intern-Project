from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class SiteSettings(models.Model):
    """The company details, logo and payment values the admin edits on the Settings page.

    There is only ever one row (pk=1). Read it with site_settings.values.current(), never directly:
    an empty field falls back to the matching value in config/settings.py.
    """

    # Company
    company_name = models.CharField(max_length=120, blank=True)
    address = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=40, blank=True)
    email = models.EmailField(blank=True)
    support_hours = models.CharField(max_length=120, blank=True)

    # Documents
    logo = models.ImageField(upload_to='site/', blank=True)
    brn = models.CharField('BRN', max_length=40, blank=True)
    vat_number = models.CharField('VAT number', max_length=40, blank=True)

    # Payments
    bank_name = models.CharField(max_length=120, blank=True)
    account_number = models.CharField(max_length=60, blank=True)
    processing_fee_percent = models.DecimalField(
        'Processing fee (%)', max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0')), MaxValueValidator(Decimal('50'))])
    inspection_fee = models.DecimalField(
        'Inspection fee (MUR)', max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0'))])
    quotation_hold_amount = models.DecimalField(
        'Quotation hold amount (MUR)', max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0.01'))])

    # Quotation checks (payments/quotations.py): labour divided by the estimated hours must be in this range
    hourly_rate_min = models.DecimalField(
        'Lowest hourly rate (MUR)', max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0.01'))])
    hourly_rate_max = models.DecimalField(
        'Highest hourly rate (MUR)', max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0.01'))])
    quotation_valid_days = models.PositiveSmallIntegerField(
        'Quotation valid for (days)', null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(365)])
    confirm_materials_provider = models.BooleanField('Admin confirms who provides the materials', default=False)

    # Record
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Settings'
        verbose_name_plural = 'Settings'

    def __str__(self):
        return 'Settings'

    def save(self, *args, **kwargs):
        self.pk = 1                     # only one row
        super().save(*args, **kwargs)
