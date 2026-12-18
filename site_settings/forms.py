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
                 'quotation_hold_amount', 'min_hourly_rate', 'max_hourly_rate'],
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

    def clean_min_hourly_rate(self):
        return self._amount('min_hourly_rate', Decimal('0.01'), None,
                            'Enter a rate above 0, or leave it empty for no limit.')

    def clean_max_hourly_rate(self):
        return self._amount('max_hourly_rate', Decimal('0.01'), None,
                            'Enter a rate above 0, or leave it empty for no limit.')

    def clean(self):
        data = super().clean()
        low, high = data.get('min_hourly_rate'), data.get('max_hourly_rate')
        if low is not None and high is not None and low > high:
            self.add_error('max_hourly_rate', 'The highest rate cannot be lower than the lowest rate.')
        return data

    def tab_with_error(self):
        for tab, names in TABS.items():
            if any(name in self.errors for name in names):
                return tab
        return ''
