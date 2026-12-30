import uuid
from decimal import Decimal
from functools import wraps
from dashboard.pagination import paginate as handyman_paginate
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from site_settings.values import current as current_settings
from .material_navigation import material_request_url as _material_request_url
from accounts.paging import paginate
from archive.services import in_lists, materials_in_lists
from bookings.models import ServiceRequest, ServiceRequestAssignment
from bookings.services import can_choose_another
from notifications.services import notify_admins, notify_user

from .forms import (InspectionInvoiceForm, InvoiceIssueForm, InvoicePaymentForm, LabourEstimateForm,
                    MaterialReceiptForm, MaterialRequestForm, NoteForm, PaymentForm, PenaltyForm, QuotationForm,
                    RefundForm, ServiceQuotationForm, TransferReportForm)
from .history import customer_payment_rows
from .models import (BANK_TRANSFER, CustomerMaterial, Invoice, InvoicePayment, LabourEstimate, MaterialPurchaseRequest, MaterialReceipt,
                     Payment, Penalty, Quotation, QuotationLine, Receipt, Refund, inspection_fee, invoice_amounts,
                     invoice_quotations, processing_fee_percent, request_payment_state)
from .alerts import handyman_for, handyman_notified_on
from . import auto_invoice
from . import quotations as service_quotes
from . import admin_lists
from . import new_price
from . import payment_notices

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


def _form_page(request, form, *, title, subtitle='', base, nav,
               button='Save', back='', extra='', back_href=''):
    return render(request, 'payments/form_page.html', {
        'form': form,
        'title': title,
        'subtitle': subtitle,
        'base_template': base,
        'nav_page': nav,
        'button': button,
        'back_url': back,
        'back_href': back_href,
        'extra': extra,
        'role': request.user.role,
    })


def _next_or(request, default, *args):
    """Go back to the page the form was opened from (?next=), if it is on this site; else `default`."""
    nxt = request.POST.get('next') or request.GET.get('next') or ''
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return redirect(nxt)
    return redirect(default, *args)


def _send_purchase_request(request, purchase):
    """Send a submitted or revised purchase request straight to the customer, or hold it for the administrator."""
    from notifications.services import notify_admins, notify_user
    reason = purchase.hold_reason()
    try:
        quotation = None if reason else purchase.send_to_customer()
    except ValidationError as error:
        quotation, reason = None, ' '.join(error.messages)
    ref = purchase.request.reference
    if quotation is not None:
        notify_user(purchase.request.customer, 'quotation', 'Material cost to approve',
                    f'{ref} · MUR {quotation.total_amount} for materials. Please approve it before the handyman buys them.',
                    url=reverse('payments:quotation_detail', args=[quotation.pk]))
        messages.success(request, 'Material request sent to the customer for approval. Buy the materials only after they approve.')
    else:
        notify_admins('quotation', 'Material request to check',
                      f'{ref} · MUR {purchase.estimated_cost} for materials. {reason}',
                      url=reverse('payments:admin_materials'))
        messages.success(request, f'Material request sent to the administrator to check first. {reason}')


def _handyman_has_accepted(user, service_request):
    return ServiceRequestAssignment.objects.filter(
        service_request=service_request, handyman=user, status='accepted').exists()


# ============================================================ admin: labour estimates
@role_required('admin')
def estimate_list(request):
    """Earlier estimates: labour estimates from the process before Service Quotations (reviewed here)."""
    estimates = list(LabourEstimate.objects.exclude(quotations__quotation_type=Quotation.SERVICE)
                     .select_related('request', 'request__customer', 'handyman'))
    shown, counts, customers, filters = admin_lists.build(
        estimates, request, admin_lists.estimate_status, admin_lists.estimate_text,
        ['review', 'ready', 'handyman', 'quoted'])
    pager = paginate(request, shown, noun='estimate', find=filters.find, key_of=lambda e: f'est-{e.pk}')
    return render(request, 'payments/estimate_list.html', {
        'estimates': pager.rows, 'pager': pager, 'counts': counts, 'customers': customers,
        'filters': filters, 'any_rows': bool(estimates)})


@role_required('admin')
@require_POST
def estimate_action(request, pk):
    estimate = get_object_or_404(LabourEstimate, pk=pk)
    action, note = request.POST.get('action'), request.POST.get('note', '')
    if estimate.quotations.filter(status=Quotation.REVISION_REQUESTED).exists():
        messages.error(request, 'Review this update from its quotation details page.')
        return redirect('payments:quotation_detail_admin', pk=estimate.quotations.get(status=Quotation.REVISION_REQUESTED).pk)
    if action == 'approve':
        _run(request, lambda: estimate.approve(request.user), 'Estimate approved.')
    elif action == 'reject':
        _run(request, lambda: estimate.reject(request.user, note), 'Estimate rejected.')
    elif action == 'revision':
        _run(request, lambda: estimate.request_revision(request.user, note), 'Revision requested from the handyman.')
    # back to the page that holds this estimate (the "Estimate approved" pop-up needs its row)
    return redirect(reverse('payments:estimate_list') + f'?find=est-{estimate.pk}')


# ================================================================ admin: quotations
@role_required('admin')
def quotation_list(request):
    """Service Quotations (view only): the handymen's Service Quotations (latest version of each) and the
    older labour quotations. Material quotations are on Material Quotations."""
    quotations = (in_lists(Quotation.objects.filter(quotation_type__in=[Quotation.SERVICE, Quotation.LABOUR]),
                           'quotations', request.user)       # the archived ones are on the Archive page
                  .exclude(status=Quotation.REPLACED)
                  .select_related('request', 'request__customer', 'labour_estimate__handyman', 'payment', 'service')
                  .order_by('-created_at'))
    quotations = list(quotations)
    shown, counts, customers, filters = admin_lists.build(
        quotations, request, admin_lists.quotation_status,
        lambda q: admin_lists.quotation_text(q, q.labour_estimate.handyman if q.labour_estimate_id else None),
        ['held', 'pending', 'revision', 'unpaid'])
    pager = paginate(request, shown, noun='quotation', order='Latest update first')
    for q in pager.rows:
        q.ra_actions = _held_actions(q)                  # Approve / Return a held quotation (section 6.12)
    return render(request, 'payments/quotation_list.html', {
        'quotations': pager.rows, 'pager': pager, 'counts': counts, 'customers': customers,
        'filters': filters, 'any_rows': bool(quotations)})


def _held_actions(q):
    """A Service Quotation held by a quotation check: approve it (sent to the customer) or return it to the
    handyman, the same as on the quotation page (quotation_check)."""
    if q.status != Quotation.HELD or q.quotation_type != Quotation.SERVICE:
        return []
    url = reverse('payments:quotation_check', args=[q.pk])
    reasons = [f'Held because: {line}' for line in q.hold_reason_list]
    approve = {'label': 'Approve', 'tone': 'ok', 'url': url, 'fields': 'action=approve', 'notes': reasons,
               'title': f'Approve {q.number}?', 'confirm': 'Approve and send',
               'text': f'The quotation of MUR {q.total_amount:,.2f} is sent to the customer, and the handyman is told.'}
    if service_quotes.needs_provider_confirmation(q.request):        # done on the quotation page first
        approve.update(blocked='Confirm who provides the materials first.', link_label='Open the quotation',
                       link=reverse('payments:quotation_detail_admin', args=[q.pk]))
    return [
        approve,
        {'label': 'Return', 'tone': 'bad', 'url': url, 'fields': 'action=return', 'notes': reasons,
         'title': f'Return {q.number} to the handyman?', 'confirm': 'Return to handyman',
         'reason': 'required', 'reason_name': 'note', 'reason_label': 'What should the handyman change?',
         'reason_max': 1000, 'text': 'The customer does not see it. The handyman corrects it and sends a new version.'},
    ]


@role_required('admin')
def quotation_detail_admin(request, pk):
    quotation = get_object_or_404(Quotation.objects.select_related('request', 'request__customer', 'labour_estimate'), pk=pk)
    if quotation.is_extra:          # shown on its Service Quotation's page
        keep = '?from=materials' if request.GET.get('from') == 'materials' else ''
        return redirect(reverse('payments:quotation_detail_admin', args=[quotation.extra_for_id]) + keep + '#higher-cost')
    if quotation.is_service:
        return _service_quotation_admin(request, quotation)
    # Payment comes after BOTH the labour and the material quotation are accepted, so the page
    # also needs the other quotation of the same request and the request's payment state.
    other_type = Quotation.MATERIAL if quotation.quotation_type == Quotation.LABOUR else Quotation.LABOUR
    other = (quotation.request.quotations.filter(quotation_type=other_type)
             .exclude(status__in=[Quotation.CANCELLED, Quotation.DECLINED]).order_by('-created_at').first())
    # Material quotation: its receipts are shown on the page too
    purchase = getattr(quotation, 'purchase_request', None) if quotation.quotation_type == Quotation.MATERIAL else None
    revision_source = purchase or quotation.labour_estimate
    revision_requested_status = (MaterialPurchaseRequest.REVISION_REQUESTED if purchase
                                  else LabourEstimate.REVISION_REQUESTED)
    revision_returned_status = MaterialPurchaseRequest.SUBMITTED if purchase else LabourEstimate.SUBMITTED
    receipts = list(purchase.receipts.all()) if purchase else []
    approved = sum((r.amount_spent for r in receipts if r.status == MaterialReceipt.APPROVED), Decimal('0'))
    return render(request, 'payments/quotation_admin_detail.html', {
        'quotation': quotation, 'other': other, 'request_payment': request_payment_state(quotation.request),
        'receipts': receipts, 'receipts_approved': approved,
        'receipts_difference': quotation.total_amount - approved if receipts else None,
        'handyman_notified_on': handyman_notified_on(quotation) if purchase else None,
        'handyman_update_sent': bool(revision_source and revision_source.status == revision_requested_status),
        'handyman_update_received': bool(
            quotation.status == Quotation.REVISION_REQUESTED and revision_source
            and revision_source.status == revision_returned_status
        ),
    })


def _service_quotation_admin(request, quotation):
    """Service Quotation details for the administrator: view only. The handyman prices and sends it; the
    administrator sees the lines, the customer's answer and every version, and can cancel it."""
    purchase = getattr(quotation, 'purchase_request', None)
    return render(request, 'payments/quotation_admin_service.html', {
        'quotation': quotation, 'lines': quotation.lines.all(), 'versions': service_quotes.versions(quotation),
        'latest': service_quotes.latest_version(quotation), 'purchase': purchase,
        'receipts': list(purchase.receipts.all()) if purchase else [],
        'higher_costs': list(quotation.extra_costs.order_by('-created_at')),
        'approved_materials': service_quotes.approved_materials(quotation),
        'from_materials': request.GET.get('from') == 'materials',
        'customer_materials': list(quotation.customer_materials.all()),
        'confirm_provider': quotation.status == Quotation.HELD and current_settings().confirm_materials_provider,
        'provider_choices': ServiceRequest.MATERIALS_CHOICES,
    })


@role_required('admin')
@require_POST
def quotation_check(request, pk):
    """Approve or return a held service or on-site additional quotation."""
    quotation = get_object_or_404(
        Quotation.objects.filter(
            Q(quotation_type=Quotation.SERVICE)
            | Q(quotation_type=Quotation.EXTRA, on_site=True)
        ),
        pk=pk,
    )

    action = request.POST.get('action')
    note = request.POST.get('note', '')

    try:
        if action == 'approve':
            service_quotes.approve_held(request.user, quotation)
            messages.success(
                request,
                'Quotation approved and sent to the customer.'
            )
        elif action == 'return':
            service_quotes.return_held(
                request.user, quotation, note
            )
            messages.success(
                request,
                'Quotation returned to the handyman.'
            )
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))

    from accounts.row_actions import back           # a Service Quotations row comes back to its list
    return back(request, 'payments:quotation_detail_admin', pk)


@role_required('admin')
@require_POST
def quotation_confirm_provider(request, pk):
    """The administrator confirms, or corrects, who provides the materials for a held quotation."""
    quotation = get_object_or_404(Quotation, pk=pk, quotation_type=Quotation.SERVICE)
    try:
        changed = service_quotes.confirm_materials_provider(request.user, quotation, request.POST.get('provider', ''))
        messages.success(request, 'Materials provider changed. The customer and the handyman were told.'
                         if changed else 'Materials provider confirmed.')
        quotation.refresh_from_db()
        if quotation.status == Quotation.RETURNED:
            messages.info(request, 'The quotation no longer matched, so it was returned to the handyman.')
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    return redirect('payments:quotation_detail_admin', pk=pk)


def _uses_service_quotation(service_request):
    return service_request.quotations.filter(quotation_type=Quotation.SERVICE).exists()


@role_required('admin')
def quotation_create(request, request_id):
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    if _uses_service_quotation(service_request):
        messages.error(request, 'The handyman prices this request in a Service Quotation, so there is nothing to prepare.')
        return redirect('payments:quotation_list')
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
    if quotation.is_service:
        messages.error(request, 'A Service Quotation is changed by the handyman, not edited here.')
        return redirect('payments:quotation_detail_admin', pk=pk)
    editable = (Quotation.DRAFT, Quotation.REVISED, Quotation.REVISION_REQUESTED)
    if quotation.status not in editable:
        messages.error(request, 'This quotation can no longer be edited.')
        return redirect('payments:quotation_detail_admin', pk=pk)
    purchase = getattr(quotation, 'purchase_request', None) if quotation.quotation_type == Quotation.MATERIAL else None
    estimate = quotation.labour_estimate if quotation.quotation_type == Quotation.LABOUR else None
    source = purchase or estimate
    initial = None
    if quotation.status == Quotation.REVISION_REQUESTED:
        returned_status = MaterialPurchaseRequest.SUBMITTED if purchase else LabourEstimate.SUBMITTED
        if not source or source.status != returned_status:
            messages.error(request, 'The handyman must send the requested update before you can revise this quotation.')
            return redirect('payments:quotation_detail_admin', pk=pk)
        initial = ({'work_description': purchase.items, 'total_amount': purchase.estimated_cost}
                   if purchase else {'work_description': estimate.breakdown, 'total_amount': quotation.total_amount})
    form = QuotationForm(request.POST or None, instance=quotation, initial=initial)
    if request.method == 'POST' and form.is_valid():
        total, text = form.cleaned_data['total_amount'], form.cleaned_data['work_description']
        revising = quotation.status == Quotation.REVISION_REQUESTED
        try:
            with transaction.atomic():
                quotation.revise(request.user, total, text) if revising else quotation.update(total, text)
                if 'send' in request.POST:
                    quotation.send()
                    _complete_handyman_revision(quotation, request.user)
        except ValidationError as error:
            _form_error(form, error)
        else:
            done = ('Quotation sent to the customer.' if 'send' in request.POST else
                    'Quotation revised. Send it to re-issue it.' if revising else 'Quotation updated.')
            messages.success(request, done)
            return redirect('payments:quotation_detail_admin', pk=pk)
    # Admin layout for Edit / Revise (the shared form_page.html stays for the handyman forms)
    return render(request, 'payments/quotation_edit.html', {
        'form': form, 'quotation': quotation, 'purchase': purchase, 'estimate': estimate,
    })


def _complete_handyman_revision(quotation, by):
    """Mark the source estimate/request reviewed after its revised quotation is re-issued."""
    if quotation.quotation_type == Quotation.LABOUR and quotation.labour_estimate_id:
        estimate = quotation.labour_estimate
        if estimate.status == LabourEstimate.SUBMITTED:
            estimate.approve(by)
    elif quotation.quotation_type == Quotation.MATERIAL:
        purchase = getattr(quotation, 'purchase_request', None)
        if purchase and purchase.status == MaterialPurchaseRequest.SUBMITTED:
            purchase.complete_revision(by)


@role_required('admin')
@require_POST
def quotation_send_to_handyman(request, pk):
    quotation = get_object_or_404(
        Quotation.objects.select_related('request', 'labour_estimate'), pk=pk
    )
    if quotation.status != Quotation.REVISION_REQUESTED:
        messages.error(request, 'Only a quotation with customer requested changes can be sent to the handyman.')
        return redirect('payments:quotation_detail_admin', pk=pk)
    note = (request.POST.get('note') or quotation.customer_note or '').strip()
    if not note:
        messages.error(request, 'Add a note explaining what the handyman should update.')
        return redirect('payments:quotation_detail_admin', pk=pk)

    try:
        with transaction.atomic():
            if quotation.quotation_type == Quotation.MATERIAL:
                purchase = get_object_or_404(MaterialPurchaseRequest, quotation=quotation)
                purchase.request_revision(request.user, note)
                handyman, destination = purchase.handyman, _material_request_url(purchase)
            else:
                estimate = quotation.labour_estimate
                handyman = estimate.handyman if estimate else handyman_for(quotation)
                if handyman is None:
                    raise ValidationError('No handyman is linked to this quotation.')
                if estimate is None:
                    estimate = LabourEstimate.objects.create(
                        request=quotation.request, handyman=handyman,
                        amount=quotation.total_amount, breakdown=quotation.work_description,
                    )
                    quotation.labour_estimate = estimate
                    quotation.save(update_fields=['labour_estimate'])
                estimate.request_revision(request.user, note)
                destination = reverse('payments:my_estimates')
            notify_user(
                handyman, 'quotation', 'Quotation update requested',
                f'The administrator sent you a quotation update request for '
                f'{quotation.request.reference}: {note}', destination,
            )
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, 'The update request was sent to the handyman.')
    return redirect('payments:quotation_detail_admin', pk=pk)


@role_required('admin')
@require_POST
def quotation_send(request, pk):
    quotation = get_object_or_404(Quotation, pk=pk)
    if quotation.is_service:
        messages.error(request, 'A Service Quotation is sent automatically when the handyman submits it.')
        return redirect('payments:quotation_detail_admin', pk=pk)
    try:
        with transaction.atomic():
            quotation.send()
            _complete_handyman_revision(quotation, request.user)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, 'Quotation sent to the customer.')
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
def _small_number(text):
    """The id in an address, or None."""
    return int(text) if text.isascii() and text.isdigit() and len(text) < 12 else None


@role_required('admin')
def admin_materials(request):
    # The archived ones are on the Archive page. One opened from a link (?find=mr-5 or rc-7) is still shown here.
    kind, _, number = request.GET.get('find', '').partition('-')
    linked = _small_number(number)
    if kind == 'rc' and linked:
        linked = MaterialReceipt.objects.filter(pk=linked).values_list('purchase_request', flat=True).first()
    purchase_requests = (materials_in_lists(MaterialPurchaseRequest.objects.all(), request.user, keep=linked)
                         .select_related('request', 'request__customer', 'handyman', 'quotation', 'quotation__payment')
                         .prefetch_related('receipts'))
    receipts = MaterialReceipt.objects.select_related('purchase_request', 'purchase_request__request', 'uploaded_by')
    # Receipt totals for the Material Quotations page (reconciliation against the quotation)
    for p in purchase_requests:
        p.receipt_list = list(p.receipts.all())
        p.receipts_waiting = sum(1 for r in p.receipt_list if r.status == MaterialReceipt.SUBMITTED)
        p.approved_total = sum((r.amount_spent for r in p.receipt_list if r.status == MaterialReceipt.APPROVED), Decimal('0'))
        # A Service Quotation holds labour too, so only its materials part is compared with the receipts.
        # If the customer approved a higher material cost, the receipts are compared with that amount.
        p.quoted_materials = ((p.quotation.materials_amount if p.quotation.is_service else p.quotation.total_amount)
                              if p.quotation else None)
        p.material_total = (service_quotes.approved_materials(p.quotation)
                            if p.quotation and p.quotation.is_service else p.quoted_materials)
        p.higher_cost_approved = p.quotation is not None and p.material_total != p.quoted_materials
        p.difference = (p.material_total - p.approved_total) if p.quotation else None
        # Both quotations accepted and paid -> the service can be scheduled (FR-A-9 part C)
        labour = (p.quotation if p.quotation and p.quotation.is_service else
                  p.request.quotations.filter(quotation_type=Quotation.LABOUR)
                  .exclude(status=Quotation.CANCELLED).order_by('-created_at').first())
        p.ready_to_schedule = bool(p.quotation and labour and p.quotation.status == Quotation.ACCEPTED
                                   and labour.status == Quotation.ACCEPTED
                                   and request_payment_state(p.request) == 'paid')
    purchase_requests = list(purchase_requests)
    for p in purchase_requests:
        p.updated = admin_lists.purchase_updated(p)
    shown, counts, _customers, filters = admin_lists.build(
        purchase_requests, request, admin_lists.purchase_stage, admin_lists.purchase_text,
        ['admin', 'customer', 'receipts', 'accepted'])
    keys = {'mr': lambda p: f'mr-{p.pk}', 'rc': lambda p: f'rc-{p.pk}'}
    pager = paginate(request, shown, noun='request', order='Newest first', find=filters.find,
                     key_of=keys.get(filters.find.split('-')[0]))
    return render(request, 'payments/admin_materials.html', {
        'purchase_requests': pager.rows, 'receipts': receipts, 'pager': pager, 'counts': counts,
        'filters': filters, 'any_rows': bool(purchase_requests)})


@role_required('admin')
def material_quotation_list(request):
    """Material Quotations - Quotations tab: the material quotations sent to customers (read only)."""
    # Older material quotations, plus the materials part of each Service Quotation that has materials
    quotations = (in_lists(Quotation.objects.filter(Q(quotation_type=Quotation.MATERIAL)
                                                    | Q(quotation_type=Quotation.SERVICE, materials_amount__gt=0)),
                           'quotations', request.user)
                  .exclude(status=Quotation.REPLACED)
                  .select_related('request', 'request__customer', 'purchase_request__handyman',
                                  'labour_estimate__handyman', 'payment')
                  .order_by('-created_at'))
    quotations = list(quotations)
    for q in quotations:
        purchase = getattr(q, 'purchase_request', None)
        q.list_handyman = q.handyman or (purchase.handyman if purchase else None)
    shown, counts, customers, filters = admin_lists.build(
        quotations, request, admin_lists.quotation_status,
        lambda q: admin_lists.quotation_text(q, q.list_handyman),
        ['pending', 'revision', 'unpaid', 'paid'])
    pager = paginate(request, shown, noun='quotation', order='Latest update first')
    for q in pager.rows:
        q.ra_actions = _held_actions(q)                  # the same quotation as on Service Quotations
    return render(request, 'payments/material_quotation_list.html', {
        'quotations': pager.rows, 'pager': pager, 'counts': counts, 'customers': customers,
        'filters': filters, 'any_rows': bool(quotations)})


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
        if _run(request, lambda: purchase.request_revision(request.user, note), 'Sent back to the handyman for changes.'):
            notify_user(
                purchase.handyman, 'quotation', 'Material request update requested',
                f'The administrator asked you to revise the material request for '
                f'{purchase.request.reference}: {note.strip()}', _material_request_url(purchase),
            )
    return redirect('payments:admin_materials')


@role_required('admin')
@require_POST
def receipt_action(request, pk):
    from jobs.models import Job
    from .completion import confirmation_blocker

    receipt = get_object_or_404(MaterialReceipt, pk=pk)
    purchase = receipt.purchase_request

    if purchase.quotation and purchase.quotation.is_service:
        job = Job.objects.filter(
            service_request_id=purchase.request_id,
            handyman_id=purchase.handyman_id,
        ).exclude(
            status=Job.CANCELLED,
        ).order_by('-pk').first()

        if job is not None:
            if job.status != Job.COMPLETED:
                messages.error(
                    request,
                    'Material receipts can only be reviewed '
                    'after the job has been completed.',
                )
                return _next_or(request, 'payments:admin_materials')

            blocker = confirmation_blocker(job)

            if blocker:
                messages.error(request, blocker)
                return _next_or(request, 'payments:admin_materials')

    action = request.POST.get('action')
    note = request.POST.get('note', '')

    if action == 'approve':
        done = _run(
            request,
            lambda: receipt.approve(request.user),
            'Receipt approved.',
        )

    elif action == 'reject':
        done = _run(
            request,
            lambda: receipt.reject(request.user, note),
            'Receipt rejected.',
        )

    elif action == 'close_rejected':
        done = _run(
            request,
            lambda: receipt.close_without_replacement(request.user, note),
            'Rejected receipt closed without a replacement.',
        )

    else:
        done = False

    if done:
        final = service_quotes.send_final_if_ready(purchase)

        if final is not None:
            messages.success(
                request,
                f'Every receipt is reviewed: the final '
                f'material quotation '
                f'(MUR {final.total_amount:,.2f}) '
                'was sent to the customer.',
            )

        from bookings.cancellation import settle_receipts     # local import avoids a circular import
        refunded = settle_receipts(purchase.request)          # a refund that waited for this review
        if refunded is not None:
            messages.success(request, f'Every receipt of {purchase.request.reference} is reviewed. ' + (
                f'A refund of MUR {refunded:,.2f} was created: send it from Refunds and credits.' if refunded
                else 'Nothing is left to refund.'))

    return _next_or(request, 'payments:admin_materials')

# ================================================================= handyman
@role_required('handyman')
def my_estimates(request):
    """Display the handyman's quotation lists with independent pagination."""

    waiting = sorted(
        service_quotes.waiting_for_quotation(request.user),
        key=lambda sr: (sr.created_at, sr.pk),
        reverse=True,
    )

    quotes = (
        in_lists(Quotation.objects.filter(
            quotation_type=Quotation.SERVICE,
            labour_estimate__handyman=request.user,
        ), 'quotations', request.user)
        .exclude(status=Quotation.REPLACED)
        .select_related('request', 'request__customer', 'payment')
        .order_by('-created_at', '-pk')
    )

    earlier = (
        LabourEstimate.objects.filter(handyman=request.user)
        .exclude(quotations__quotation_type=Quotation.SERVICE)
        .select_related('request')
        .order_by('-pk')
    )

    waiting_pagination = handyman_paginate(
        request,
        waiting,
        parameter='waiting_page',
        anchor='waiting-quotations',
    )

    quotation_pagination = handyman_paginate(
        request,
        quotes,
        parameter='quotation_page',
        anchor='sent-quotations',
    )

    estimate_pagination = handyman_paginate(
        request,
        earlier,
        parameter='estimate_page',
        anchor='earlier-estimates',
    )

    return render(request, 'payments/my_estimates.html', {
        'waiting': waiting_pagination['page'].object_list,
        'quotations': quotation_pagination['page'].object_list,
        'estimates': estimate_pagination['page'].object_list,
        'waiting_pagination': waiting_pagination,
        'quotation_pagination': quotation_pagination,
        'estimate_pagination': estimate_pagination,
    })


def _material_rows(post):
    """The material rows posted by the quotation form (material_description, _quantity, _unit_price lists)."""
    return [{'description': d, 'quantity': q, 'unit_price': p} for d, q, p in zip(
        post.getlist('material_description'), post.getlist('material_quantity'), post.getlist('material_unit_price'))]


def _customer_material_rows(post):
    """The items the customer supplies, posted by the quotation form (supply_description, supply_quantity lists)."""
    return [{'description': d, 'quantity': q} for d, q in zip(
        post.getlist('supply_description'), post.getlist('supply_quantity'))]


def _sent_or_held_message(request, quotation):
    version = f'Version {quotation.revision_number}' if quotation.previous_id else 'Quotation'
    if quotation.status == Quotation.HELD:
        messages.warning(request, f'{version} saved: MUR {quotation.total_amount:,.2f}. The administrator checks it '
                                  'before it goes to the customer.')
    else:
        messages.success(request, f'{version} sent to the customer: MUR {quotation.total_amount:,.2f}.')


def _quotation_form_page(request, service_request, *, form, rows, supplies=(), quotation=None):
    return render(request, 'payments/handyman_quotation_form.html', {
        'form': form, 'rows': rows or [{}], 'supplies': list(supplies) or [{}],
        # The customer's own list: not when the handyman buys the materials (unless rows are already filled in)
        # The handyman's priced materials: not when the customer provides them (unless rows are already filled in)
        'handyman_materials': (service_request.materials_provider != ServiceRequest.MATERIALS_CUSTOMER
                               or any(row.get('description') for row in rows)),
        'customer_supplies': (service_request.materials_provider != ServiceRequest.MATERIALS_HANDYMAN
                              or any(row.get('description') for row in supplies)), 'service_request': service_request, 'quotation': quotation,
def _quotation_form_page(request, service_request, *, form, rows, quotation=None):
    from bookings.cancellation import earlier_price           # local import avoids a circular import
    return render(request, 'payments/handyman_quotation_form.html', {
        'price': earlier_price(service_request),              # the customer already paid the first handyman's price
        'form': form, 'rows': rows or [{}], 'service_request': service_request, 'quotation': quotation,
        'fee_percent': processing_fee_percent(),
    })


@role_required('handyman')
def estimate_submit(request, request_id):
    """New Service Quotation: labour, materials (if the handyman provides them) and a note.
    It goes straight to the customer, with the fee added to labour."""
    service_request = get_object_or_404(ServiceRequest.objects.select_related('customer'), pk=request_id)
    if not _handyman_has_accepted(request.user, service_request):
        raise PermissionDenied
    reason = service_quotes.can_quote(request.user, service_request)
    if reason:
        messages.error(request, reason)
        return redirect('payments:my_estimates')
    form = ServiceQuotationForm(request.POST or None, services=service_quotes.services_for(service_request))
    rows = _material_rows(request.POST) if request.method == 'POST' else []
    supplies = _customer_material_rows(request.POST) if request.method == 'POST' else []
    if request.method == 'POST' and form.is_valid():
        try:
            quotation = service_quotes.submit_service_quotation(request.user, service_request, materials=rows,
                                                                customer_materials=supplies, **form.cleaned_data)
        except ValidationError as error:
            _form_error(form, error)
        else:
            _sent_or_held_message(request, quotation)
            return redirect('payments:handyman_quotation_detail', pk=quotation.pk)
    return _quotation_form_page(request, service_request, form=form, rows=rows, supplies=supplies)


@role_required('handyman')
def handyman_quotation_detail(request, pk):
    quotation = get_object_or_404(
        Quotation.objects.select_related('request', 'request__customer', 'payment'),
        pk=pk, quotation_type=Quotation.SERVICE, labour_estimate__handyman=request.user)
    return render(request, 'payments/handyman_quotation_detail.html', {
        'quotation': quotation, 'lines': quotation.lines.all(),
        'versions': service_quotes.versions(quotation), 'latest': service_quotes.latest_version(quotation),
        'customer_materials': list(quotation.customer_materials.all()),
    })


@role_required('handyman')
def handyman_quotation_revise(request, pk):
    """A new version: after the customer asked for changes, or after the administrator returned a held one."""
    quotation = get_object_or_404(Quotation.objects.select_related('request', 'request__customer', 'labour_estimate'),
                                  pk=pk, quotation_type=Quotation.SERVICE, labour_estimate__handyman=request.user)
    if quotation.status not in (Quotation.REVISION_REQUESTED, Quotation.RETURNED):
        messages.error(request, 'This quotation can be changed only after the customer asks for changes '
                                'or the administrator returns it.')
        return redirect('payments:handyman_quotation_detail', pk=pk)
    est = quotation.labour_estimate
    form = ServiceQuotationForm(request.POST or None, services=service_quotes.services_for(quotation.request), initial={
        'service': quotation.service_id or '', 'work_to_do': est.work_to_do, 'parts_or_areas': est.parts_or_areas,
        'labour_amount': quotation.labour_amount, 'estimated_hours': quotation.estimated_hours, 'note': quotation.handyman_note})
    rows = _material_rows(request.POST) if request.method == 'POST' else service_quotes.material_lines_for_form(quotation)
    supplies = (_customer_material_rows(request.POST) if request.method == 'POST'
                else service_quotes.customer_materials_for_form(quotation))
    if request.method == 'POST' and form.is_valid():
        try:
            new = service_quotes.revise_service_quotation(request.user, quotation, materials=rows,
                                                          customer_materials=supplies, **form.cleaned_data)
        except ValidationError as error:
            _form_error(form, error)
        else:
            _sent_or_held_message(request, new)
            return redirect('payments:handyman_quotation_detail', pk=new.pk)
    return _quotation_form_page(request, quotation.request, form=form, rows=rows, supplies=supplies,
                                quotation=quotation)


@role_required('handyman')
def estimate_resubmit(request, pk):
    estimate = get_object_or_404(LabourEstimate, pk=pk, handyman=request.user)
    form = LabourEstimateForm(request.POST or None, instance=LabourEstimate.objects.get(pk=pk))
    if request.method == 'POST' and form.is_valid():
        if _run(request, lambda: estimate.resubmit(request.user, form.cleaned_data['amount'], form.cleaned_data['breakdown']),
                'Revised estimate sent.'):
            revision_quotation = estimate.quotations.filter(status=Quotation.REVISION_REQUESTED).first()
            notify_admins(
                'quotation', 'Revised labour estimate received',
                f'{request.user.get_full_name() or request.user.username} resubmitted the labour estimate '
                f'for {estimate.request.reference}.',
                reverse('payments:quotation_detail_admin', args=[revision_quotation.pk])
                if revision_quotation else reverse('payments:estimate_list'),
            )
            return _next_or(request, 'payments:my_estimates')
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
    # The archived ones are on the Archive page. One opened from a link (?material=) is still shown here.
    purchases = (
        materials_in_lists(MaterialPurchaseRequest.objects.filter(handyman=request.user), request.user,
                           keep=_small_number(request.GET.get('material', '')))
        .select_related('request', 'quotation')
        .prefetch_related('receipts')
        .order_by('-pk')
    )

    page_number = None
    target = request.GET.get('material')

    if target:
        try:
            target_id = int(target)
        except (ValueError, TypeError):
            target_id = None

        if target_id:
            position = next(
                (
                    index
                    for index, pk in enumerate(
                        purchases.values_list('pk', flat=True)
                    )
                    if pk == target_id
                ),
                None,
            )

            if position is not None:
                page_number = position // 5 + 1

    pagination = handyman_paginate(
        request,
        purchases,
        per_page=5,
        page_number=page_number,
        drop_parameters=('material',),
        anchor='materials-list',
    )

    visible_purchases = pagination['page'].object_list

    for p in visible_purchases:
        p.cost = _material_cost(request.user, p)

    return render(request, 'payments/my_materials.html', {
        'purchases': visible_purchases,
        'pagination': pagination,
    })


def _material_cost(handyman, purchase):
    """Approved amount, receipts so far and the higher material cost, for one row of My Materials
    (Service Quotations only; None for the older material requests)."""
    service = purchase.quotation
    if service is None or not service.is_service:
        return None
    approved = service_quotes.approved_materials(service)
    spent = sum((r.amount_spent for r in purchase.receipts.all() if r.status != MaterialReceipt.REJECTED), Decimal('0'))
    return {
        'approved': approved, 'spent': spent, 'over': spent - approved if spent > approved else None,
        'higher': service_quotes.latest_higher_cost(service),
        'can_send': not service_quotes.higher_cost_issue(handyman, purchase),
    }


def _higher_cost_page(request, purchase, *, rows, reason, previous=None):
    from jobs.models import Job

    service = purchase.quotation

    on_site = previous.on_site if previous is not None else Job.objects.filter(
        service_request=service.request,
        handyman=request.user,
        status=Job.IN_PROGRESS,
    ).exists()

    return render(request, 'payments/handyman_higher_cost_form.html', {
        'purchase': purchase,
        'service': service,
        'previous': previous,
        'rows': rows or [{}],
        'reason': reason,
        'approved': service_quotes.approved_materials(service),
        'on_site': on_site,
        'report': request.POST.get(
            'report',
            previous.on_site_report if previous else '',
        ),
        'back_href': _material_request_url(purchase),
    })


@role_required('handyman')
def higher_cost_send(request, pk):
    """Before buying: the materials cost more than the approved quotation, so the new prices go to the customer."""
    purchase = get_object_or_404(MaterialPurchaseRequest.objects.select_related('request', 'quotation'),
                                 pk=pk, handyman=request.user)
    issue = service_quotes.higher_cost_issue(request.user, purchase)
    if issue:
        messages.error(request, issue)
        return redirect(_material_request_url(purchase))
    if request.method == 'POST':
        rows, reason = _material_rows(request.POST), request.POST.get('reason', '')
        try:
            extra = service_quotes.send_higher_cost(
                request.user,
                purchase,
                materials=rows,
                reason=reason,
                report=request.POST.get('report', ''),
                photos=request.FILES.getlist('photos'),
            )
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
            return _higher_cost_page(request, purchase, rows=rows, reason=reason)
        if extra.status == Quotation.HELD:
            messages.success(
                request,
                'Quotation submitted for administrator review. '
                'The job remains on hold.',
            )
        else:
            messages.success(
                request,
                f'Quotation sent to the customer: '
                f'MUR {extra.total_amount:,.2f} more.',
            )
        return redirect(_material_request_url(purchase))
    from jobs.models import Job

    on_site = Job.objects.filter(
        service_request=purchase.request,
        handyman=request.user,
        status=Job.IN_PROGRESS,
    ).exists()

    rows = (
        [{}] if on_site
        else service_quotes.material_lines_for_form(purchase.quotation)
    )

    return _higher_cost_page(
        request,
        purchase,
        rows=rows,
        reason='',
    )


@role_required('handyman')
def higher_cost_revise(request, pk):
    """Revise a customer-requested or administrator-returned quotation."""
    extra = get_object_or_404(
        Quotation.objects.select_related('request', 'extra_for'),
        pk=pk,
        quotation_type=Quotation.EXTRA,
        labour_estimate__handyman=request.user,
    )

    purchase = get_object_or_404(
        MaterialPurchaseRequest,
        quotation=extra.extra_for,
        handyman=request.user,
    )

    expected_status = (
        Quotation.RETURNED
        if extra.on_site
        else Quotation.REVISION_REQUESTED
    )

    if extra.status != expected_status:
        messages.error(
            request,
            'This quotation cannot currently be revised.',
        )
        return redirect(_material_request_url(purchase))

    if request.method == 'POST':
        rows = _material_rows(request.POST)
        reason = request.POST.get('reason', '')

        try:
            new = service_quotes.send_higher_cost(
                request.user,
                purchase,
                materials=rows,
                reason=reason,
                previous=extra,
                report=request.POST.get('report', ''),
                photos=request.FILES.getlist('photos'),
            )

        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))

            return _higher_cost_page(
                request,
                purchase,
                rows=rows,
                reason=reason,
                previous=extra,
            )

        if new.status == Quotation.HELD:
            messages.success(
                request,
                'Revised quotation submitted for administrator review.',
            )
        else:
            messages.success(
                request,
                f'New version sent to the customer: '
                f'MUR {new.total_amount:,.2f} more.',
            )

        return redirect(_material_request_url(purchase))

    return _higher_cost_page(
        request,
        purchase,
        rows=service_quotes.material_lines_for_form(extra),
        reason=extra.handyman_note,
        previous=extra,
    )


@role_required('handyman')
@require_POST
def higher_cost_withdraw(request, pk):
    extra = get_object_or_404(
        Quotation,
        pk=pk,
        quotation_type=Quotation.EXTRA,
        labour_estimate__handyman=request.user,
    )

    purchase = get_object_or_404(
        MaterialPurchaseRequest,
        quotation=extra.extra_for,
        handyman=request.user,
    )

    _run(
        request,
        lambda: service_quotes.withdraw_higher_cost(request.user, extra),
        'Higher cost withdrawn. Buy the materials at the approved price and upload the receipts.',
    )

    return redirect(_material_request_url(purchase))


@role_required('handyman')
def material_request_submit(request, request_id):
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    if not _handyman_has_accepted(request.user, service_request):
        raise PermissionDenied
    form = MaterialRequestForm(request.POST or None)
    extra = ''
    if service_request.materials_provider == ServiceRequest.MATERIALS_CUSTOMER:
        extra = ('The customer said they provide the materials. Use this only if their materials are wrong or not enough, '
                 'and explain why in the list.')
    if request.method == 'POST' and form.is_valid():
        purchase = form.save(commit=False)
        purchase.request, purchase.handyman = service_request, request.user
        purchase.save()
        _send_purchase_request(request, purchase)
        return _next_or(request, 'payments:my_materials')
    return _form_page(request, form, title='Material purchase request', subtitle=f'Request {service_request.reference}',
                      base='dashboard/handyman_base.html', nav='materials', button='Send request', back='payments:my_materials',
                      extra=extra)

@role_required('handyman')
def material_request_resubmit(request, pk):
    purchase = get_object_or_404(
        MaterialPurchaseRequest.objects.select_related('request'), pk=pk, handyman=request.user)
    if purchase.status != MaterialPurchaseRequest.REVISION_REQUESTED:
        messages.error(request, 'This material request is not waiting for a revision.')
        return redirect(_material_request_url(purchase))
    form = MaterialRequestForm(request.POST or None, instance=purchase)
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                purchase.resubmit(request.user, form.cleaned_data['items'], form.cleaned_data['estimated_cost'])
        except ValidationError as error:
            _form_error(form, error)
        else:
            _send_purchase_request(request, purchase)
            return _next_or(request, _material_request_url(purchase))
    extra = f"Administrator's note: {purchase.admin_note}" if purchase.admin_note else ''
    return _form_page(
        request, form,
        title='Revise material request',
        subtitle=f'Request {purchase.request.reference}',
        base='dashboard/handyman_base.html',
        nav='materials',
        button='Send revised request',
        back_href=_material_request_url(purchase),
        extra=extra,
    )

@role_required('handyman')
def receipt_upload(request, pk):
    purchase = get_object_or_404(MaterialPurchaseRequest, pk=pk, handyman=request.user)
    if purchase.quotation and purchase.quotation.is_service and purchase.upload_issue:
        messages.error(request, purchase.upload_issue)
        return redirect(_material_request_url(purchase))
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
            return _next_or(request, _material_request_url(purchase))
    return _form_page(
        request, form,
        title='Upload receipt',
        subtitle=f'Request {purchase.request.reference}',
        base='dashboard/handyman_base.html',
        nav='materials',
        button='Upload receipt',
        back_href=_material_request_url(purchase),
    )

@role_required('handyman')
@require_POST
def receipts_done(request, pk):
    """The handyman says every receipt is uploaded (Service Quotations)."""
    purchase = get_object_or_404(MaterialPurchaseRequest, pk=pk, handyman=request.user)
    try:
        final = service_quotes.receipts_done(request.user, purchase)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
    else:
        messages.success(request, 'Every receipt is approved: the final material quotation was sent to the customer.'
                         if final else 'Thank you. The administrator will review your receipts.')
    return redirect(_material_request_url(purchase))


# ================================================================== customer
@role_required('customer')
def my_quotations(request):
    quotations = (
        in_lists(
            _customer_visible(
                Quotation.objects.filter(request__customer=request.user)
            ),
            'quotations',
            request.user,
        )
        .exclude(status=Quotation.REPLACED)
        .select_related('request')
        .order_by('-created_at', '-pk')
    )
    pager = paginate(request, quotations, noun='quotation', order='Newest first')
    return render(request, 'payments/my_quotations.html', {
        'quotations': pager.rows,
        'pager': pager,
    })

@role_required('customer')
def quotation_detail(request, pk):
    quotation = get_object_or_404(
        _customer_visible(Quotation.objects.select_related('request')),
        pk=pk,
        request__customer=request.user,
    )

    if request.method == 'POST' and quotation.is_extra:

        if quotation.on_site:
            answer = next(
                (a for a in ('accept', 'self_supply', 'decline')
                 if a in request.POST),
                '',
            )

            done_text = {
                'accept': (
                    'You approved the additional materials. '
                    'Pay the additional invoice by bank transfer '
                    'before the affected work resumes.'
                ),
                'self_supply': (
                    'Your material evidence has been submitted. '
                    'The handyman must confirm the supplied materials '
                    'before the affected work resumes.'
                ),
                'decline': (
                    'You declined the additional materials. '
                    'The administrator will review how the work should proceed.'
                ),
            }.get(answer, '')

        else:
            answer = next(
                (a for a in ('accept', 'revision', 'decline')
                 if a in request.POST),
                '',
            )

            done_text = {
                'accept': (
                    'You approved the higher material cost. '
                    'An invoice for the difference is in your Invoices: '
                    'pay it so your handyman can buy the extra materials.'
                ),
                'revision': (
                    'Changes asked. Your handyman will send a new version.'
                ),
                'decline': (
                    'You declined the higher material cost. '
                    'Your job continues as quoted.'
                    if auto_invoice.money_received(quotation.request)
                    else 'You declined the higher material cost. '
                         'Your request is cancelled.'
                ),
            }.get(answer, '')

        _run(
            request,
            lambda: service_quotes.answer_higher_cost(
                request.user,
                quotation,
                answer,
                request.POST.get('note', ''),
                photos=request.FILES.getlist('photos'),
            ),
            done_text,
        )

        return redirect('payments:quotation_detail', pk=pk)

    if request.method == 'POST':
        done = False

        if quotation.past_validity and service_quotes.expire_quotation(quotation):     # the daily command has not run yet
            if can_choose_another(quotation.request):
                messages.info(request, 'This quotation has expired. You can choose another handyman.')
            else:
                messages.info(request, 'This quotation has expired. Our team will contact you about the next step.')

        elif 'accept' in request.POST:
        money = new_price.position(quotation)       # a new handyman's price on a job that is already invoiced

        if money is not None and 'accept' in request.POST:
            if _run(request, lambda: new_price.approve(quotation, request.user, request.POST.get('seen', '')),
                    'You approved the new price. '
                    + (f'Pay the difference of MUR {money.to_pay:,.2f} from your Invoices.' if money.to_pay else
                       'What you paid covers it.'
                       + (f' MUR {money.refund:,.2f} is being refunded to you.' if money.refund else ''))):
                quotation.refresh_from_db()
                service_quotes.notify_handyman_answer(quotation)
            return redirect('payments:quotation_detail', pk=pk)

        if money is not None and (money.paid or money.unchecked) and 'decline' in request.POST:
            if _run(request, lambda: new_price.decline(quotation, request.user),
                    'You declined the price. Your payment is safe: we look for another handyman.'):
                return redirect('customer_portal:request_submitted', pk=quotation.request_id)
            return redirect('payments:quotation_detail', pk=pk)

        if 'accept' in request.POST:
            done = _run(
                request,
                lambda: quotation.accept(request.user),
                'You accepted the quotation.',
            )

        elif 'decline' in request.POST and quotation.is_service:
            done = _run(
                request,
                lambda: service_quotes.decline_service_quotation(request.user, quotation),
                'You declined the quotation.',
            )
            if done and can_choose_another(quotation.request):
                messages.info(request, 'You can now choose another handyman.')

        elif 'decline' in request.POST:
            done = _run(
                request,
                lambda: quotation.decline(request.user),
                'You declined the quotation.',
            )

        elif 'revision' in request.POST:
            done = _run(
                request,
                lambda: quotation.request_revision(
                    request.user,
                    request.POST.get('note', ''),
                ),
                'Revision requested.',
            )

        if done:
            service_quotes.notify_handyman_answer(quotation)

        if done and 'accept' in request.POST:
            invoice = auto_invoice.issue_if_ready(quotation.request)

            if invoice is not None:
                messages.info(
                    request,
                    f'Invoice {invoice.number} is ready. '
                    f'Pay it by bank transfer by '
                    f'{invoice.due_date:%d/%m/%Y} from your Invoices.',
                )

        return redirect('payments:quotation_detail', pk=pk)

    return render(
        request,
        'payments/quotation_detail.html',
        _customer_quotation_context(quotation),
    )


# Held by a quotation check, or returned to the handyman: the customer never sees these
HIDDEN_FROM_CUSTOMER = [Quotation.HELD, Quotation.RETURNED]


def _customer_visible(quotations):
    """Quotations the customer may open: not drafts, not held or returned, and no replaced version that was
    never sent (one the administrator returned before the customer saw it)."""
    return (quotations.exclude(status__in=[Quotation.DRAFT] + HIDDEN_FROM_CUSTOMER)
            .exclude(status=Quotation.REPLACED, sent_at__isnull=True)
            .exclude(quotation_type=Quotation.EXTRA, on_site=True, status=Quotation.CANCELLED, sent_at__isnull=True))


def _customer_quotation_context(quotation):
    """Lines, fee and versions for the customer's quotation page (see the template's comment)."""
    context = {'quotation': quotation}
    lines = list(quotation.lines.all())
    if quotation.is_final:
        # Final material quotation: read only, one line per approved receipt
        context['line_items'] = [{
            'description': line.description, 'type': '', 'quantity': f"{line.quantity.normalize():f}",
            'rate': f"{line.unit_price:,.2f}", 'amount': f"{line.total:,.2f}",
        } for line in lines]
        service = quotation.based_on
        approved = service_quotes.approved_materials(service)
        invoice = auto_invoice.paid_job_invoice(quotation.request)
        prepaid = invoice is not None and invoice.material_quotation_id is None    # paid before the receipts existed
        unused = max(approved - quotation.total_amount, Decimal('0')) if prepaid else Decimal('0')
        context['final'] = {
            'quoted': f"{approved:,.2f}", 'actual': f"{quotation.materials_amount:,.2f}",
            'charged': f"{quotation.total_amount:,.2f}", 'capped': quotation.materials_amount > quotation.total_amount,
            'same': quotation.total_amount == approved, 'raised': approved != service.materials_amount,
            'to_pay': f"{service.amount_due:,.2f}", 'service': service,
            'prepaid': prepaid, 'unused': f"{unused:,.2f}", 'has_unused': unused > 0,
        }
        if quotation.sent_at:
            context['prepared_at'] = timezone.localtime(quotation.sent_at).strftime('%d %b %Y')
        context['status_tone'] = 'ok' if quotation.is_paid else 'info'
    elif quotation.is_extra:
        # Higher material cost: the new material prices, before the handyman buys anything
        context['line_items'] = [{
            'description': line.description, 'type': '', 'quantity': f"{line.quantity.normalize():f}",
            'rate': f"{line.unit_price:,.2f}", 'amount': f"{line.total:,.2f}",
        } for line in lines]
        service = quotation.extra_for
        context['higher'] = {
            'before': f"{quotation.materials_amount - quotation.total_amount:,.2f}",
            'new': f"{quotation.materials_amount:,.2f}",
            'more': f"{quotation.total_amount:,.2f}", 'service': service,
            'new_total': f"{service.labour_amount + service.fee_amount + quotation.materials_amount:,.2f}",
            'paid': auto_invoice.money_received(quotation.request),      # the job is paid: declining does not cancel it
            'invoice': (quotation.material_invoices.filter(invoice_type=Invoice.ADDITIONAL)
                        .exclude(status=Invoice.CANCELLED).first()),
        }
        if quotation.sent_at:
            context['prepared_at'] = timezone.localtime(quotation.sent_at).strftime('%d %b %Y')
        handyman = quotation.handyman
        if handyman:
            context['prepared_by'] = handyman.get_full_name() or handyman.username
        context['status_tone'] = {'accepted': 'ok', 'declined': 'bad', 'cancelled': 'bad'}.get(quotation.status, 'warn')
    elif quotation.is_service:
        context['line_items'] = [{
            'description': line.description, 'type': line.get_line_type_display(),
            'quantity': f"{line.quantity.normalize():f}", 'rate': f"{line.unit_price:,.2f}",
            'amount': f"{line.total:,.2f}",
        } for line in lines]
        context['amounts'] = {
            'labour': f"{quotation.labour_amount:,.2f}", 'fee': f"{quotation.fee_amount:,.2f}",
            'fee_percent': f"{quotation.fee_percent.normalize():f}" if quotation.fee_percent is not None else '',
            'materials': f"{quotation.materials_amount:,.2f}",
        }
        if quotation.sent_at:
            context['prepared_at'] = timezone.localtime(quotation.sent_at).strftime('%d %b %Y')
        handyman = quotation.handyman
        if handyman:
            context['prepared_by'] = handyman.get_full_name() or handyman.username
        # Only versions the customer was sent (a held or returned version never reached them)
        seen = [v for v in service_quotes.versions(quotation) if v.sent_at and v.status not in HIDDEN_FROM_CUSTOMER]
        context['earlier_versions'] = [v for v in seen if v.pk != quotation.pk and v.revision_number < quotation.revision_number]
        latest = seen[0] if seen else quotation
        context['latest'] = latest if latest.pk != quotation.pk else None
        context['final_quotation'] = getattr(quotation, 'final_material', None)
        if quotation.valid_until:
            context['valid_until'] = quotation.valid_until.strftime('%d %b %Y')
        context['customer_materials'] = list(quotation.customer_materials.all())
        context['can_add_photos'] = not service_quotes.photo_issue(quotation)
        context['can_choose'] = can_choose_another(quotation.request)
        if quotation.status in (Quotation.DECLINED, Quotation.EXPIRED):
            context['status_tone'] = 'bad'
        context['higher_cost'] = (_customer_visible(quotation.extra_costs.all())
                                  .exclude(status=Quotation.REPLACED).order_by('-created_at', '-pk').first())
        # A new handyman's price: what the customer paid already counts towards it
        money = new_price.position(quotation) if quotation.status == Quotation.SENT else None
        context['new_price'] = money if money and (money.paid or money.unchecked) else None
        context['price_key'] = money.key if money else ''
        # This price belongs to a handyman who left after the customer paid
        old = quotation.labour_invoices.filter(invoice_type=Invoice.JOB).first() if quotation.status == Quotation.CANCELLED else None
        context['handyman_changed'] = old if old and (old.replaced_by_id or old.on_pause or old.status == Invoice.PAID) else None
        context['job_invoice'] = (quotation.request.invoices.filter(invoice_type=Invoice.JOB)
                                  .exclude(status=Invoice.CANCELLED).order_by('-issued_at', '-pk').first())
    return context


@role_required('customer')
def payment_history(request):
    """Every confirmed (and reported) bank transfer, each with its own receipt. Read from the same
    invoice payments as the invoice page, so the two always agree."""
    pager = paginate(request, customer_payment_rows(request.user, include_refunds=True), noun='payment',
                     order='Newest first')
    return render(request, 'payments/payment_history.html', {'rows': pager.rows, 'payments': pager.rows, 'pager': pager})

# ======================================================= admin: invoices
@role_required('admin')
def invoice_list(request):
    invoices = (in_lists(Invoice.objects, 'invoices', request.user).select_related('request', 'request__customer')
                .prefetch_related('payments', 'receipts'))
    pager = paginate(request, invoices, noun='invoice')                  # 5 per page (accounts/paging.py)
    from .invoice_display import customer_badge       # a refund-closed invoice says so instead of "Partly paid"
    for invoice in pager.rows:
        invoice.closed = invoice.nothing_due          # no balance and no deadline, as on the customer's page
        invoice.list_label = customer_badge(invoice) if invoice.closed_by_refund else invoice.status_label
    return render(request, 'payments/admin_invoice_list.html', {'invoices': pager.rows, 'pager': pager,
                                                               'ready': _ready_to_invoice()})


def _ready_to_invoice():
    """Requests whose labour quotation the customer accepted and that have no job invoice yet."""
    invoiced = set(Invoice.objects.filter(invoice_type=Invoice.JOB, status__in=[Invoice.ISSUED, Invoice.PAID],
                                          request__isnull=False).values_list('request_id', flat=True))
    candidates = (ServiceRequest.objects.filter(quotations__status=Quotation.ACCEPTED)
                  .exclude(status='cancelled').select_related('customer').distinct().order_by('-pk'))
    ready = []
    for service_request in candidates:
        if service_request.pk in invoiced:
            continue
        labour, material = invoice_quotations(service_request)
        if labour is None or labour.is_paid:
            continue
        ready.append(service_request)
    return ready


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
    labour_part, materials = invoice_amounts(labour, material)
    return render(request, 'payments/admin_issue_invoice.html', {
        'form': form, 'service_request': service_request, 'labour': labour, 'material': material,
        'labour_part': labour_part, 'materials': materials, 'total': labour_part + materials,
    })


@role_required('admin')
def inspection_invoice_issue(request, request_id):
    """Issue the fixed inspection fee for a job that cannot be priced from photos."""
    service_request = get_object_or_404(ServiceRequest, pk=request_id)
    # Scheduling the visit issues the fee by itself. This page is for a visit left without an invoice
    from bookings.services import has_active_inspection_visit, latest_inspection     # avoids a circular import
    inspection = latest_inspection(service_request)
    fee = inspection.fee if inspection and inspection.fee is not None else inspection_fee()
    form = InspectionInvoiceForm(request.POST or None, initial={'reason': inspection.reason} if inspection else None)
    if request.method == 'POST' and form.is_valid():
        try:
            if not has_active_inspection_visit(service_request, inspection.handyman_id if inspection else None):
                raise ValidationError('Schedule the inspection first: the fee invoice is then issued by itself.')
            visit = (service_request.appointments.filter(appointment_type='inspection')
                     .exclude(status__in=['cancelled', 'completed']).order_by('-pk').first())
            if visit and form.cleaned_data['due_date'] > visit.appointment_date:
                raise ValidationError(f'The deadline cannot be after the visit on {visit.appointment_date:%d/%m/%Y}.')
            invoice = Invoice.issue_inspection(request.user, service_request, fee=fee, **form.cleaned_data)
        except ValidationError as error:
            _form_error(form, error)
        else:
            messages.success(request, f'Inspection invoice {invoice.number} issued.')
            return redirect('payments:invoice_list')
    assignment = (ServiceRequestAssignment.objects.filter(service_request=service_request, status='accepted')
                  .select_related('handyman').first())
    return render(request, 'payments/admin_inspection_invoice.html', {
        'form': form, 'service_request': service_request, 'fee': fee,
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
    if invoice.refuses_payments:                 # nothing is owed (the model refuses it too)
        messages.error(request, invoice.refusal)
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
                                              f'Receipt {receipt.number} issued.'
                                              + ('' if invoice.request_id and invoice.request.status == 'cancelled' else f' Still to pay: {left}.'))
                    payment_notices.payment_confirmed(payment)       # spec 3.6: the customer (and the handyman) are told
                    if invoice.request_id and invoice.request.status == 'cancelled':
                        messages.warning(request, f'{invoice.request.reference} is cancelled, so this money has to go back.')
                        return redirect('payments:refund_create', pk=invoice.pk)
                else:
                    messages.info(request, f'This payment was already confirmed (receipt {receipt.number}). Nothing was added twice.')
                invoice.refresh_from_db()
                if invoice.status == Invoice.PAID:
                    return redirect('payments:invoice_list')
                return redirect('payments:invoice_record_payment', pk=invoice.pk)      # confirm the next transfer
    else:
        submission = invoice.pending_payments.filter(pk=request.GET.get('submission') or 0).first()
        if submission is None and invoice.request_cancelled:         # only the reported transfer can be confirmed
            submission = invoice.pending_payments.first()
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

def _tell_customer_refund(refund, title, message):
    """Bell notification for the customer who paid (nothing for an invoice without a customer)."""
    customer = refund.invoice.request.customer if refund.invoice.request_id else None
    if customer is not None:
        notify_user(customer, 'other', title, message, url=reverse('payments:refund_detail', args=[refund.pk]))


@login_required
def refund_detail(request, pk):
    """The notice of one refund or credit, the customer's proof. Customers see their own; administrators any."""
    role = getattr(request.user, 'role', None)
    refunds = Refund.objects.select_related('invoice', 'invoice__request', 'invoice__request__customer',
                                            'payment', 'payment__receipt', 'completed_by')
    if role == 'admin':
        refund = get_object_or_404(refunds, pk=pk)
    elif role == 'customer':
        refund = get_object_or_404(refunds.exclude(status=Refund.CANCELLED), pk=pk,
                                   invoice__request__customer=request.user)
    else:
        raise PermissionDenied
    return render(request, 'payments/customer_refund.html', {
        'refund': refund, 'invoice': refund.invoice, 'is_admin': role == 'admin',
        'base_template': 'base_admin.html' if role == 'admin' else 'base_customer.html'})


@role_required('admin')
def refund_list(request):
    """Every refund and credit, newest first. A refund is completed with its bank reference once it is sent."""
    refunds = Refund.objects.select_related('invoice', 'invoice__request', 'invoice__request__customer',
                                            'payment', 'created_by')
    pager = paginate(request, refunds, noun='refund', order='Newest first')
    return render(request, 'payments/admin_refunds.html', {'refunds': pager.rows, 'pager': pager})


@role_required('admin')
def refund_create(request, pk):
    """Record a refund or credit on an invoice that has confirmed money (a cancelled paid job, a dispute outcome,
    unused materials or an overpayment). The customer sees it in Payment History."""
    invoice = get_object_or_404(Invoice.objects.select_related('request', 'request__customer'), pk=pk)
    if invoice.is_subscription or invoice.request_id is None:
        messages.error(request, 'Refunds and credits are only for job and inspection invoices, not subscriptions.')
        return redirect('payments:invoice_list')
    form = RefundForm(request.POST or None, invoice=invoice)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            refund = invoice.record_refund(request.user, amount=data['amount'], kind=data['kind'],
                                           reason=data['reason'], note=data['note'], payment=data['payment'])
        except ValidationError as error:
            _form_error(form, error)
        else:
            _tell_customer_refund(
                refund, 'Refund being processed' if refund.kind == Refund.REFUND else 'Credit being applied',
                f'{invoice.request.reference} · MUR {refund.amount:,.2f} ({refund.get_reason_display().lower()}). '
                'We will tell you when it is done.')
            messages.success(request, f'{refund.get_kind_display()} of MUR {refund.amount:,.2f} recorded and the '
                                      'customer was told. It stays "being processed" until you mark it completed.')
            return redirect('payments:refund_list')
    return render(request, 'payments/admin_refund_form.html', {
        'form': form, 'invoice': invoice, 'confirmed': invoice.confirmed_total, 'refunded': invoice.refunded_total,
        'refundable': invoice.refundable, 'refunds': invoice.refunds.exclude(status=Refund.CANCELLED)})


@role_required('admin')
@require_POST
def refund_action(request, pk):
    refund = get_object_or_404(Refund, pk=pk)
    action = request.POST.get('action')
    if action == 'complete':
        if _run(request, lambda: refund.complete(request.user, request.POST.get('reference', '')),
                f'{refund.get_kind_display()} marked as completed and the customer was told.'):
            ref = refund.invoice.request.reference if refund.invoice.request_id else refund.invoice.number
            _tell_customer_refund(
                refund, 'Refund sent' if refund.kind == Refund.REFUND else 'Credit applied',
                f'{ref} · MUR {refund.amount:,.2f} was ' + (f'sent back by bank transfer (reference {refund.reference}).'
                                                           if refund.kind == Refund.REFUND else 'credited to your account.'))
    elif action == 'cancel':
        _run(request, lambda: refund.cancel(request.user), f'{refund.get_kind_display()} cancelled.')
    return redirect('payments:refund_list')


@role_required('admin')
@require_POST
def reported_transfer_close(request, pk):
    """The administrator checked the bank: this reported transfer never arrived."""
    payment = get_object_or_404(InvoicePayment.objects.select_related('invoice'), pk=pk)
    _run(request, lambda: payment.invoice.close_report(request.user, payment),
         'The reported transfer was closed and its sender was told.')
    if payment.invoice.refuses_payments:                             # a cancelled job: nothing is left to check
        return redirect('payments:invoice_list')
    return redirect('payments:invoice_record_payment', pk=payment.invoice_id)


@role_required('admin')
@require_POST
def invoice_cancel(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    no_money = request.POST.get('no_money_received') == '1'      # the admin checked: a reported transfer never came
    if _run(request, lambda: invoice.cancel(request.user, no_money_received=no_money), f'Invoice {invoice.number} cancelled.'):
        return redirect('payments:invoice_list')
    return redirect('payments:invoice_record_payment', pk=invoice.pk)


# ======================================================= customer: invoices
@role_required('customer')
def my_invoices(request):
    invoices = (in_lists(Invoice.objects.filter(request__customer=request.user)
                         .exclude(status=Invoice.CANCELLED, replaced_by__isnull=True),
                         'invoices', request.user)             # the archived ones are on the Archive page
                .select_related('request').prefetch_related('payments', 'receipts', 'refunds').order_by('-issued_at', '-pk'))
    pager = paginate(request, invoices, noun='invoice', order='Newest first')
    from .invoice_display import customer_badge, takes_payments   # refunds show on the list, not only "Paid"
    for invoice in pager.rows:
        invoice.customer_badge = customer_badge(invoice)
        invoice.takes_payments = takes_payments(invoice)
    return render(request, 'payments/customer_invoice_list.html', {'invoices': pager.rows, 'pager': pager})

@role_required('customer')
def invoice_detail(request, pk):
    # An old link to a cancelled inspection fee (its visit was cancelled): back to the request, not a 404
    cancelled = Invoice.objects.filter(pk=pk, request__customer=request.user, status=Invoice.CANCELLED,
                                       invoice_type=Invoice.INSPECTION).first()
    if cancelled:
        messages.info(request, f'Invoice {cancelled.number} was cancelled with its visit, so there is nothing to pay.')
        return redirect('customer_portal:request_submitted', pk=cancelled.request_id)
    invoice = get_object_or_404(          # one replaced by a new handyman's price stays readable: it has receipts
        Invoice.objects.exclude(status=Invoice.CANCELLED, replaced_by__isnull=True).select_related(
            'request', 'labour_quotation', 'material_quotation'),
        pk=pk, request__customer=request.user)          # customers only ever see their own
    form = None
    from .invoice_display import takes_payments     # not for a cancelled job or visit, a refund or a change of handyman
    if takes_payments(invoice):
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
            # Spec 3.4: the admin is told, with a link that opens the confirm page on this reported transfer
            notify_admins('other', 'Transfer reported',
                          f'{invoice.request.reference} · {invoice.number}: the customer reported MUR {report.amount:,.2f} '
                          f'(reference {report.reference}). Check the bank account, then confirm it.',
                          url=reverse('payments:invoice_record_payment', args=[invoice.pk]) + f'?submission={report.pk}')
            messages.success(request, 'Thank you. We will check the bank account and confirm your payment. '
                                      'Your balance changes once it is confirmed.')
            return redirect('payments:invoice_detail', pk=invoice.pk)
    elif request.method == 'POST':
        messages.error(request, 'This invoice is not awaiting payment.')
        return redirect('payments:invoice_detail', pk=invoice.pk)
    template = 'payments/customer_inspection_fee.html' if invoice.is_inspection else 'payments/customer_invoice.html'
    if invoice.is_inspection:
        from .inspection_fee import customer_status, money_summary   # the visit and any refund decide the page
        badge, note = customer_status(invoice)
        money = money_summary(invoice)
    else:
        from .invoice_display import customer_badge, customer_money   # How to pay only while payment is due
        badge, note = customer_badge(invoice), ''
        money = customer_money(invoice)
    return render(request, template, {
        'inspection_badge': badge, 'inspection_note': note, 'inspection_money': money, 'invoice': invoice, 'form': form, 'confirmed': invoice.confirmed_total,
        # nothing more is due once a refund is recorded on an unpaid or partly paid invoice
        'balance': 0 if invoice.nothing_due else invoice.balance, 'refunded': invoice.refunded_total,
        'closed_by_refund': invoice.closed_by_refund,
        'cleared': invoice.cleared_payments.select_related('receipt'), 'pending': invoice.pending_payments,
        'proof_required': bool(getattr(settings, 'PAYMENT_PROOF_REQUIRED', False))})

@login_required
def receipt_detail(request, pk):
    """One receipt, for one confirmed transfer. Customers see their own; administrators can see any."""
    role = getattr(request.user, 'role', None)
    receipts = Receipt.objects.select_related(
        'invoice', 'invoice__request', 'invoice__request__customer',
        'invoice__labour_quotation', 'invoice__material_quotation', 'invoice__subscription__handyman',
        'payment', 'payment__recorded_by')
    if role == 'admin':
        receipt = get_object_or_404(receipts, pk=pk)
    elif role == 'customer':
        receipt = get_object_or_404(receipts, pk=pk, invoice__request__customer=request.user)   # only their own
    else:
        raise PermissionDenied
    invoice = receipt.invoice
    return render(request, 'payments/customer_receipt.html', {
        'receipt': receipt, 'invoice': invoice, 'is_admin': role == 'admin',
        'payer': invoice.subscription.handyman if invoice.is_subscription else invoice.request.customer,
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


@role_required('customer')
@require_POST
def customer_material_upload(request, pk):
    """The customer adds, or replaces, the photo of one item they supply."""
    item = get_object_or_404(CustomerMaterial.objects.select_related('quotation__request', 'quotation__labour_estimate'),
                             pk=pk, quotation__request__customer=request.user)
    _run(request, lambda: service_quotes.save_material_photo(request.user, item, request.FILES.get('photo')),
         f'Photo saved for {item.description}.')
    return redirect(reverse('payments:quotation_detail', args=[item.quotation_id]) + '#your-materials')


@login_required
def customer_material_photo(request, pk):
    """The photo of an item the customer supplies. Only that customer, the handyman who made the quotation and
    administrators may open it. Everyone else gets a 404."""
    item = get_object_or_404(CustomerMaterial.objects.select_related('quotation__request', 'quotation__labour_estimate'), pk=pk)
    user, quotation = request.user, item.quotation
    allowed = (user.role == 'admin'
               or (user.role == 'customer' and quotation.request.customer_id == user.pk)
               or (user.role == 'handyman' and quotation.handyman == user))
    if not allowed or not item.photo:
        raise Http404
    try:
        response = FileResponse(item.photo.open('rb'))
    except FileNotFoundError:
        raise Http404
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@role_required('admin')
def penalty_list(request):
    # A no-show on a service request opens this page with the person and the request already chosen
    form = PenaltyForm(request.POST or None, initial={k: request.GET.get(k) for k in ('user', 'request') if request.GET.get(k, '').isdigit()})
    if request.method == 'POST' and form.is_valid():
        penalty = form.save(commit=False)
        penalty.amount = settings.PENALTY_AMOUNT
        penalty.issued_by = request.user
        penalty.save()
        messages.success(request, f'Penalty recorded for {penalty.user.get_full_name() or penalty.user.username}.')
        return redirect('payments:penalty_list')
    pager = paginate(request, Penalty.objects.select_related('user', 'request'), noun='penalty')
    return render(request, 'payments/admin_penalties.html', {
        'penalties': pager.rows, 'pager': pager,
        'form': form, 'amount': settings.PENALTY_AMOUNT})

@require_POST
@role_required('admin')
def penalty_mark_paid(request, pk):
    penalty = get_object_or_404(Penalty, pk=pk)
    _run(request, penalty.mark_paid, 'Penalty marked as paid.')
    return redirect('payments:penalty_list')

@role_required('customer')
def my_penalties(request):
    penalties = Penalty.objects.filter(user=request.user).select_related('request').order_by('-issued_at', '-pk')
    pager = paginate(request, penalties, noun='penalty', order='Newest first')
    # The keys match what customer_penalties.html already expects, so that template needs no change.
    return render(request, 'payments/customer_penalties.html', {'pager': pager, 'penalties': [{
        'date': timezone.localtime(p.issued_at).date(),
        'job_reference': p.request.reference if p.request else '-',
        'reason': p.get_reason_display(),
        'amount': p.amount,
        'status_label': p.get_status_display(),
        'paid': p.is_paid,
    } for p in pager.rows]})

def additional_material_evidence(request, pk):
    from payments.models import AdditionalMaterialEvidence

    if not request.user.is_authenticated:
        raise Http404

    evidence = get_object_or_404(
        AdditionalMaterialEvidence.objects.select_related(
            'quotation__request',
            'quotation__labour_estimate',
        ),
        pk=pk,
    )

    quotation = evidence.quotation

    if request.user.pk == quotation.request.customer_id and not _customer_visible(
        Quotation.objects.filter(pk=quotation.pk)
    ).exists():
        raise Http404

    allowed = (
        request.user.pk == quotation.request.customer_id
        or request.user == quotation.handyman
        or request.user.is_superuser
        or getattr(request.user, 'role', None) == 'admin'
    )

    if not allowed:
        raise Http404

    try:
        response = FileResponse(
            evidence.image.open('rb'),
            as_attachment=False,
        )
    except (FileNotFoundError, OSError):
        raise Http404

    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'

    return response

@role_required('handyman')
@require_POST
def confirm_customer_materials(request, pk):
    extra = get_object_or_404(
        Quotation,
        pk=pk,
        quotation_type=Quotation.EXTRA,
        on_site=True,
        labour_estimate__handyman=request.user,
    )

    _run(
        request,
        lambda: service_quotes.confirm_customer_materials(
            request.user,
            extra,
        ),
        'Customer-supplied materials confirmed. Work can now resume.',
    )

    purchase = getattr(extra.extra_for, 'purchase_request', None)

    return _next_or(
        request,
        _material_request_url(purchase),
    )

@role_required('handyman')
@require_POST
def on_site_material_request(request, job_id):
    from jobs.models import Job

    job = get_object_or_404(
        Job,
        pk=job_id,
        handyman=request.user,
        status=Job.IN_PROGRESS,
    )

    purchase = service_quotes.ensure_on_site_purchase(job)

    if purchase is None:
        messages.error(
            request,
            'An accepted Service Quotation is required.'
        )
        return redirect('dashboard:job_in_progress')

    return redirect(
        'payments:higher_cost_send',
        pk=purchase.pk,
    )

