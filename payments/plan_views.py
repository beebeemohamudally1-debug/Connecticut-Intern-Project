"""Manage plans (administrator): the subscription plans handymen can choose. The rules are in plans.py."""
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.paging import paginate

from .models import Invoice
from .plans import MAX_MONTHS, SubscriptionPlan
from .subscriptions import renewals_per_plan, subscribers_per_plan
from .views import role_required


class PlanForm(forms.ModelForm):
    class Meta:
        model = SubscriptionPlan
        fields = ['name', 'price', 'months', 'description', 'sort_order']
        labels = {'name': 'Plan name', 'description': 'Short description', 'sort_order': 'Position in the list'}
        help_texts = {
            'name': 'Handymen see this name on the plan card and on their invoice.',
            'price': 'The full price for the whole length, not per month.',
            'months': f'From 1 to {MAX_MONTHS}. 12 is one year.',
            'description': 'Optional. One line on the plan card.',
            'sort_order': 'Optional. 1 is shown first. Leave it empty to add the plan at the end.',
        }
        widgets = {
            'name': forms.TextInput(attrs={'placeholder': 'e.g. Quarterly', 'autocomplete': 'off'}),
            'price': forms.NumberInput(attrs={'placeholder': 'e.g. 4200.00', 'min': '0.01', 'step': '0.01', 'inputmode': 'decimal'}),
            'months': forms.NumberInput(attrs={'placeholder': 'e.g. 3', 'min': 1, 'max': MAX_MONTHS, 'step': 1}),
            'description': forms.TextInput(attrs={'placeholder': 'e.g. Pay every three months.'}),
            'sort_order': forms.NumberInput(attrs={'min': 1, 'max': 999, 'step': 1}),
        }
        error_messages = {
            'name': {'required': 'Enter a name for the plan.'},
            'price': {'required': 'Enter the price.', 'invalid': 'Enter the price as a number, for example 4200.00.'},
            'months': {'required': 'Enter the length in months.', 'invalid': 'Enter the length as a whole number.'},
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['sort_order'].required = False
        if not self.instance.pk:
            self.initial['sort_order'] = None
        for name, field in self.fields.items():
            described = f'{name}-help' + (f' {name}-error' if self.is_bound and name in self.errors else '')
            field.widget.attrs.update({'class': 'in', 'id': f'plan-{name}', 'aria-describedby': described})
            if self.is_bound and name in self.errors:
                field.widget.attrs['aria-invalid'] = 'true'

    def clean_name(self):
        name = ' '.join(self.cleaned_data['name'].split())
        if SubscriptionPlan.objects.filter(name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise ValidationError('Another plan already has this name.')
        return name

    def clean_sort_order(self):
        return self.cleaned_data.get('sort_order') or self.instance.sort_order or 0


def _handymen(count):
    return f"{count} handyman" if count == 1 else f"{count} handymen"


@role_required('admin')
def plan_list(request):
    subscribers, renewing = subscribers_per_plan(), renewals_per_plan()
    plans = list(SubscriptionPlan.objects.select_related('updated_by'))
    offered = sum(plan.is_active for plan in plans)
    for plan in plans:
        plan.subscribers = subscribers.get(plan.code, 0)
        plan.renewing = renewing.get(plan.code, 0)          # switching to it at their next renewal
        plan.is_last = plan.is_active and offered == 1
    pager = paginate(request, plans, noun='plan', per_page=6)
    return render(request, 'payments/admin_plans.html', {'plans': pager.rows, 'pager': pager, 'offered': offered,
                                                         'total_subscribers': sum(plan.subscribers for plan in plans)})


def _form_page(request, form, plan=None):
    others = SubscriptionPlan.objects.filter(is_active=True).order_by('months', 'price')
    if plan:
        others = others.exclude(pk=plan.pk)
    impact = None
    if plan:
        waiting = Invoice.objects.filter(invoice_type=Invoice.SUBSCRIPTION, status=Invoice.ISSUED,
                                         subscription_plan=plan.code).aggregate(n=Count('pk'))['n']
        impact = {'subscribers': subscribers_per_plan().get(plan.code, 0), 'waiting': waiting}
    return render(request, 'payments/admin_plan_form.html', {
        'form': form, 'plan': plan, 'impact': impact, 'shortest': others.first()})


@role_required('admin')
def plan_add(request):
    form = PlanForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        plan = _save(request, form)
        if plan:
            messages.success(request, f'{plan.name} was added. Handymen can choose it now.')
            return redirect('payments:plan_list')
    return _form_page(request, form)


@role_required('admin')
def plan_edit(request, pk):
    plan = get_object_or_404(SubscriptionPlan, pk=pk)
    saved = SubscriptionPlan.objects.get(pk=pk)                 # the form writes on `plan`, also when it has errors
    form = PlanForm(request.POST or None, instance=plan)
    if request.method == 'POST' and form.is_valid():
        if not form.has_changed():
            messages.info(request, f'Nothing was changed on {saved.name}.')
            return redirect('payments:plan_list')
        if _save(request, form):
            note = ''
            if {'price', 'months'} & set(form.changed_data):
                count = subscribers_per_plan().get(plan.code, 0)
                note = (f' {_handymen(count)} on this plan will see the change from their next invoice.' if count
                        else ' New invoices use the new values.')
            messages.success(request, f'{plan.name} was saved.{note}')
            return redirect('payments:plan_list')
    return _form_page(request, form, saved)


def _save(request, form):
    """Save through the plan's own rules. A rule that fails is shown on the form."""
    try:
        return form.save(commit=False).save_by(request.user)
    except ValidationError as error:
        form.add_error(None, ' '.join(error.messages))
        return None


@role_required('admin')
@require_POST
def plan_switch(request, pk):
    """Offer a plan (on=1) or stop offering it (on=0)."""
    plan = get_object_or_404(SubscriptionPlan, pk=pk)
    on = request.POST.get('on') == '1'
    try:
        plan = SubscriptionPlan.switch(plan.pk, on, request.user)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
        return redirect('payments:plan_list')
    if plan.changed:
        count = subscribers_per_plan().get(plan.code, 0)
        if on:
            text = f'{plan.name} is on offer again.'
        else:
            text = f'{plan.name} is no longer offered.' + (f' {_handymen(count)} already on it can keep it.' if count else '')
        messages.success(request, text)
    return redirect('payments:plan_list')
