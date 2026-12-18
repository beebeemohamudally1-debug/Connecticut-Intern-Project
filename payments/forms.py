from decimal import Decimal

from django import forms
from django.conf import settings
from django.core.validators import FileExtensionValidator
from django.utils import timezone

from .models import (BANK_TRANSFER, InvoicePayment, LabourEstimate, MaterialPurchaseRequest, MaterialReceipt, Payment, Quotation,
                     Refund, default_due_date, default_payment_instructions, Penalty)
from django.contrib.auth import get_user_model

class StyledMixin:
    """Adds the 'in' CSS class from style.css to every field."""

    def style_fields(self):
        for field in self.fields.values():
            field.widget.attrs['class'] = 'in'


class StyledModelForm(StyledMixin, forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class NoteForm(StyledMixin, forms.Form):
    note = forms.CharField(label='Note', widget=forms.Textarea(attrs={'rows': 3}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class QuotationForm(StyledModelForm):
    class Meta:
        model = Quotation
        fields = ['work_description', 'total_amount']
        labels = {'work_description': 'Work included', 'total_amount': 'Fixed total (MUR)'}
        widgets = {'work_description': forms.Textarea(attrs={'rows': 4})}


class ServiceQuotationForm(StyledMixin, forms.Form):
    """The handyman's Service Quotation: the labour part. Material rows are read from the page by the view.
    `services`: the services the handyman can choose (payments.quotations.services_for); the quotation
    checks use the chosen service's price range and words."""
    service = forms.ChoiceField(label='Service', choices=())
    work_to_do = forms.CharField(label='Work to be done', max_length=2000, widget=forms.Textarea(attrs={'rows': 3}))
    parts_or_areas = forms.CharField(label='Parts or areas involved', max_length=1000,
                                     widget=forms.Textarea(attrs={'rows': 2}))
    labour_amount = forms.DecimalField(label='Labour (MUR)', max_digits=10, decimal_places=2,
                                       min_value=Decimal('0.01'))
    estimated_hours = forms.DecimalField(label='Estimated hours', max_digits=6, decimal_places=2,
                                         min_value=Decimal('0.25'), max_value=Decimal('999'))
    valid_until = forms.DateField(label='Valid until (optional)', required=False,
                                  widget=forms.DateInput(attrs={'type': 'date'}),
                                  help_text='The last day the customer can answer. Leave empty to use the usual period.')
    subject_to_change = forms.BooleanField(
        label='Priced from photos: the price may change on site', required=False,
        help_text='Tick this when the customer declined an inspection. The customer sees that the price may be revised.')
    note = forms.CharField(label='Note to the customer (optional)', required=False, max_length=1000,
                           widget=forms.Textarea(attrs={'rows': 2}))

    def clean_valid_until(self):
        day = self.cleaned_data.get('valid_until')
        if day and day < timezone.localdate():
            raise forms.ValidationError('The validity date cannot be in the past.')
        return day

    def __init__(self, *args, services=(), **kwargs):
        super().__init__(*args, **kwargs)
        services = list(services)
        if len({svc.category_id for svc in services}) > 1:     # every service: group them by category
            groups = {}
            for svc in services:
                groups.setdefault(svc.category.name, []).append((str(svc.pk), svc.name))
            choices = list(groups.items())
        else:
            choices = [(str(svc.pk), svc.name) for svc in services]
        self.fields['service'].choices = [('', 'Choose the service')] + choices
        self.style_fields()
        self.fields['subject_to_change'].widget.attrs.pop('class', None)      # a tick box is not a full-width input


class PaymentForm(StyledModelForm):
    class Meta:
        model = Payment
        fields = ['amount', 'date_received', 'method', 'reference']
        labels = {
            'amount': 'Amount received (MUR)',
            'date_received': 'Date received',
            'method': 'Payment method',
            'reference': 'Reference number (optional)',
        }
        widgets = {'date_received': forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # New payments are bank transfers only (old payments keep the method they were saved with)
            self.fields['method'].choices = [(BANK_TRANSFER, 'Bank transfer')]
            self.fields['method'].initial = BANK_TRANSFER

class LabourEstimateForm(StyledModelForm):
    class Meta:
        model = LabourEstimate
        fields = ['amount', 'breakdown']
        labels = {'amount': 'Labour estimate (MUR)', 'breakdown': 'Breakdown of the work'}
        widgets = {'breakdown': forms.Textarea(attrs={'rows': 4})}


class MaterialRequestForm(StyledModelForm):
    class Meta:
        model = MaterialPurchaseRequest
        fields = ['items', 'estimated_cost']
        labels = {'items': 'Materials to buy', 'estimated_cost': 'Estimated cost (MUR)'}
        widgets = {'items': forms.Textarea(attrs={'rows': 4})}


class MaterialReceiptForm(StyledModelForm):
    class Meta:
        model = MaterialReceipt
        fields = ['image', 'amount_spent']
        labels = {'image': 'Receipt photo', 'amount_spent': 'Amount spent (MUR)'}


# ---------------------------------------------------------- invoices
def _date_widget():
    return forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')


class InvoiceIssueForm(StyledMixin, forms.Form):
    """Admin: issue a job invoice. The amounts come from the accepted quotations."""

    due_date = forms.DateField(label='Payment deadline', widget=_date_widget(), initial=default_due_date)
    payment_instructions = forms.CharField(label='Payment instructions', widget=forms.Textarea(attrs={'rows': 3}),
                                           initial=default_payment_instructions)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class InspectionInvoiceForm(StyledMixin, forms.Form):
    """Admin: issue the fixed inspection fee. The fee itself is set in settings, not typed in."""

    reason = forms.CharField(label='Reason given by handyman', widget=forms.Textarea(attrs={'rows': 3}))
    due_date = forms.DateField(label='Payment deadline', widget=_date_widget(), initial=default_due_date)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class InvoicePaymentForm(StyledMixin, forms.Form):
    """The administrator confirms ONE bank transfer: the amount that actually arrived, when, and its bank reference."""

    amount = forms.DecimalField(label='Amount actually received (MUR)', max_digits=10, decimal_places=2,
                                min_value=Decimal('0.01'))
    date_received = forms.DateField(label='Date of the transfer', widget=_date_widget())
    reference = forms.CharField(label='Bank transfer reference', max_length=60,
                                help_text='The reference on the bank statement. Each transfer has its own.')
    token = forms.UUIDField(widget=forms.HiddenInput)                       # one per page load: a refresh cannot repeat it
    submission = forms.IntegerField(required=False, widget=forms.HiddenInput)   # a transfer the customer reported

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()

    def clean_date_received(self):
        date = self.cleaned_data['date_received']
        if date > timezone.localdate():
            raise forms.ValidationError('The transfer date cannot be in the future.')
        return date


class TransferReportForm(StyledMixin, forms.Form):
    """The customer tells us about a bank transfer they made. The invoice does not change until an
    administrator checks the bank account and confirms it."""

    MAX_PROOF_BYTES = 5 * 1024 * 1024

    amount = forms.DecimalField(label='Amount you transferred (MUR)', max_digits=10, decimal_places=2,
                                min_value=Decimal('0.01'))
    date_sent = forms.DateField(label='Date of the transfer', widget=_date_widget())
    reference = forms.CharField(label='Bank transfer reference', max_length=60)
    proof = forms.FileField(label='Proof of transfer (JPG, PNG or PDF, up to 5 MB)', required=False)

    def __init__(self, *args, invoice, **kwargs):
        super().__init__(*args, **kwargs)
        self.invoice = invoice
        # Open decision in the spec (section 13): is proof compulsory? A setting, off by default.
        self.fields['proof'].required = bool(getattr(settings, 'PAYMENT_PROOF_REQUIRED', False))
        self.style_fields()

    def clean_date_sent(self):
        date = self.cleaned_data['date_sent']
        if date > timezone.localdate():
            raise forms.ValidationError('The transfer date cannot be in the future.')
        return date

    def clean_proof(self):
        proof = self.cleaned_data.get('proof')
        if proof:
            FileExtensionValidator(['jpg', 'jpeg', 'png', 'pdf'])(proof)
            if proof.size > self.MAX_PROOF_BYTES:
                raise forms.ValidationError('The file is larger than 5 MB.')
        return proof

    def clean(self):
        data = super().clean()
        amount, reference = data.get('amount'), (data.get('reference') or '').strip()
        if amount is not None and amount > self.invoice.balance:
            self.add_error('amount', f'This is more than the MUR {self.invoice.balance:,.2f} you still owe.')
        if reference and self.invoice.payments.filter(reference__iexact=reference).exists():
            self.add_error('reference', 'A transfer with this reference was already reported for this invoice.')
        return data
        widgets = {'date_received': _date_widget()}

class RefundForm(StyledMixin, forms.Form):
    """The administrator records a refund or credit on an invoice that has confirmed money."""

    kind = forms.ChoiceField(label='Type', choices=Refund.KIND_CHOICES)
    reason = forms.ChoiceField(label='Reason', choices=Refund.REASON_CHOICES)
    amount = forms.DecimalField(label='Amount (MUR)', max_digits=10, decimal_places=2, min_value=Decimal('0.01'))
    payment = forms.ModelChoiceField(label='Original payment (optional)', queryset=InvoicePayment.objects.none(),
                                     required=False)
    note = forms.CharField(label='Note (optional)', required=False, max_length=1000,
                           widget=forms.Textarea(attrs={'rows': 3}))

    def __init__(self, *args, invoice, **kwargs):
        super().__init__(*args, **kwargs)
        self.invoice = invoice
        self.fields['payment'].queryset = invoice.cleared_payments
        self.fields['payment'].label_from_instance = (
            lambda p: f'{p.reference} · MUR {p.amount:,.2f} · {p.date_received:%d/%m/%Y}')
        self.style_fields()

    def clean_amount(self):
        amount = self.cleaned_data['amount']
        if amount > self.invoice.refundable:
            raise forms.ValidationError(f'This is more than the MUR {self.invoice.refundable:,.2f} '
                                        'that can still be refunded or credited.')
        return amount


class PenaltyForm(StyledModelForm):
    class Meta:
        model = Penalty
        fields = ['user', 'request', 'reason']
        labels = {'user': 'Person', 'request': 'Related request (optional)', 'reason': 'Reason'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        User = get_user_model()
        self.fields['user'].queryset = User.objects.filter(role__in=('customer', 'handyman')).order_by('username')
        self.fields['user'].label_from_instance = lambda u: f'{u.get_full_name() or u.username} ({u.role})'
        self.fields['request'].required = False
        self.fields['request'].label_from_instance = lambda r: r.reference