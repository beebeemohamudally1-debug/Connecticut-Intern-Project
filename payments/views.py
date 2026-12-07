import uuid
from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from bookings.models import ServiceRequest, ServiceRequestAssignment

from .forms import (InspectionInvoiceForm, InvoiceIssueForm, InvoicePaymentForm, LabourEstimateForm,
                    MaterialReceiptForm, MaterialRequestForm, NoteForm, PaymentForm, QuotationForm, PenaltyForm,
                    TransferReportForm)
from .history import customer_payment_rows
from .models import (BANK_TRANSFER, Invoice, InvoicePayment, LabourEstimate, MaterialPurchaseRequest, MaterialReceipt, Payment, Quotation, Receipt,
                     inspection_fee, invoice_quotations, request_payment_state, Penalty)
from .alerts import handyman_notified_on

from django.conf import settings

def role_required(role):
    """Allow only logged-in users whose `role` matches."""
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if getattr(request.user, 'role', None) != role:
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapper
    return decorator


def _form_error(form, error):
    form.add_error(None, ' '.join(error.messages))


def _run(request, action, success):
    """Run a model action, turning rule errors into messages."""
    try:
        action()
        messages.success(request, success)
        return True
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
        return False


def _form_page(request, form, *, title, subtitle='', base, nav, button='Save', back='', extra=''):
    return render(request, 'payments/form_page.html', {
        'form': form, 'title': title, 'subtitle': subtitle, 'base_template': base,
        'nav_page': nav, 'button': button, 'back_url': back, 'extra': extra,
        'role': request.user.role,
    })


def _handyman_has_accepted(user, service_request):
    return ServiceRequestAssignment.objects.filter(
        service_request=service_request, handyman=user, status='accepted').exists()


# ============================================================ admin: labour estimates
@role_required('admin')
def estimate_list(request):
    estimates = LabourEstimate.objects.select_related('request', 'handyman')
    return render(request, 'payments/estimate_list.html', {'estimates': estimates})


@role_required('admin')
@require_POST
def estimate_action(request, pk):
    estimate = get_object_or_404(LabourEstimate, pk=pk)
    action, note = request.POST.get('action'), request.POST.get('note', '')
    if action == 'approve':
        _run(request, lambda: estimate.approve(request.user), 'Estimate approved.')
    elif action == 'reject':
        _run(request, lambda: estimate.reject(request.user, note), 'Estimate rejected.')
    elif action == 'revision':
        _run(request, lambda: estimate.request_revision(request.user, note), 'Revision requested from the handyman.')
    return redirect('payments:estimate_list')


# ================================================================ admin: quotations
@role_required('admin')
def quotation_list(request):
    quotations = Quotation.objects.select_related('request', 'request__customer').order_by('-created_at')
    return render(request, 'payments/quotation_list.html', {'quotations': quotations})


@role_required('admin')
def quotation_detail_admin(request, pk):
    quotation = get_object_or_404(Quotation.objects.select_related('request', 'request__customer', 'labour_estimate'), pk=pk)
    # Payment comes after BOTH the labour and the material quotation are accepted, so the page
    # also needs the other quotation of the same request and the request's payment state.
    other_type = Quotation.MATERIAL if quotation.quotation_type == Quotation.LABOUR else Quotation.LABOUR
    other = (quotation.request.quotations.filter(quotation_type=other_type)
             .exclude(status__in=[Quotation.CANCELLED, Quotation.DECLINED]).order_by('-created_at').first())
    # Material quotation: its receipts are shown on the page too
    purchase = getattr(quotation, 'purchase_request', None) if quotation.quotation_type == Quotation.MATERIAL else None
    receipts = list(purchase.receipts.all()) if purchase else []
    approved = sum((r.amount_spent for r in receipts if r.status == MaterialReceipt.APPROVED), Decimal('0'))
    return render(request, 'payments/quotation_admin_detail.html', {
        'quotation': quotation, 'other': other, 'request_payment': request_payment_state(quotation.request),
        'receipts': receipts, 'receipts_approved': approved,
        'receipts_difference': quotation.total_amount - approved if receipts else None,
        'handyman_notified_on': handyman_notified_on(quotation) if purchase else None,
    })


@role_required('admin')
def quotation_create(request, request_id):
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    estimate = LabourEstimate.objects.filter(pk=request.GET.get('estimate'), request=service_request,
                                             status=LabourEstimate.APPROVED).first()
    initial = {'total_amount': estimate.amount, 'work_description': estimate.breakdown} if estimate else None
    form = QuotationForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        quotation = form.save(commit=False)
        quotation.request = service_request
        quotation.created_by = request.user
        quotation.labour_estimate = estimate
        try:
            quotation.full_clean()
            quotation.save()
            if 'send' in request.POST:
                quotation.send()
        except ValidationError as error:
            _form_error(form, error)
        else:
            messages.success(request, 'Quotation sent to the customer.' if 'send' in request.POST else 'Quotation saved as a draft.')
            return redirect('payments:quotation_detail_admin', pk=quotation.pk)
    return render(request, 'payments/quotation_form.html', {'form': form, 'service_request': service_request, 'estimate': estimate})


@role_required('admin')
def quotation_edit(request, pk):
    quotation = get_object_or_404(Quotation, pk=pk)
    editable = (Quotation.DRAFT, Quotation.REVISED, Quotation.REVISION_REQUESTED)
    if quotation.status not in editable:
        messages.error(request, 'This quotation can no longer be edited.')
        return redirect('payments:quotation_detail_admin', pk=pk)
    form = QuotationForm(request.POST or None, instance=Quotation.objects.get(pk=pk))
    if request.method == 'POST' and quotation.status == Quotation.REVISION_REQUESTED:
        # FR-A-9: the customer's changes go to the handyman first. Until the handyman can send an
        # updated estimate (not in the backend yet), the admin cannot revise or re-send on their own.
        messages.error(request, 'Send the changes to the handyman first. Revising is locked until the handyman sends an updated estimate.')
        return redirect('payments:quotation_edit', pk=pk)
    if request.method == 'POST' and form.is_valid():
        total, text = form.cleaned_data['total_amount'], form.cleaned_data['work_description']
        revising = quotation.status == Quotation.REVISION_REQUESTED
        action = (lambda: quotation.revise(request.user, total, text)) if revising else (lambda: quotation.update(total, text))
        if 'send' in request.POST:   # Send to Customer: save, then send it in one step
            action_then_send = action
            action = lambda: (action_then_send(), quotation.send())
            done = 'Quotation sent to the customer.'
        else:
            done = 'Quotation revised. Send it to re-issue it.' if revising else 'Quotation updated.'
        if _run(request, action, done):
            return redirect('payments:quotation_detail_admin', pk=pk)
    # Admin layout for Edit / Revise (the shared form_page.html stays for the handyman forms)
    return render(request, 'payments/quotation_edit.html', {'form': form, 'quotation': quotation})


@role_required('admin')
@require_POST
def quotation_send(request, pk):
    quotation = get_object_or_404(Quotation, pk=pk)
    _run(request, quotation.send, 'Quotation sent to the customer.')
    return redirect(request.POST.get('next') or 'payments:quotation_list')


@role_required('admin')
@require_POST
def quotation_cancel(request, pk):
    quotation = get_object_or_404(Quotation, pk=pk)
    _run(request, lambda: quotation.cancel(request.user), 'Quotation cancelled.')
    return redirect('payments:quotation_detail_admin', pk=pk)


@role_required('admin')
def payment_record(request, quotation_id):
    quotation = get_object_or_404(Quotation, pk=quotation_id)
    if not quotation.ready_for_payment:
        messages.error(request, quotation.readiness_issue)
        return redirect('payments:quotation_list')
    form = PaymentForm(request.POST or None, initial={'amount': quotation.total_amount, 'date_received': timezone.localdate()})
    if request.method == 'POST' and form.is_valid():
        payment = form.save(commit=False)
        payment.quotation = quotation
        payment.recorded_by = request.user
        try:
            payment.save()          # applies every payment rule
        except ValidationError as error:
            _form_error(form, error)
        else:
            messages.success(request, 'Payment recorded.')
            return redirect('payments:quotation_list')
    return render(request, 'payments/payment_form.html', {'form': form, 'quotation': quotation})


# ============================================================== admin: materials
@role_required('admin')
def admin_materials(request):
    purchase_requests = (MaterialPurchaseRequest.objects
                         .select_related('request', 'request__customer', 'handyman', 'quotation', 'quotation__payment')
                         .prefetch_related('receipts'))
    receipts = MaterialReceipt.objects.select_related('purchase_request', 'purchase_request__request', 'uploaded_by')
    # Receipt totals for the Material Quotations page (reconciliation against the quotation)
    for p in purchase_requests:
        p.receipt_list = list(p.receipts.all())
        p.receipts_waiting = sum(1 for r in p.receipt_list if r.status == MaterialReceipt.SUBMITTED)
        p.approved_total = sum((r.amount_spent for r in p.receipt_list if r.status == MaterialReceipt.APPROVED), Decimal('0'))
        p.difference = (p.quotation.total_amount - p.approved_total) if p.quotation else None
        # Both quotations accepted and paid -> the service can be scheduled (FR-A-9 part C)
        labour = (p.request.quotations.filter(quotation_type=Quotation.LABOUR)
                  .exclude(status=Quotation.CANCELLED).order_by('-created_at').first())
        p.ready_to_schedule = bool(p.quotation and labour and p.quotation.status == Quotation.ACCEPTED
                                   and labour.status == Quotation.ACCEPTED
                                   and request_payment_state(p.request) == 'paid')
    return render(request, 'payments/admin_materials.html', {'purchase_requests': purchase_requests, 'receipts': receipts})


@role_required('admin')
def material_quotation_list(request):
    """Material Quotations - Quotations tab: the material quotations sent to customers (read only)."""
    quotations = (Quotation.objects.filter(quotation_type=Quotation.MATERIAL)
                  .select_related('request', 'request__customer', 'purchase_request__handyman', 'payment')
                  .order_by('-created_at'))
    return render(request, 'payments/material_quotation_list.html', {'quotations': quotations})


@role_required('admin')
@require_POST
def material_request_action(request, pk):
    purchase = get_object_or_404(MaterialPurchaseRequest, pk=pk)
    action, note = request.POST.get('action'), request.POST.get('note', '')
    if action == 'forward':
        total = request.POST.get('total') or None
        _run(request, lambda: purchase.forward(request.user, total), 'Material quotation sent to the customer.')
    elif action == 'reject':
        _run(request, lambda: purchase.reject(request.user, note), 'Purchase request rejected.')
    elif action == 'revision':
        _run(request, lambda: purchase.request_revision(request.user, note), 'Sent back to the handyman for changes.')
    return redirect('payments:admin_materials')


@role_required('admin')
@require_POST
def receipt_action(request, pk):
    receipt = get_object_or_404(MaterialReceipt, pk=pk)
    action, note = request.POST.get('action'), request.POST.get('note', '')
    if action == 'approve':
        _run(request, lambda: receipt.approve(request.user), 'Receipt approved.')
    elif action == 'reject':
        _run(request, lambda: receipt.reject(request.user, note), 'Receipt rejected.')
    return redirect('payments:admin_materials')


# ================================================================= handyman
@role_required('handyman')
def my_estimates(request):
    estimates = LabourEstimate.objects.filter(handyman=request.user).select_related('request')
    return render(request, 'payments/my_estimates.html', {'estimates': estimates})


@role_required('handyman')
def estimate_submit(request, request_id):
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    if not _handyman_has_accepted(request.user, service_request):
        raise PermissionDenied
    form = LabourEstimateForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        estimate = form.save(commit=False)
        estimate.request, estimate.handyman = service_request, request.user
        estimate.save()
        messages.success(request, 'Estimate sent to the administrator.')
        return redirect('payments:my_estimates')
    return _form_page(request, form, title='Labour estimate', subtitle=f'Request {service_request.reference}',
                      base='dashboard/handyman_base.html', nav='requests', button='Send estimate', back='payments:my_estimates')


@role_required('handyman')
def estimate_resubmit(request, pk):
    estimate = get_object_or_404(LabourEstimate, pk=pk, handyman=request.user)
    form = LabourEstimateForm(request.POST or None, instance=LabourEstimate.objects.get(pk=pk))
    if request.method == 'POST' and form.is_valid():
        if _run(request, lambda: estimate.resubmit(request.user, form.cleaned_data['amount'], form.cleaned_data['breakdown']),
                'Revised estimate sent.'):
            return redirect('payments:my_estimates')
    customer_q = next((q for q in estimate.quotations.order_by('-created_at') if q.customer_note), None)
    notes = []
    if estimate.admin_note:
        notes.append(f"Administrator's note: {estimate.admin_note}")
    if customer_q:
        notes.append(f"Customer's note: {customer_q.customer_note}")
    extra = ' '.join(notes)
    return _form_page(request, form, title='Revise estimate', subtitle=f'Request {estimate.request.reference}',
                        base='dashboard/handyman_base.html', nav='requests', button='Send revised estimate', back='payments:my_estimates', extra=extra)

@role_required('handyman')
def my_materials(request):
    purchases = (MaterialPurchaseRequest.objects.filter(handyman=request.user)
                 .select_related('request', 'quotation').prefetch_related('receipts'))
    return render(request, 'payments/my_materials.html', {'purchases': purchases})


@role_required('handyman')
def material_request_submit(request, request_id):
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    if not _handyman_has_accepted(request.user, service_request):
        raise PermissionDenied
    form = MaterialRequestForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        purchase = form.save(commit=False)
        purchase.request, purchase.handyman = service_request, request.user
        purchase.save()
        messages.success(request, 'Purchase request sent to the administrator.')
        return redirect('payments:my_materials')
    return _form_page(request, form, title='Material purchase request', subtitle=f'Request {service_request.reference}',
                      base='dashboard/handyman_base.html', nav='materials', button='Send request', back='payments:my_materials')

@role_required('handyman')
def material_request_resubmit(request, pk):
    purchase = get_object_or_404(MaterialPurchaseRequest, pk=pk, handyman=request.user)
    if purchase.status != MaterialPurchaseRequest.REVISION_REQUESTED:
        messages.error(request, 'Only a request with a revision request can be revised.')
        return redirect('payments:my_materials')
    # A separate instance, so validating the form does not change `purchase` (same trick as estimate_resubmit)
    form = MaterialRequestForm(request.POST or None, instance=MaterialPurchaseRequest.objects.get(pk=pk))
    if request.method == 'POST' and form.is_valid():
        if _run(request, lambda: purchase.resubmit(request.user, form.cleaned_data['items'],
                                                   form.cleaned_data['estimated_cost']),
                'Revised request sent.'):
            return redirect('payments:my_materials')
    extra = f"Administrator's note: {purchase.admin_note}" if purchase.admin_note else ''
    return _form_page(request, form, title='Revise material request', subtitle=f'Request {purchase.request.reference}',
                      base='dashboard/handyman_base.html', nav='materials', button='Send revised request',
                      back='payments:my_materials', extra=extra)

@role_required('handyman')
def receipt_upload(request, pk):
    purchase = get_object_or_404(MaterialPurchaseRequest, pk=pk, handyman=request.user)
    form = MaterialReceiptForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        receipt = form.save(commit=False)
        receipt.purchase_request, receipt.uploaded_by = purchase, request.user
        try:
            receipt.full_clean()
            receipt.save()
        except ValidationError as error:
            _form_error(form, error)
        else:
            messages.success(request, 'Receipt uploaded for review.')
            return redirect('payments:my_materials')
    return _form_page(request, form, title='Upload receipt', subtitle=f'Request {purchase.request.reference}',
                      base='dashboard/handyman_base.html', nav='materials', button='Upload receipt', back='payments:my_materials')


# ================================================================== customer
@role_required('customer')
def my_quotations(request):
    quotations = (Quotation.objects.filter(request__customer=request.user)
                  .exclude(status=Quotation.DRAFT).select_related('request').order_by('-created_at'))
    return render(request, 'payments/my_quotations.html', {'quotations': quotations})


@role_required('customer')
def quotation_detail(request, pk):
    quotation = get_object_or_404(Quotation.objects.exclude(status=Quotation.DRAFT), pk=pk, request__customer=request.user)
    if request.method == 'POST':
        if 'accept' in request.POST:
            _run(request, lambda: quotation.accept(request.user), 'You accepted the quotation.')
        elif 'decline' in request.POST:
            _run(request, lambda: quotation.decline(request.user), 'You declined the quotation.')
        elif 'revision' in request.POST:
            _run(request, lambda: quotation.request_revision(request.user, request.POST.get('note', '')), 'Revision requested.')
        return redirect('payments:quotation_detail', pk=pk)
    return render(request, 'payments/quotation_detail.html', {'quotation': quotation})


@role_required('customer')
def payment_history(request):
    """Every confirmed (and reported) bank transfer, each with its own receipt. Read from the same
    invoice payments as the invoice page, so the two always agree."""
    rows = customer_payment_rows(request.user)
    return render(request, 'payments/payment_history.html', {'rows': rows, 'payments': rows})

# ======================================================= admin: invoices
@role_required('admin')
def invoice_list(request):
    invoices = (Invoice.objects.select_related('request', 'request__customer')
                .prefetch_related('payments', 'receipts'))
    return render(request, 'payments/admin_invoice_list.html', {'invoices': invoices})

@role_required('admin')
def invoice_issue(request, request_id):
    """Issue the job invoice for a request whose quotations the customer accepted."""
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    labour, material = invoice_quotations(service_request)
    form = InvoiceIssueForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            invoice = Invoice.issue_job(request.user, service_request, **form.cleaned_data)
        except ValidationError as error:
            _form_error(form, error)
        else:
            messages.success(request, f'Invoice {invoice.number} issued.')
            return redirect('payments:invoice_list')
    total = (labour.total_amount if labour else 0) + (material.total_amount if material else 0)
    return render(request, 'payments/admin_issue_invoice.html', {
        'form': form, 'service_request': service_request, 'labour': labour, 'material': material, 'total': total,
    })


@role_required('admin')
def inspection_invoice_issue(request, request_id):
    """Issue the fixed inspection fee for a job that cannot be priced from photos."""
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    form = InspectionInvoiceForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            invoice = Invoice.issue_inspection(request.user, service_request, **form.cleaned_data)
        except ValidationError as error:
            _form_error(form, error)
        else:
            messages.success(request, f'Inspection invoice {invoice.number} issued.')
            return redirect('payments:invoice_list')
    assignment = (ServiceRequestAssignment.objects.filter(service_request=service_request, status='accepted')
                  .select_related('handyman').first())
    return render(request, 'payments/admin_inspection_invoice.html', {
        'form': form, 'service_request': service_request, 'fee': inspection_fee(),
        'handyman': assignment.handyman if assignment else None,
    })


@role_required('admin')
def invoice_record_payment(request, pk):
    """Confirm ONE bank transfer against an invoice. A job invoice can be paid in several transfers;
    each confirmed transfer gets its own receipt and the balance is worked out from them."""
    invoice = get_object_or_404(Invoice.objects.select_related(
        'request', 'request__customer', 'labour_quotation', 'material_quotation'), pk=pk)
    if invoice.status != Invoice.ISSUED:
        messages.error(request, 'This invoice is not awaiting payment.')
        return redirect('payments:invoice_list')
    if request.method == 'POST':
        form = InvoicePaymentForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            submission = (invoice.pending_payments.filter(pk=data['submission']).first()
                          if data['submission'] else None)
            try:
                payment, created = invoice.confirm_payment(
                    request.user, amount=data['amount'], date_received=data['date_received'],
                    reference=data['reference'], token=data['token'], submission=submission)
            except ValidationError as error:
                _form_error(form, error)
            else:
                receipt = payment.receipt
                if created:
                    left = f'MUR {receipt.balance_after:,.2f}' if receipt.balance_after else 'nothing, the invoice is paid in full'
                    messages.success(request, f'Payment of MUR {payment.amount:,.2f} confirmed. '
                                              f'Receipt {receipt.number} issued. Still to pay: {left}.')
                else:
                    messages.info(request, f'This payment was already confirmed (receipt {receipt.number}). Nothing was added twice.')
                invoice.refresh_from_db()
                if invoice.status == Invoice.PAID:
                    return redirect('payments:invoice_list')
                return redirect('payments:invoice_record_payment', pk=invoice.pk)      # confirm the next transfer
    else:
        submission = invoice.pending_payments.filter(pk=request.GET.get('submission') or 0).first()
        form = InvoicePaymentForm(initial={
            'amount': submission.amount if submission else invoice.balance,
            'date_received': submission.date_received if submission else timezone.localdate(),
            'reference': submission.reference if submission else '',
            'token': uuid.uuid4(), 'submission': submission.pk if submission else '',
        })
    return render(request, 'payments/admin_record_payment.html', {
        'form': form, 'invoice': invoice, 'cleared': invoice.cleared_payments.select_related('receipt'),
        'pending': invoice.pending_payments, 'confirmed': invoice.confirmed_total, 'balance': invoice.balance,
        'part_payment_allowed': invoice.invoice_type == Invoice.JOB})

@role_required('admin')
@require_POST
def invoice_cancel(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    _run(request, lambda: invoice.cancel(request.user), f'Invoice {invoice.number} cancelled.')
    return redirect('payments:invoice_list')


# ======================================================= customer: invoices
@role_required('customer')
def my_invoices(request):
    invoices = (Invoice.objects.filter(request__customer=request.user).exclude(status=Invoice.CANCELLED)
                .select_related('request').prefetch_related('payments', 'receipts'))
    return render(request, 'payments/customer_invoice_list.html', {'invoices': invoices})

@role_required('customer')
def invoice_detail(request, pk):
    invoice = get_object_or_404(
        Invoice.objects.exclude(status=Invoice.CANCELLED).select_related(
            'request', 'labour_quotation', 'material_quotation'),
        pk=pk, request__customer=request.user)          # customers only ever see their own
    form = None
    if invoice.status == Invoice.ISSUED:
        # The customer may tell us about a transfer they made (reference and, optionally, proof)
        form = TransferReportForm(request.POST or None, request.FILES or None, invoice=invoice)
        if request.method == 'POST' and form.is_valid():
            data = form.cleaned_data
            report = InvoicePayment(
                invoice=invoice, amount=data['amount'], date_received=data['date_sent'], method=BANK_TRANSFER,
                reference=data['reference'].strip(), status=InvoicePayment.PENDING, submitted_by=request.user)
            if data.get('proof'):
                report.proof = data['proof']
            report.save()
            messages.success(request, 'Thank you. We will check the bank account and confirm your payment. '
                                      'Your balance changes once it is confirmed.')
            return redirect('payments:invoice_detail', pk=invoice.pk)
    elif request.method == 'POST':
        messages.error(request, 'This invoice is not awaiting payment.')
        return redirect('payments:invoice_detail', pk=invoice.pk)
    template = 'payments/customer_inspection_fee.html' if invoice.is_inspection else 'payments/customer_invoice.html'
    return render(request, template, {
        'invoice': invoice, 'form': form, 'confirmed': invoice.confirmed_total, 'balance': invoice.balance,
        'cleared': invoice.cleared_payments.select_related('receipt'), 'pending': invoice.pending_payments,
        'proof_required': bool(getattr(settings, 'PAYMENT_PROOF_REQUIRED', False))})

@login_required
def receipt_detail(request, pk):
    """One receipt, for one confirmed transfer. Customers see their own; administrators can see any."""
    role = getattr(request.user, 'role', None)
    receipts = Receipt.objects.select_related(
        'invoice', 'invoice__request', 'invoice__request__customer',
        'invoice__labour_quotation', 'invoice__material_quotation', 'payment', 'payment__recorded_by')
    if role == 'admin':
        receipt = get_object_or_404(receipts, pk=pk)
    elif role == 'customer':
        receipt = get_object_or_404(receipts, pk=pk, invoice__request__customer=request.user)   # only their own
    else:
        raise PermissionDenied
    invoice = receipt.invoice
    return render(request, 'payments/customer_receipt.html', {
        'receipt': receipt, 'invoice': invoice, 'is_admin': role == 'admin',
        'base_template': 'base_admin.html' if role == 'admin' else 'base_customer.html',
        'all_receipts': invoice.receipts.order_by('issued_at', 'pk')})


@login_required
def transfer_proof(request, pk):
    """The proof file of a reported transfer. Only the customer who sent it and administrators may open it."""
    payment = get_object_or_404(InvoicePayment.objects.select_related('invoice', 'invoice__request'), pk=pk)
    role = getattr(request.user, 'role', None)
    request_ = payment.invoice.request
    owner = role == 'customer' and request_ is not None and request_.customer_id == request.user.pk
    if role != 'admin' and not owner:
        raise PermissionDenied
    if not payment.proof:
        raise Http404
    return FileResponse(payment.proof.open('rb'))

@role_required('admin')
def penalty_list(request):
    form = PenaltyForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        penalty = form.save(commit=False)
        penalty.amount = settings.PENALTY_AMOUNT
        penalty.issued_by = request.user
        penalty.save()
        messages.success(request, f'Penalty recorded for {penalty.user.get_full_name() or penalty.user.username}.')
        return redirect('payments:penalty_list')
    return render(request, 'payments/admin_penalties.html', {
        'penalties': Penalty.objects.select_related('user', 'request'),
        'form': form, 'amount': settings.PENALTY_AMOUNT})

@require_POST
@role_required('admin')
def penalty_mark_paid(request, pk):
    penalty = get_object_or_404(Penalty, pk=pk)
    _run(request, penalty.mark_paid, 'Penalty marked as paid.')
    return redirect('payments:penalty_list')

@role_required('customer')
def my_penalties(request):
    penalties = Penalty.objects.filter(user=request.user).select_related('request')
    # The keys match what customer_penalties.html already expects, so that template needs no change.
    return render(request, 'payments/customer_penalties.html', {'penalties': [{
        'date': timezone.localtime(p.issued_at).date(),
        'job_reference': p.request.reference if p.request else '-',
        'reason': p.get_reason_display(),
        'amount': p.amount,
        'status_label': p.get_status_display(),
        'paid': p.is_paid,
    } for p in penalties]})