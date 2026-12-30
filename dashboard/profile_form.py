"""The handyman's own details: My profile -> Profile tab."""
from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts import auth_messages as M
from accounts.models import HandymanProfile
from bookings.waiting import somebody_may_be_free
from accounts.photos import prepare_photo
from accounts.validators import _name_ok, normalise_phone, phone_valid
from services.models import ServiceArea


class TextBox(forms.CharField):
    """Browsers send a line break as two characters. Count it as one, like the counter on the page."""
    def to_python(self, value):
        return super().to_python(value).replace('\r\n', '\n')


class HandymanProfileForm(forms.ModelForm):
    """Name and phone live on the account, the rest on the handyman profile. Both are saved together.
    Username, email and categories are shown on the page but are not part of the form, so posting them does nothing."""

    first_name = forms.CharField(max_length=150, error_messages={'required': 'Enter your first name.'})
    last_name = forms.CharField(max_length=150, error_messages={'required': 'Enter your surname.'})
    phone = forms.CharField(max_length=30, error_messages={'required': M.CUSTOMER_ERRORS['phone']})
    bio = TextBox(required=False, max_length=400, error_messages={
        'max_length': 'Keep About me to %(limit_value)d characters. It has %(show_value)d now.'})
    years_experience = forms.IntegerField(required=False, min_value=0, max_value=60, error_messages=dict.fromkeys(
        ('invalid', 'min_value', 'max_value'), 'Enter a whole number from 0 to 60.'))
    service_areas = forms.ModelMultipleChoiceField(
        queryset=ServiceArea.objects.none(), error_messages={
            'required': M.PROVIDER_ERRORS['regions'], 'invalid_choice': 'Choose regions from the list.',
            'invalid_pk_value': 'Choose regions from the list.'})
    paused = forms.BooleanField(required=False)
    paused_until = forms.DateField(required=False, error_messages={'invalid': 'Choose a date, or leave it empty.'})
    new_photo = forms.FileField(required=False, error_messages=dict.fromkeys(
        ('invalid', 'missing', 'empty'), 'Choose a JPG or PNG image.'))
    remove_photo = forms.BooleanField(required=False)

    class Meta:
        model = HandymanProfile
        fields = ['availability', 'paused', 'paused_until', 'years_experience', 'bio', 'service_areas']
        error_messages = {'availability': {'required': 'Choose when you usually work.',
                                           'invalid_choice': 'Choose when you usually work from the list.'}}

    def __init__(self, *args, instance, **kwargs):
        user = instance.user
        kwargs['initial'] = {'first_name': user.first_name, 'last_name': user.last_name,
                             'phone': normalise_phone(user.phone),
                             # a pause whose date has come is over: the form shows it switched off
                             'paused': instance.is_paused, 'paused_until': instance.paused_until if instance.is_paused else None,
                             **kwargs.get('initial', {})}
        super().__init__(*args, instance=instance, **kwargs)
        # A region the administrator switched off stays selectable for the handymen who already have it
        self.fields['service_areas'].queryset = ServiceArea.objects.filter(
            Q(is_active=True) | Q(pk__in=instance.service_areas.values('pk')))

    def _clean_name(self, field, message):
        value = ' '.join(self.cleaned_data[field].split())
        if not _name_ok(value):
            raise ValidationError(message)
        return value

    def clean_first_name(self):
        return self._clean_name('first_name', M.CUSTOMER_ERRORS['first_name'])

    def clean_last_name(self):
        return self._clean_name('last_name', M.CUSTOMER_ERRORS['surname'])

    def clean_phone(self):
        phone = normalise_phone(self.cleaned_data['phone'])
        if not phone_valid(phone):
            raise ValidationError(M.CUSTOMER_ERRORS['phone'])
        return phone

    def clean(self):
        data = super().clean()
        if not data.get('paused'):
            data['paused_until'] = None
            self.errors.pop('paused_until', None)               # a date without the switch means nothing
        elif data.get('paused_until') and data['paused_until'] <= timezone.localdate():
            self.add_error('paused_until', 'Choose a day after today, or leave it empty.')
        return data

    def clean_new_photo(self):
        upload = self.cleaned_data.get('new_photo')
        return prepare_photo(upload) if upload else None

    def save(self, commit=True):
        """Everything or nothing. The old photo file goes only once the new details are really saved."""
        profile, data = self.instance, self.cleaned_data
        storage, old_photo = profile.photo.storage, profile.photo.name
        new_photo = data.get('new_photo')
        written = ''
        try:
            with transaction.atomic():
                user = profile.user
                user.first_name, user.last_name, user.phone = data['first_name'], data['last_name'], data['phone']
                user.save(update_fields=['first_name', 'last_name', 'phone'])
                if new_photo:
                    profile.photo.save(new_photo.name, new_photo, save=False)
                    written = profile.photo.name
                elif data.get('remove_photo'):
                    profile.photo = ''
                # Only these columns: the administrator may be changing the account status at the same moment
                profile.save(update_fields=['availability', 'paused', 'paused_until', 'years_experience', 'bio', 'photo', 'updated_at'])
                self._save_m2m()
                somebody_may_be_free()                      # a pause ended, or other days or regions
                if old_photo and old_photo != profile.photo.name:
                    transaction.on_commit(lambda: storage.delete(old_photo), robust=True)
        except Exception:
            if written:
                storage.delete(written)         # nothing was saved, so this file belongs to nobody
            raise
        return profile
