"""Pages that cancel a request or change its handyman. The rules are in bookings/cancellation.py."""
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from dashboard.ranking import ranking_label
from dashboard.permissions import role_required

from . import cancellation
from .cancellation import PlanChanged, cancel_plan
from .handymen import job_limit
from .models import ServiceRequest, ServiceRequestAssignment as Offer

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
            elif done.waits:
                text += ' We check the material receipts, then refund the rest.'
            elif done.to_check:
                text += ' We check your payment and contact you.'
            messages.success(request, text)
            return redirect(back)
    offer = cancellation.accepted_offer(sr)
    return render(request, 'customer/cancel_request.html', {
        'sr': sr, 'plan': plan, 'form': form, 'back': back, 'handyman': offer.handyman if offer else None,
        'other': OTHER})


# ------------------------------------------------------------------ handyman: leave a job
class WithdrawForm(forms.Form):
    reason = forms.ChoiceField(
        choices=[(Offer.END_UNAVAILABLE, 'I am not available any more'), (Offer.END_OTHER, 'Another reason')],
        widget=forms.RadioSelect, error_messages={'required': 'Choose a reason.', 'invalid_choice': 'Choose a reason.'})
    note = forms.CharField(
        min_length=cancellation.NOTE_MIN, max_length=cancellation.NOTE_MAX, widget=forms.Textarea, error_messages={
            'required': 'Explain why you are withdrawing.',
            'min_length': f'Write at least {cancellation.NOTE_MIN} characters, so the administrator understands.',
            'max_length': f'Keep it under {cancellation.NOTE_MAX} characters.'})


@role_required('handyman')
def withdraw(request, pk):
    """The handyman leaves a job he accepted (pk: his offer). Possible until the first clock-in."""
    offer = get_object_or_404(Offer.objects.select_related('service_request__customer'), pk=pk, handyman=request.user)
    sr, back = offer.service_request, reverse('dashboard:assigned_jobs')
    issue = cancellation.withdraw_issue(offer)
    if issue:
        messages.error(request, issue)
        return redirect(back)
    form = WithdrawForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            cancellation.withdraw(offer, request.user, form.cleaned_data['note'], form.cleaned_data['reason'])
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            messages.success(request, f'You are no longer on {sr.reference}. The customer was told.')
        return redirect(back)
    return render(request, 'dashboard/handyman_withdraw.html', {
        'offer': offer, 'sr': sr, 'form': form, 'paid': cancellation.already_paid(sr),
        'bought': cancellation.materials_bought(sr, request.user), 'back': f'{back}?job=r{sr.pk}',
        'visit': sr.appointments.filter(handyman=request.user, status__in=['pending', 'confirmed']).order_by(
            'appointment_date').first()})


# ------------------------------------------------------------------ administrator: reassign, or cancel and refund
REPLACE_REASONS = [(Offer.END_NO_SHOW, 'The handyman did not show up'),
                   (Offer.END_UNAVAILABLE, 'The handyman is not available any more'),
                   (Offer.END_OTHER, 'Another reason')]


@role_required('admin')
def admin_reassign(request, pk):
    """Give a request that somebody already accepted to another handyman."""
    sr = get_object_or_404(ServiceRequest.objects.select_related('customer'), pk=pk)
    back = reverse('bookings:admin_request_detail', args=[pk])
    issue = cancellation.reassign_issue(sr)
    if issue:
        messages.error(request, issue)
        return redirect(back)
    current = cancellation.accepted_offer(sr)
    handymen = cancellation.replacements(sr)
    sent = {'handyman': request.POST.get('handyman', ''), 'reason': request.POST.get('reason', ''),
            'note': request.POST.get('note', ''), 'over_limit': request.POST.get('over_limit') == 'on'}
    if request.method == 'POST':
        chosen = next((h for h in handymen if h['id'] == sent['handyman']), None)
        if chosen is None:
            messages.error(request, 'Choose one of the handymen in the list.')
        else:
            try:
                cancellation.reassign(sr, request.user, chosen['user'], reason=sent['reason'], note=sent['note'],
                                      over_limit=sent['over_limit'])
            except ValidationError as error:
                messages.error(request, ' '.join(error.messages))
            else:
                messages.success(request, f"{sr.reference} was offered to {chosen['name']}. You will be told when they answer.")
                return redirect(back)
    left = (sr.handyman_responses.select_related('handyman').filter(status=Offer.STATUS_ENDED)
            .order_by('-ended_at', '-pk').first())
    return render(request, 'bookings/admin_reassign.html', {
        'sr': sr, 'back': back, 'current': current, 'left': left, 'handymen': handymen, 'sent': sent,
        'any_full': any(h['full'] for h in handymen), 'job_limit': job_limit(),
        'reasons': REPLACE_REASONS, 'order': ranking_label(), 'price': cancellation.earlier_price(sr),
        'paid': cancellation.already_paid(sr), 'first': cancellation.reassign_first(sr),
        'waiting': sr.handyman_responses.select_related('handyman').filter(status=Offer.STATUS_SENT).first()})


@role_required('admin')
def admin_cancel(request, pk):
    """Cancel a request that a handyman already accepted, and refund what the rules say."""
    sr = get_object_or_404(ServiceRequest.objects.select_related('customer'), pk=pk)
    back = reverse('bookings:admin_request_detail', args=[pk])
    plans = {'customer': cancel_plan(sr), 'handyconnect': cancel_plan(sr, by_customer=False)}
    if not plans['customer'].allowed:
        messages.error(request, plans['customer'].blocked)
        return redirect(back)
    reason, asked = request.POST.get('reason', ''), request.POST.get('asked', '')
    if request.method == 'POST' and asked not in plans:
        messages.error(request, 'Say who is cancelling: it decides whether the processing fee is refunded.')
    elif request.method == 'POST':
        try:
            done = cancellation.cancel_request(sr, request.user, reason, role=cancellation.ADMIN,
                                               seen=request.POST.get(f'seen_{asked}', ''), by_customer=asked == 'customer')
        except PlanChanged as error:
            messages.warning(request, ' '.join(error.messages))
            plans = {'customer': cancel_plan(sr), 'handyconnect': cancel_plan(sr, by_customer=False)}
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
        else:
            messages.success(request, f'{sr.reference} was cancelled. The customer was told.' + (
                f' Send the refund of {cancellation.mur(done.refund_total)} from Refunds and credits.' if done.refunds else ''))
            return redirect(back)
    return render(request, 'bookings/admin_cancel_request.html', {
        'sr': sr, 'back': back, 'reason': reason, 'asked': asked, 'offer': cancellation.accepted_offer(sr),
        'options': [{'value': 'customer', 'label': 'The customer asked to cancel', 'plan': plans['customer']},
                    {'value': 'handyconnect', 'label': 'HandyConnect cancels', 'plan': plans['handyconnect']}]})


@require_POST
@role_required('admin')
def admin_keep_rest(request, pk):
    """A cancelled request: the administrator decides that the money still open is not refunded."""
    sr = get_object_or_404(ServiceRequest, pk=pk)
    try:
        kept = cancellation.keep_rest(sr, request.user, request.POST.get('note', ''))
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, f'{cancellation.mur(kept)} is kept. The customer was told why.')
    return redirect('bookings:admin_request_detail', pk=pk)
