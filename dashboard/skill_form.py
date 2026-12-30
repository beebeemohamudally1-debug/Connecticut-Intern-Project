"""My profile -> Skills -> Request a new skill. The rules of a request are in accounts/skill_requests.py."""
from django import forms
from django.core.exceptions import ValidationError

from accounts.skill_requests import certificate_extension, send
from services.models import ServiceCategory, Skill
from .profile_form import TextBox

CUSTOM = 'custom'


class SkillRequestForm(forms.Form):
    skill = forms.CharField(error_messages={'required': 'Choose a skill or add your own.'})      # a skill id, or CUSTOM
    custom_skill = forms.CharField(required=False, max_length=60)
    category = forms.ModelChoiceField(ServiceCategory.objects.filter(is_active=True).order_by('name'), required=False,
                                      to_field_name='name', error_messages={'invalid_choice': 'Choose a category from the list.'})
    reason = TextBox(min_length=20, max_length=300, error_messages={
        'required': 'Say why you have this skill.', 'min_length': 'Write at least 20 characters.',
        'max_length': 'Keep it to 300 characters.'})
    certificate = forms.FileField(required=False, error_messages={'empty': 'The file is empty.'})

    def __init__(self, *args, handyman, **kwargs):
        super().__init__(*args, **kwargs)
        self.handyman = handyman

    def clean_certificate(self):
        upload = self.cleaned_data.get('certificate')
        if upload:
            certificate_extension(upload)
        return upload

    def clean(self):
        data = super().clean()
        choice = data.get('skill')
        if choice == CUSTOM:
            name = ' '.join(data.get('custom_skill', '').split())
            if 'custom_skill' not in self.errors and len(name) < 3:
                self.add_error('custom_skill', 'Enter the skill name (at least 3 letters).')
            elif not data.get('category') and 'category' not in self.errors \
                    and not Skill.objects.filter(name__iexact=name).exists():
                self.add_error('category', 'Choose the category of your skill.')
            data['name'] = name
        elif choice:
            known = Skill.objects.filter(pk=choice, is_active=True).first() if choice.isdecimal() else None
            if known is None:
                self.add_error('skill', 'Choose a skill from the list.')
            else:
                data['name'] = known.name
        return data

    def save(self):
        """Send the request. A refused one (already asked, already on the profile) becomes an error on the form."""
        data = self.cleaned_data
        category = data['category'].name if data['skill'] == CUSTOM and data.get('category') else ''
        try:
            return send(self.handyman, data['name'], data['reason'], category, data.get('certificate'))
        except ValidationError as error:
            self.add_error('custom_skill' if data['skill'] == CUSTOM else 'skill', error.messages)
            return None
