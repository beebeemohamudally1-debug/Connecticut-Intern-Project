
from django import forms
from .models import Review


class ReviewForm(forms.ModelForm):
    class Meta:
        model = Review
        fields = ['rating', 'comment']

        widgets = {
            'rating': forms.Select(
                choices=[(i, f'{i} Star{"s" if i > 1 else ""}')
                         for i in range(1, 6)]
            ),
            'comment': forms.Textarea(
                attrs={
                    'rows': 4,
                    'placeholder': 'Write your review here...'
                }
            ),
        }

class ReviewAssessmentForm(forms.Form):
    assessment_note = forms.CharField(
        required=False,
        max_length=1000,
        strip=True,
        widget=forms.Textarea(attrs={
            'rows': 4,
            'placeholder': 'Enter your assessment note...'
        })
    )

    def __init__(self, *args, decision=None, **kwargs):
        super().__init__(*args, **kwargs)

        if decision == Review.REJECTED:
            self.fields['assessment_note'].required = True
            self.fields['assessment_note'].error_messages['required'] = (
                'Please provide a reason for rejecting this feedback.'
            )