"""Pages that cancel a request or change its handyman. The rules are in bookings/cancellation.py."""
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from dashboard.permissions import role_required

from . import cancellation
from .cancellation import PlanChanged, cancel_plan
from .models import ServiceRequest

CANCEL_REASONS = [
    'I do not need this job any more',
    'I found someone else',
    'The price is too high',
    'The date does not suit me',
    'I made a mistake in my request',
]
OTHER = 'other'


class CancelForm(forms.Form):
    """Why the request is cancelled: one of the usual reasons, or the customer's own words."""
    reason = forms.ChoiceField(
        choices=[(r, r) for r in CANCEL_REASONS] + [(OTHER, 'Another reason')], widget=forms.RadioSelect,
        error_messages={'required': 'Choose a reason.', 'invalid_choice': 'Choose a reason from the list.'})
    details = forms.CharField(required=False, max_length=250, widget=forms.Textarea, error_messages={
        'max_length': 'Keep the details under 250 characters.'})

    def clean(self):
        data = super().clean()
        if data.get('reason') == OTHER and not (data.get('details') or '').strip():
            self.add_error('details', 'Tell us the reason in a few words.')
        return data

    @property
    def text(self):
        data = self.cleaned_data
        details = ' '.join(data.get('details', '').split())
        if data['reason'] == OTHER:
            return details
        return f"{data['reason']}. {details}".strip() if details else data['reason']


def cancel_help_url(plan):
    """The Help Centre, with the category and the job already chosen: for a job that has started."""
    return f"{reverse('helpdesk:new')}?category=cancellation&job={plan.job.pk}" if plan.job else ''


@role_required('customer')
def cancel_request(request, pk):
    """The customer's confirmation page: what happens next, the exact refund, and a reason."""
    sr = get_object_or_404(ServiceRequest, pk=pk, customer=request.user)
    back = reverse('customer_portal:request_submitted', args=[sr.pk])
    plan = cancel_plan(sr)
    if not plan.allowed:
        if plan.job:
            messages.error(request, plan.blocked + ' Open a ticket and we will help you.')
            return redirect(cancel_help_url(plan))
        messages.info(request, plan.blocked)
        return redirect(back)
    form = CancelForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            done = cancellation.cancel_request(sr, request.user, form.text, role=cancellation.CUSTOMER,
                                               seen=request.POST.get('seen', ''))
        except PlanChanged as error:
            messages.warning(request, ' '.join(error.messages))
            plan = cancel_plan(sr)                        # show the new amounts; nothing was cancelled
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
            return redirect(back)
        else:
            text = f'{sr.reference} was cancelled.'
            if done.refunds:
                text += f' {cancellation.mur(done.refund_total)} is being refunded to you.'
            elif done.to_check:
                text += ' We check your payment and contact you.'
            messages.success(request, text)
            return redirect(back)
    offer = cancellation.accepted_offer(sr)
    return render(request, 'customer/cancel_request.html', {
        'sr': sr, 'plan': plan, 'form': form, 'back': back, 'handyman': offer.handyman if offer else None,
        'other': OTHER})
