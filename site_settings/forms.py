from decimal import Decimal

from django import forms

from .models import SiteSettings

LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_TYPES = {'PNG', 'JPEG'}

# Which tab each field is on, so the page can open the tab that has an error
TABS = {
    'company': ['company_name', 'address', 'phone', 'email', 'support_hours'],
    'documents': ['logo', 'remove_logo', 'brn', 'vat_number'],
    'payments': ['bank_name', 'account_number', 'processing_fee_percent', 'inspection_fee',
                 'quotation_hold_amount', 'hourly_rate_min', 'hourly_rate_max', 'quotation_valid_days',
                 'confirm_materials_provider'],
}


class SiteSettingsForm(forms.ModelForm):
    remove_logo = forms.BooleanField(required=False, label='Remove logo')

    class Meta:
        model = SiteSettings
        fields = TABS['company'] + ['logo', 'brn', 'vat_number'] + TABS['payments']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['logo'].widget = forms.FileInput(attrs={'accept': 'image/png,image/jpeg'})
        self.fields['logo'].error_messages['invalid_image'] = 'This file is not a picture. Upload a PNG or JPG.'
        self.fields['email'].error_messages['invalid'] = 'Enter an email address like support@example.mu.'

    def clean_logo(self):
        logo = self.cleaned_data.get('logo')
        new_file = self.files.get('logo')
        if not new_file:
            return logo
        if new_file.size > LOGO_MAX_BYTES:
            raise forms.ValidationError('The logo must be 2 MB or smaller.')
        image = getattr(logo, 'image', None)
        if image is not None and (image.format or '').upper() not in LOGO_TYPES:
            raise forms.ValidationError('Upload a PNG or JPG picture.')
        return logo

    def _amount(self, name, low, high, message):
        value = self.cleaned_data.get(name)
        if value is not None and (value < low or (high is not None and value > high)):
            raise forms.ValidationError(message)
        return value

    def clean_processing_fee_percent(self):
        return self._amount('processing_fee_percent', 0, 50, 'Enter a fee between 0 and 50.')

    def clean_inspection_fee(self):
        # 0 is refused: a MUR 0.00 invoice can never be marked paid, so the inspection could not be confirmed
        return self._amount('inspection_fee', Decimal('0.01'), None, 'Enter an inspection fee above 0.')

    def clean_quotation_hold_amount(self):
        return self._amount('quotation_hold_amount', Decimal('0.01'), None,
                            'Enter an amount above 0, or leave it empty for no limit.')

    def clean_hourly_rate_min(self):
        return self._amount('hourly_rate_min', Decimal('0.01'), None,
                            'Enter an amount above 0, or leave it empty for no limit.')

    def clean_hourly_rate_max(self):
        highest = self._amount('hourly_rate_max', Decimal('0.01'), None,
                               'Enter an amount above 0, or leave it empty for no limit.')
        lowest = self.cleaned_data.get('hourly_rate_min')
        if lowest is not None and highest is not None and highest < lowest:
            raise forms.ValidationError('The highest rate must be the same as or above the lowest rate.')
        return highest

    def clean_quotation_valid_days(self):
        return self._amount('quotation_valid_days', 1, 365, 'Enter a number of days between 1 and 365.')

    def tab_with_error(self):
        for tab, names in TABS.items():
            if any(name in self.errors for name in names):
                return tab
        return ''
