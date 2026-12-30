from django import forms
from django.core.validators import FileExtensionValidator
import math
from decimal import Decimal, ROUND_HALF_UP
from .models import Job, ProgressReport, WorkEvidence, validate_file_size
from django.utils import timezone

class InMixin:
    """Give inputs the `in` CSS class used by the project stylesheet."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if not isinstance(field.widget, (forms.CheckboxInput, forms.ClearableFileInput)):
                field.widget.attrs.setdefault('class', 'in')


class ProgressReportForm(InMixin, forms.ModelForm):
    class Meta:
        model = ProgressReport
        fields = ['details', 'percent_complete']
        widgets = {'details': forms.Textarea(attrs={'rows': 4})}
        labels = {'details': 'What was done today?', 'percent_complete': 'Overall progress (%)'}


class EvidenceForm(InMixin, forms.ModelForm):
    class Meta:
        model = WorkEvidence
        fields = ['report', 'image', 'caption']
        labels = {
            'report': 'Related work report',
            'image': 'Photo (JPG or PNG, max 5 MB)',
        }

    def __init__(self, *args, job=None, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['report'].queryset = ProgressReport.objects.none()
        self.fields['report'].required = False
        self.fields['report'].empty_label = 'General job photo (no report)'
        self.fields['report'].label_from_instance = (
            lambda report: report.report_date.strftime('%d/%m/%Y')
        )

        if job is not None:
            self.fields['report'].queryset = job.reports.order_by(
                '-report_date'
            )

            if not self.is_bound:
                today = job.reports.filter(
                    report_date=timezone.localdate()
                ).first()

                if today:
                    self.initial.setdefault('report', today.pk)


class CompletionForm(InMixin, forms.ModelForm):
    class Meta:
        model = Job
        fields = ['completion_notes']
        widgets = {'completion_notes': forms.Textarea(attrs={'rows': 3})}
        labels = {'completion_notes': 'Completion notes'}

    def clean_completion_notes(self):
        notes = self.cleaned_data['completion_notes'].strip()
        if not notes:
            raise forms.ValidationError('Add completion notes before submitting the job.')
        return notes


class FlagForm(InMixin, forms.Form):
    reason = forms.CharField(
        label='Reason for flagging', widget=forms.Textarea(attrs={'rows': 2}))

class LocationForm(forms.Form):
    """Validate location captured during clock-in and clock-out."""

    latitude = forms.DecimalField(
        max_digits=9,
        decimal_places=6,
        min_value=-90,
        max_value=90,
        required=True,
        widget=forms.HiddenInput(),
    )

    longitude = forms.DecimalField(
        max_digits=9,
        decimal_places=6,
        min_value=-180,
        max_value=180,
        required=True,
        widget=forms.HiddenInput(),
    )

    accuracy = forms.FloatField(
        min_value=0,
        required=True,
        widget=forms.HiddenInput(),
    )

    def clean_accuracy(self):
        accuracy = self.cleaned_data['accuracy']

        if not math.isfinite(accuracy):
            raise forms.ValidationError(
                'Invalid location accuracy.'
            )

        return accuracy

class AbsenceForm(InMixin, LocationForm):
    """Required evidence for an unsuccessful visit."""
    note = forms.CharField(label='What happened?', max_length=1000,
                           widget=forms.Textarea(attrs={'rows': 3}))
    photo = forms.ImageField(
        label='Photo of the attempted visit (JPG or PNG, max 5 MB)',
        validators=[FileExtensionValidator(['jpg', 'jpeg', 'png']),
                    validate_file_size],
        widget=forms.ClearableFileInput(attrs={'accept': 'image/jpeg,image/png'}),
    )

    def clean_photo(self):
        photo = self.cleaned_data['photo']
        if photo.image.format not in ('JPEG', 'PNG'):
            raise forms.ValidationError('Upload a JPEG or PNG photograph.')
        return photo


class VisitReviewForm(InMixin, forms.Form):
    note = forms.CharField(label='Review and instructions', max_length=1000,
                           widget=forms.Textarea(attrs={'rows': 3}))


class AddressCoordinateField(forms.DecimalField):
    """Validate the original map coordinate, then round to the stored precision."""
    def clean(self, value):
        value = super().clean(value)
        if value is None:
            return None
        return value.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)


class JobAddressLocationForm(InMixin, forms.Form):
    latitude = AddressCoordinateField(min_value=-90, max_value=90, localize=False,
                                      widget=forms.NumberInput(attrs={'step': 'any'}))
    longitude = AddressCoordinateField(min_value=-180, max_value=180, localize=False,
                                       widget=forms.NumberInput(attrs={'step': 'any'}))
    confirmed = forms.BooleanField(label='I have confirmed that this pin matches the booked address.')
    address_snapshot = forms.CharField(max_length=255, strip=False, widget=forms.HiddenInput)
    confirmation_token = forms.CharField(required=False, max_length=64, widget=forms.HiddenInput)
