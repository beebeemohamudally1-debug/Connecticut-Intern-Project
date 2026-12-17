from django import forms

from jobs.permissions import get_role

from .models import Ticket
from .services import jobs_for_user


class TicketForm(forms.Form):

    category = forms.ChoiceField(
        label='Ticket category',
        widget=forms.Select(attrs={
            'class': 'form-select',
        }),
    )

    subject = forms.CharField(
        max_length=120,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'Enter a short subject',
        }),
    )

    job = forms.ModelChoiceField(
        queryset=None,
        required=False,
        label='Related job',
        empty_label='Select a job',
        widget=forms.Select(attrs={
            'class': 'form-select',
        }),
    )

    body = forms.CharField(
        max_length=5000,
        label='Message',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 6,
            'placeholder': 'Describe your issue in detail...',
        }),
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)

        self.user = user

        allowed = Ticket.CATEGORIES_BY_ROLE.get(
            get_role(user), []
        )

        self.fields['category'].choices = [
            (key, value)
            for key, value in Ticket.CATEGORY_CHOICES
            if key in allowed
        ]

        self.fields['job'].queryset = (
            jobs_for_user(user)
            .select_related('customer', 'handyman')
        )

        if get_role(user) == 'handyman':
            self.fields['job'].help_text = (
                'Required when reporting a customer. Otherwise, optional.'
            )
        else:
            self.fields['job'].help_text = (
                'Optional. Select a related job if your enquiry concerns an existing job.'
            )

    def clean(self):
        cleaned_data = super().clean()

        category = cleaned_data.get('category')
        job = cleaned_data.get('job')

        if category == 'report_customer':

            if get_role(self.user) != 'handyman':
                self.add_error(
                    'category',
                    'Only handymen can report customers.'
                )

            if not job:
                self.add_error(
                    'job',
                    'Please select the related job.'
                )

        return cleaned_data


class ReplyForm(forms.Form):

    body = forms.CharField(
        max_length=5000,
        label='Reply',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 4,
            'placeholder': 'Write your reply...',
        }),
    )