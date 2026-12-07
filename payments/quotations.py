"""Service Quotation rules: the handyman prices the job in one quotation and the system sends it.

    handyman submits  -> fee added to labour only -> sent to the customer (customer notified)
    customer answers  -> approve / decline / ask for changes (handyman notified)
    changes asked     -> the handyman sends a new version; the old one is kept as "replaced"

Materials the handyman buys are lines on the same quotation, at cost. A MaterialPurchaseRequest is kept
in step with those lines so receipts can still be uploaded and reviewed against it.

After the customer approves, the handyman buys the materials, uploads each receipt and says when every
receipt is uploaded. Once the administrator has reviewed them all (none waiting, no rejected receipt
still to replace), the system sends the Final Material Quotation: the actual cost, one line per approved
receipt, always sent even when it matches the quotation. The customer only reads it, and the job invoice
bills labour + fee + this actual cost, paid before the work starts.

Quotation checks and holds for the administrator come later: nothing is held yet.
This module must not import payments.views."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequestAssignment
from notifications.services import notify_admins, notify_user

from .models import (LabourEstimate, MaterialPurchaseRequest, MaterialReceipt, Quotation, QuotationLine,
                     processing_fee_percent)

CENT = Decimal('0.01')
LIVE = [Quotation.DRAFT, Quotation.SENT, Quotation.REVISION_REQUESTED, Quotation.REVISED, Quotation.ACCEPTED]


def _money(value, label):
    try:
        amount = Decimal(str(value)).quantize(CENT, ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError(f"Enter a valid amount for {label}.")
    return amount


def clean_materials(rows):
    """Turn the material rows from the form into checked lines. Empty rows are skipped.
    Each row: description, quantity (a whole number), unit_price."""
    lines = []
    for number, row in enumerate(rows, start=1):
        description = (row.get('description') or '').strip()
        quantity, unit_price = row.get('quantity'), row.get('unit_price')
        if not description and quantity in (None, '') and unit_price in (None, ''):
            continue
        if not description:
            raise ValidationError(f"Material row {number}: describe the item.")
        try:
            qty = Decimal(str(quantity).strip())
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError(f"Material row {number}: enter a valid quantity.")
        if qty != qty.to_integral_value() or qty < 1:
            raise ValidationError(f"Material row {number}: the quantity must be a whole number of at least 1.")
        qty = qty.quantize(CENT)
        price = _money(unit_price, f"material row {number}")
        if price < 0:
            raise ValidationError(f"Material row {number}: the unit price cannot be negative.")
        lines.append({'description': description, 'quantity': qty, 'unit_price': price,
                      'total': (qty * price).quantize(CENT, ROUND_HALF_UP)})
    return lines


def fee_for(labour_amount, percent=None):
    """(percent, fee) for a labour amount. The fee applies to labour only."""
    percent = processing_fee_percent() if percent is None else Decimal(str(percent))
    return percent, (labour_amount * percent / 100).quantize(CENT, ROUND_HALF_UP)


def can_quote(handyman, service_request):
    """Why this handyman cannot send a quotation for the request, or '' if they can."""
    if not ServiceRequestAssignment.objects.filter(service_request=service_request, handyman=handyman,
                                                   status=ServiceRequestAssignment.STATUS_ACCEPTED).exists():
        return "You have not accepted this request."
    if service_request.status in ('cancelled', 'completed'):
        return "This request is closed."
    if service_request.quotations.filter(quotation_type=Quotation.SERVICE, status__in=LIVE).exists():
        return "A quotation was already sent for this request."
    # Requests started the earlier way (estimate reviewed by the administrator) finish that way
    if (service_request.quotations.filter(quotation_type=Quotation.LABOUR).exists()
            or service_request.labour_estimates.exclude(quotations__quotation_type=Quotation.SERVICE).exists()):
        return "This request uses the earlier estimate process."
    return ""


def waiting_for_quotation(handyman):
    """Requests the handyman accepted that still need a quotation."""
    assignments = (ServiceRequestAssignment.objects
                   .filter(handyman=handyman, status=ServiceRequestAssignment.STATUS_ACCEPTED)
                   .exclude(service_request__status__in=['cancelled', 'completed'])
                   .select_related('service_request', 'service_request__customer')
                   .order_by('-service_request__created_at'))
    return [a.service_request for a in assignments if not can_quote(handyman, a.service_request)]


def _validate(work_to_do, parts_or_areas, labour_amount):
    if not (work_to_do or '').strip():
        raise ValidationError("Describe the work to be done.")
    if not (parts_or_areas or '').strip():
        raise ValidationError("Say which parts or areas are involved.")
    labour = _money(labour_amount, 'labour')
    if labour <= 0:
        raise ValidationError("The labour amount must be more than 0.")
    return labour


def _build(service_request, handyman, *, work_to_do, parts_or_areas, labour, materials, note, previous=None):
    """Create the estimate, the quotation and its lines, then send it."""
    estimate = LabourEstimate.objects.create(
        request=service_request, handyman=handyman, amount=labour, breakdown=work_to_do.strip(),
        work_to_do=work_to_do.strip(), parts_or_areas=parts_or_areas.strip(),
        status=LabourEstimate.APPROVED)          # no administrator review in the new process
    percent, fee = fee_for(labour)
    materials_total = sum((m['total'] for m in materials), Decimal('0'))
    quotation = Quotation(
        request=service_request, quotation_type=Quotation.SERVICE, labour_estimate=estimate,
        work_description=work_to_do.strip(), created_by=handyman, handyman_note=(note or '').strip(),
        labour_amount=labour, fee_percent=percent, fee_amount=fee, materials_amount=materials_total,
        total_amount=labour + fee + materials_total, previous=previous,
        revision_number=previous.revision_number + 1 if previous else 1)
    quotation.full_clean()
    quotation.save()
    position = 1
    QuotationLine.objects.create(quotation=quotation, line_type=QuotationLine.LABOUR, position=position,
                                 description=f"{work_to_do.strip()}\nParts or areas: {parts_or_areas.strip()}",
                                 quantity=1, unit_price=labour, total=labour)
    for item in materials:
        position += 1
        QuotationLine.objects.create(quotation=quotation, line_type=QuotationLine.MATERIAL, position=position,
                                     description=item['description'], quantity=item['quantity'],
                                     unit_price=item['unit_price'], total=item['total'])
    QuotationLine.objects.create(quotation=quotation, line_type=QuotationLine.FEE, position=position + 1,
                                 description=f"Processing fee ({percent.normalize():f}% of labour)",
                                 quantity=1, unit_price=fee, total=fee)
    _sync_purchase(quotation, handyman, materials)
    quotation.send()
    return quotation


def _sync_purchase(quotation, handyman, materials):
    """Keep one material purchase record per request in step with the quotation's material lines,
    so the handyman can upload receipts once the quotation is approved."""
    purchase = MaterialPurchaseRequest.objects.filter(request=quotation.request, handyman=handyman).first()
    if not materials:
        if purchase and not purchase.receipts.exists():
            purchase.delete()
        elif purchase:
            purchase.quotation = quotation
            purchase.save(update_fields=['quotation'])
        return
    items = '\n'.join(f"{m['quantity'].normalize():f} x {m['description']} @ MUR {m['unit_price']}" for m in materials)
    if purchase is None:
        purchase = MaterialPurchaseRequest(request=quotation.request, handyman=handyman)
    purchase.items, purchase.estimated_cost = items, quotation.materials_amount
    purchase.status, purchase.quotation = MaterialPurchaseRequest.FORWARDED, quotation
    purchase.save()


def submit_service_quotation(handyman, service_request, *, work_to_do, parts_or_areas, labour_amount,
                             materials=(), note=''):
    """The handyman sends a new Service Quotation. It goes straight to the customer."""
    if getattr(handyman, 'role', None) != 'handyman':
        raise ValidationError("Only a handyman can send a quotation.")
    reason = can_quote(handyman, service_request)
    if reason:
        raise ValidationError(reason)
    labour = _validate(work_to_do, parts_or_areas, labour_amount)
    materials = clean_materials(materials)
    with transaction.atomic():
        quotation = _build(service_request, handyman, work_to_do=work_to_do, parts_or_areas=parts_or_areas,
                           labour=labour, materials=materials, note=note)
    notify_customer_sent(quotation)
    return quotation


def revise_service_quotation(handyman, quotation, *, work_to_do, parts_or_areas, labour_amount,
                             materials=(), note=''):
    """The handyman answers the customer's request for changes with a new version."""
    if not quotation.is_service:
        raise ValidationError("Only a Service Quotation can be revised by the handyman.")
    if quotation.handyman != handyman:
        raise ValidationError("Only the handyman who sent this quotation can revise it.")
    if quotation.status != Quotation.REVISION_REQUESTED:
        raise ValidationError("This quotation can be revised only after the customer asks for changes.")
    labour = _validate(work_to_do, parts_or_areas, labour_amount)
    materials = clean_materials(materials)
    with transaction.atomic():
        quotation.status = Quotation.REPLACED
        quotation.save(update_fields=['status'])
        new = _build(quotation.request, handyman, work_to_do=work_to_do, parts_or_areas=parts_or_areas,
                     labour=labour, materials=materials, note=note, previous=quotation)
    notify_customer_sent(new)
    return new


def versions(quotation):
    """Every version of this quotation, newest first."""
    first = quotation
    while first.previous_id:
        first = first.previous
    chain, current = [first], first
    while hasattr(current, 'next_version'):
        current = current.next_version
        chain.append(current)
    return list(reversed(chain))


def latest_version(quotation):
    return versions(quotation)[0]


def material_lines_for_form(quotation):
    """The material lines of a quotation as rows for the handyman form."""
    return [{'description': l.description, 'quantity': f"{l.quantity.normalize():f}", 'unit_price': l.unit_price}
            for l in quotation.lines.filter(line_type=QuotationLine.MATERIAL)]


# ------------------------------------------------------------- final material quotation
def receipts_done(handyman, purchase):
    """The handyman says every receipt is uploaded. After this only a rejected receipt can be replaced.
    Sends the final material quotation straight away if every receipt is already approved."""
    if purchase.handyman_id != getattr(handyman, 'pk', None):
        raise ValidationError("Only the handyman who bought the materials can do this.")
    quotation = purchase.quotation
    if quotation is None or not quotation.is_service or quotation.status != Quotation.ACCEPTED:
        raise ValidationError("This is only for an approved Service Quotation.")
    if quotation.is_paid or getattr(quotation, 'final_material', None) is not None:
        raise ValidationError("The final material quotation has already been sent.")
    if purchase.receipts_done_at:
        raise ValidationError("You already said every receipt is uploaded.")
    if not purchase.receipts.exists():
        raise ValidationError("Upload at least one receipt first.")
    with transaction.atomic():
        purchase.receipts_done_at = timezone.now()
        purchase.save(update_fields=['receipts_done_at'])
        final = send_final_if_ready(purchase)
    if final is None:
        ref = purchase.request.reference
        notify_admins('quotation', f"Receipts ready for {ref}",
                      f"The handyman uploaded every material receipt for {ref}. Review them on Payment Status.",
                      url=reverse('accounts_admin:payment_status', args=[purchase.request_id]))
    return final


def final_waiting_for(purchase):
    """What the final material quotation is waiting for, in plain words, or '' when it can be sent."""
    receipts = list(purchase.receipts.all())
    if not purchase.receipts_done_at:
        return "The handyman has not finished uploading the receipts."
    if any(r.status == MaterialReceipt.SUBMITTED for r in receipts):
        return "Some receipts are waiting for review."
    if purchase.replacements_needed:
        return "A rejected receipt is waiting for its replacement."
    if not any(r.status == MaterialReceipt.APPROVED for r in receipts):
        return "No receipt is approved."
    return ""


def send_final_if_ready(purchase):
    """Create and send the final material quotation when every receipt is reviewed. Returns it, or None
    when it is not ready yet (or already sent). Called after each receipt review and by receipts_done."""
    service = purchase.quotation
    if (service is None or not service.is_service or service.status != Quotation.ACCEPTED or service.is_paid
            or getattr(service, 'final_material', None) is not None or final_waiting_for(purchase)):
        return None
    approved = [r for r in purchase.receipts.order_by('created_at') if r.status == MaterialReceipt.APPROVED]
    total = sum((r.amount_spent for r in approved), Decimal('0'))
    reviewer = max(approved, key=lambda r: r.reviewed_at).reviewed_by or service.created_by
    ref = service.request.reference
    with transaction.atomic():
        final = Quotation(request=service.request, quotation_type=Quotation.FINAL, based_on=service,
                          labour_estimate=service.labour_estimate, created_by=reviewer, total_amount=total,
                          materials_amount=total,
                          work_description=f"Actual material cost for {ref}, from the approved receipts.")
        final.full_clean()
        final.save()
        QuotationLine.objects.bulk_create([
            QuotationLine(quotation=final, line_type=QuotationLine.MATERIAL, position=n, quantity=1,
                          description=f"Receipt {n} (uploaded {timezone.localtime(r.created_at):%d %b %Y})",
                          unit_price=r.amount_spent, total=r.amount_spent)
            for n, r in enumerate(approved, start=1)])
        final.send()
    _notify_final_sent(final)
    return final


def _notify_final_sent(final):
    service, ref = final.based_on, final.request.reference
    same = final.total_amount == service.materials_amount
    message = (f"Your handyman bought the materials for {ref}. The actual cost is MUR {final.total_amount:,.2f}"
               + (", the same as the quotation." if same else f" (the quotation said MUR {service.materials_amount:,.2f}).")
               + " It will be on your invoice, paid before the work starts.")
    notify_user(final.request.customer, 'quotation', f"Final material cost for {ref}", message,
                url=reverse('payments:quotation_detail', args=[final.pk]))
    if service.handyman:
        notify_user(service.handyman, 'quotation', f"Final material quotation sent for {ref}",
                    f"Every receipt for {ref} is approved. The customer was sent the actual material cost: "
                    f"MUR {final.total_amount:,.2f}.", url=reverse('payments:my_materials'))


# ------------------------------------------------------------- notifications
def notify_customer_sent(quotation):
    ref = quotation.request.reference
    title = (f"Revised quotation for {ref}" if quotation.previous_id else f"New quotation for {ref}")
    message = (f"Your handyman sent a quotation of MUR {quotation.total_amount:,.2f} for {ref}. "
               "Review it and approve, decline or ask for changes.")
    return notify_user(quotation.request.customer, 'quotation', title, message,
                       url=reverse('payments:quotation_detail', args=[quotation.pk]))


def notify_handyman_answer(quotation):
    """Tell the handyman what the customer decided on a Service Quotation."""
    handyman = quotation.handyman
    if not quotation.is_service or handyman is None:
        return None
    ref = quotation.request.reference
    if quotation.status == Quotation.ACCEPTED:
        title, message = (f"Quotation approved for {ref}",
                          f"The customer approved your quotation of MUR {quotation.total_amount:,.2f} for {ref}.")
    elif quotation.status == Quotation.DECLINED:
        title, message = (f"Quotation declined for {ref}", f"The customer declined your quotation for {ref}.")
    elif quotation.status == Quotation.REVISION_REQUESTED:
        title, message = (f"Changes asked for {ref}",
                          f"The customer asked for changes to your quotation for {ref}: {quotation.customer_note}")
    else:
        return None
    return notify_user(handyman, 'quotation', title, message,
                       url=reverse('payments:handyman_quotation_detail', args=[quotation.pk]))


# ------------------------------------------------------------- older quotations
def fill_missing_lines(quotations=None):
    """Give older labour and material quotations lines and amounts, like migration 0008, for quotations made
    the old way after it ran (the administrator's Prepare Quotation page, seed_demo).
    labour -> a labour line (the handyman's estimate) and a fee line (the rest); material -> one line."""
    quotations = Quotation.objects.all() if quotations is None else quotations
    for q in quotations.exclude(quotation_type=Quotation.SERVICE).filter(lines__isnull=True).select_related('labour_estimate'):
        total = q.total_amount
        if q.quotation_type == Quotation.MATERIAL:
            purchase = getattr(q, 'purchase_request', None)
            QuotationLine.objects.create(quotation=q, line_type=QuotationLine.MATERIAL, position=1,
                                         description=(purchase.items if purchase else '') or q.work_description,
                                         quantity=1, unit_price=total, total=total)
            q.materials_amount = total
        else:
            est = q.labour_estimate
            labour = est.amount if est and est.amount <= total else total
            fee = total - labour
            QuotationLine.objects.create(quotation=q, line_type=QuotationLine.LABOUR, position=1,
                                         description=(est.breakdown if est else '') or q.work_description,
                                         quantity=1, unit_price=labour, total=labour)
            if fee > 0:
                QuotationLine.objects.create(quotation=q, line_type=QuotationLine.FEE, position=2,
                                             description='Processing fee', quantity=1, unit_price=fee, total=fee)
                q.fee_percent = (fee / labour * 100).quantize(CENT, ROUND_HALF_UP) if labour > 0 else None
            q.labour_amount, q.fee_amount = labour, fee
        if q.status != Quotation.DRAFT and q.sent_at is None:
            q.sent_at = q.created_at
        q.save(update_fields=['labour_amount', 'fee_amount', 'fee_percent', 'materials_amount', 'sent_at'])
