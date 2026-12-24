"""Validation for the administrator's skill catalogue forms."""
from django import forms
from django.db.models import Q

from bookings.models import HandymanProfileRequest as Request
from services.models import ServiceCategory, Skill


def pending_skill_references(name):
    """Pending requests store names rather than skill IDs, including Change / Remove."""
    return Request.objects.filter(
        request_type=Request.TYPE_SKILL, status=Request.STATUS_PENDING,
    ).filter(Q(current_value__iexact=name) | Q(requested_value__iexact=name))


class SkillForm(forms.ModelForm):
    name = forms.CharField(
        max_length=100,
        widget=forms.TextInput(attrs={
            'class': 'in', 'placeholder': 'e.g. Pipe fitting', 'data-name': '',
            'aria-describedby': 'skill-name-error',
        }),
        error_messages={'required': 'Please enter a skill name.'},
    )
    category = forms.ModelChoiceField(
        queryset=ServiceCategory.objects.order_by('name'), required=False,
        to_field_name='name', empty_label='No category',
        widget=forms.Select(attrs={'class': 'in'}),
        error_messages={'invalid_choice': 'Choose a category from the list.'},
    )
    STATUS_CHOICES = (
        ('true', 'Active: handymen can choose it'),
        ('false', 'Inactive: unavailable for new selections'),
    )
    is_active = forms.TypedChoiceField(
        choices=STATUS_CHOICES, coerce=lambda value: value == 'true',
        widget=forms.Select(attrs={'class': 'in'}),
        error_messages={'invalid_choice': 'Choose Active or Inactive.'},
    )

    class Meta:
        model = Skill
        fields = ('name', 'category', 'is_active')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['category'] = self.instance.category.name if self.instance.category_id else ''
        self.initial['is_active'] = 'true' if self.instance.is_active else 'false'

    def clean_name(self):
        name = ' '.join(self.cleaned_data['name'].split())
        if Skill.objects.exclude(pk=self.instance.pk).filter(name__iexact=name).exists():
            raise forms.ValidationError('A skill with this name already exists.')
        if (self.instance.pk and name != self.instance.name
                and pending_skill_references(self.instance.name).exists()):
            raise forms.ValidationError(
                'Resolve the pending requests for this skill before renaming it.'
            )
        return name
