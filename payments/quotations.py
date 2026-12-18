"""Service Quotation rules: the handyman prices the job in one quotation and the system sends it.

    handyman submits  -> fee added to labour only -> sent to the customer (customer notified)
    customer answers  -> approve / decline / ask for changes (handyman notified)
    changes asked     -> the handyman sends a new version; the old one is kept as "replaced"

Materials the handyman buys are lines on the same quotation, at cost. A MaterialPurchaseRequest is kept
in step with those lines so receipts can still be uploaded and reviewed against it.

After the customer approves, the handyman buys the materials, uploads each receipt and says when every
receipt is uploaded. Once the administrator has reviewed them all (none waiting, no rejected receipt
still to replace), the system sends the Final Material Quotation: the actual cost, one line per approved
receipt, always sent even when it matches the quotation. The customer only reads it. The job invoice was issued
when the customer approved the quotation (spec 3.1) and bills labour + fee + the materials as quoted, so the
customer already paid for the materials. Any unused amount is recorded as a refund (spec 5.7a).

Higher material cost: the handyman checks the prices before buying, and again during the job (items found on
site, or prices that changed after the first receipts). If the materials will cost more than the approved
quotation, they send the new total (send_higher_cost) instead of buying more, until they have said every receipt
is uploaded (spec 5.5a). Receipt uploads wait for the customer's answer and payment:
    approve          the new material total is used (approved_materials). The system issues an invoice for the
                     difference; the handyman buys once the customer has paid it (spec 5.5a, 5.12)
    ask for changes  the handyman sends a new version, or withdraws it if the original price now works
    decline          nothing extra is bought. The request is cancelled only when nothing is paid yet (its unpaid
                     invoice is cancelled too); a job that is already paid stays open for the administrator
If the handyman buys more than approved without asking, the final material quotation charges only the
approved amount (the receipts total is still shown).

Quotation checks: before a Service Quotation (or a new version) reaches the customer, the system checks it
(check_quotation). If a check fails it is HELD and the administrators are told; nothing reaches the
customer. The administrator approves it (sent to the customer) or returns it to the handyman with a
reason; the handyman fixes it and sends it again, and the checks run again.
    price            total outside the price range the admin set for the service (Manage Services)
    high amount      total above the quotation hold amount on the admin Settings page (none when it is empty)
    missing details  work to be done, or parts or areas, is empty
    missing hours    no estimated hours (while QUOTATION_REQUIRE_HOURS is True in settings.py)
    hours and price  labour per hour outside the hourly rate range on the admin Settings page
    too short        the work to be done has fewer than QUOTATION_MIN_WORDS words (settings.py, default 5)
    does not match   the description shares no word with the service, its category or their keywords
This module must not import payments.views."""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequestAssignment
from notifications.services import notify_admins, notify_user
from services.models import Service, ServiceCategory
from site_settings.values import current as current_settings
from .material_navigation import material_request_url
from . import auto_invoice
from .cancellation import cancel_unpaid_invoices
from .expiry import expire_for_request
from .models import (LabourEstimate, MaterialPurchaseRequest, MaterialReceipt, Quotation, QuotationLine,
                     processing_fee_percent)

CENT = Decimal('0.01')
LIVE = [Quotation.DRAFT, Quotation.SENT, Quotation.REVISION_REQUESTED, Quotation.REVISED, Quotation.ACCEPTED,
        Quotation.HELD, Quotation.RETURNED]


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
    live = service_request.quotations.filter(quotation_type=Quotation.SERVICE, status__in=LIVE)
    # A sent quotation past its validity date is as good as expired: it must not block a new one while the
    # daily job has not run yet (submit_service_quotation expires it before the new one is saved)
    live = live.exclude(status=Quotation.SENT, valid_until__lt=timezone.localdate())
    if live.exists():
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


def _clean_hours(value):
    """The estimated hours as a Decimal, or None when left empty. Never negative, and not more than a month's work."""
    if value in (None, ''):
        return None
    try:
        hours = Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise ValidationError("Enter the estimated hours as a number.")
    if hours <= 0:
        raise ValidationError("The estimated hours must be more than 0.")
    if hours > 999:
        raise ValidationError("The estimated hours cannot be more than 999.")
    return hours


def _clean_valid_until(value):
    """The last day the customer can answer, or None (then QUOTATION_VALID_DAYS decides, if it is set)."""
    if value in (None, ''):
        return None
    if isinstance(value, str):
        try:
            value = datetime.strptime(value, '%Y-%m-%d').date()
        except ValueError:
            raise ValidationError("Enter the validity date as year-month-day.")
    if value < timezone.localdate():
        raise ValidationError("The validity date cannot be in the past.")
    return value


def _build(service_request, handyman, *, work_to_do, parts_or_areas, labour, materials, note, previous=None,
           service=None, hours=None, valid_until=None, subject_to_change=False):
    """Create the estimate, the quotation and its lines, then check it: sent, or held for the administrator."""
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
        total_amount=labour + fee + materials_total, previous=previous, service=service,
        estimated_hours=hours, valid_until=valid_until, subject_to_change=subject_to_change,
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
    reasons = check_quotation(quotation, work_to_do, parts_or_areas)
    if reasons:
        quotation.status, quotation.hold_reasons = Quotation.HELD, '\n'.join(reasons)
        quotation.save(update_fields=['status', 'hold_reasons'])
    else:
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
                             materials=(), note='', service=None, estimated_hours=None, valid_until=None,
                             subject_to_change=False):
    """The handyman sends a new Service Quotation. It goes straight to the customer unless a check holds it."""
    if getattr(handyman, 'role', None) != 'handyman':
        raise ValidationError("Only a handyman can send a quotation.")
    reason = can_quote(handyman, service_request)
    if reason:
        raise ValidationError(reason)
    labour = _validate(work_to_do, parts_or_areas, labour_amount)
    materials = clean_materials(materials)
    service = _clean_service(service, service_request)
    hours, valid_until = _clean_hours(estimated_hours), _clean_valid_until(valid_until)
    with transaction.atomic():
        expire_for_request(service_request)
        quotation = _build(service_request, handyman, work_to_do=work_to_do, parts_or_areas=parts_or_areas,
                           labour=labour, materials=materials, note=note, service=service, hours=hours,
                           valid_until=valid_until, subject_to_change=bool(subject_to_change))
    _after_check(quotation)
    return quotation


def revise_service_quotation(handyman, quotation, *, work_to_do, parts_or_areas, labour_amount,
                             materials=(), note='', service=None, estimated_hours=None, valid_until=None,
                             subject_to_change=False):
    """The handyman sends a new version: after the customer asked for changes, or after the administrator
    returned a held quotation. The new version is checked again."""
    if not quotation.is_service:
        raise ValidationError("Only a Service Quotation can be revised by the handyman.")
    if quotation.handyman != handyman:
        raise ValidationError("Only the handyman who sent this quotation can revise it.")
    if quotation.status not in (Quotation.REVISION_REQUESTED, Quotation.RETURNED):
        raise ValidationError("This quotation can be changed only after the customer asks for changes or the "
                              "administrator returns it.")
    labour = _validate(work_to_do, parts_or_areas, labour_amount)
    materials = clean_materials(materials)
    service = _clean_service(service, quotation.request)
    hours, valid_until = _clean_hours(estimated_hours), _clean_valid_until(valid_until)
    with transaction.atomic():
        quotation.status = Quotation.REPLACED
        quotation.save(update_fields=['status'])
        new = _build(quotation.request, handyman, work_to_do=work_to_do, parts_or_areas=parts_or_areas,
                     labour=labour, materials=materials, note=note, previous=quotation, service=service,
                     hours=hours, valid_until=valid_until, subject_to_change=bool(subject_to_change))
    _after_check(new)
    return new


# ------------------------------------------------------------- quotation checks
# Common words that say nothing about the kind of job, left out of the "does not match" check
STOP_WORDS = set(
    "the and for with from that this into will are was were has have had all any its our your their them "
    "they then than there here which what when where who how not but can could should would also some more "
    "most very just only each other such per new old one two three four five six job work works fix fixed "
    "fixing repair repairs repaired replace replaced replacement check checked install installed "
    "installation service services area areas part parts customer handyman labour material materials".split())


def _stem(word):
    """A rough root, so 'pipe', 'pipes' and 'piping' (or 'valve' and 'valves') compare as the same word."""
    for end in ('ing', 'ed', 'es', 's'):
        if word.endswith(end) and len(word) - len(end) >= 3:
            word = word[:-len(end)]
            break
    return word.rstrip('e') if len(word) > 3 else word


def _words(text):
    """The meaningful words of a text, simplified so 'pipes', 'piping' and 'pipe' count as one."""
    return {_stem(w) for w in re.findall(r'[a-z]+', (text or '').lower()) if len(w) >= 3 and w not in STOP_WORDS}


def min_words():
    return int(getattr(settings, 'QUOTATION_MIN_WORDS', 5))


def services_for(service_request):
    """The services the handyman can choose for a request: the active ones in the request's category, or
    every active service when the category is not one of the admin's categories."""
    services = Service.objects.active().select_related('category')
    in_category = services.filter(category__name__iexact=(service_request.service_category or '').strip())
    return list(in_category if in_category.exists() else services)


def _clean_service(service, service_request):
    if service in (None, ''):
        return None
    if not isinstance(service, Service):
        service = Service.objects.filter(pk=service).first()
    if service is None or service not in services_for(service_request):
        raise ValidationError("Choose a service from the list.")
    return service


def _match_words(quotation):
    """Words that show a description belongs to this request: its category and that category's services,
    and the service the handyman chose. Empty when there is nothing to compare with."""
    text = []
    category = ServiceCategory.objects.filter(
        name__iexact=(quotation.request.service_category or '').strip()).first()
    if category:
        text.append(category.name)
        for svc in category.services.all():
            text += [svc.name, svc.description, svc.keywords.replace(',', ' ')]
    if quotation.service_id:
        svc = quotation.service
        text += [svc.name, svc.description, svc.keywords.replace(',', ' '), svc.category.name]
    return _words(' '.join(text))


def _hours_reasons(quotation):
    """Missing hours, and hours against price: the labour divided by the hours is the hourly rate, which must
    be within the minimum and maximum hourly rate on the admin Settings page (no check while empty).
    Missing hours is checked while QUOTATION_REQUIRE_HOURS is True (the handyman form always asks for them)."""
    hours = quotation.estimated_hours
    if hours is None:
        if getattr(settings, 'QUOTATION_REQUIRE_HOURS', False):
            return ["Missing hours: the quotation has no estimated hours."]
        return []
    site = current_settings()
    low, high = site.min_hourly_rate, site.max_hourly_rate
    if (low is None and high is None) or hours <= 0:
        return []
    rate = (quotation.labour_amount / hours).quantize(CENT, rounding=ROUND_HALF_UP)
    if low is not None and rate < low:
        return [f"Hours against price: MUR {quotation.labour_amount:,.2f} for {hours:g} hours is MUR {rate:,.2f} an hour, "
                f"below the usual MUR {low:,.2f}."]
    if high is not None and rate > high:
        return [f"Hours against price: MUR {quotation.labour_amount:,.2f} for {hours:g} hours is MUR {rate:,.2f} an hour, "
                f"above the usual MUR {high:,.2f}."]
    return []


def check_quotation(quotation, work_to_do, parts_or_areas):
    """The quotation checks. Returns the failed checks in plain words; empty means it can be sent."""
    reasons = []
    if not (work_to_do or '').strip() or not (parts_or_areas or '').strip():
        reasons.append("Missing details: the work to be done or the parts or areas involved are empty.")
    count = len(re.findall(r'\w+', work_to_do or ''))
    if 0 < count < min_words():
        reasons.append(f"Too short: the work to be done has {count} word{'s' if count != 1 else ''} "
                       f"(at least {min_words()} needed).")
    svc = quotation.service
    if svc is not None and (svc.price_min is not None or svc.price_max is not None):
        low, high, total = svc.price_min, svc.price_max, quotation.total_amount
        if (low is not None and total < low) or (high is not None and total > high):
            shown = (f"MUR {low:,.2f} to {high:,.2f}" if low is not None and high is not None
                     else f"at least MUR {low:,.2f}" if low is not None else f"up to MUR {high:,.2f}")
            reasons.append(f"Price: the total MUR {total:,.2f} is outside the usual range for {svc.name} "
                           f"({shown}).")
    reasons += _hours_reasons(quotation)
    hold = current_settings().quotation_hold_amount
    if hold is not None and quotation.total_amount > hold:
        reasons.append(f"High amount: the total MUR {quotation.total_amount:,.2f} is above MUR {hold:,.2f}, "
                       "so an administrator checks it first.")
    expected = _match_words(quotation)
    if expected and not (_words(f"{work_to_do} {parts_or_areas}") & expected):
        asked = quotation.service.name if quotation.service_id else quotation.request.service_category
        reasons.append(f"Does not match: the description does not seem to be about {asked}.")
    return reasons


def _after_check(quotation):
    """Tell the right people: the customer if it was sent, the administrators if it was held."""
    if quotation.status == Quotation.SENT:
        notify_customer_sent(quotation)
        return
    ref = quotation.request.reference
    notify_admins('quotation', f"Quotation held for {ref}",
                  f"A quotation of MUR {quotation.total_amount:,.2f} for {ref} needs your check. "
                  + ' '.join(quotation.hold_reason_list),
                  url=reverse('payments:quotation_detail_admin', args=[quotation.pk]))


def approve_held(admin, quotation):
    """The administrator approves a held quotation: it is sent to the customer."""
    _check_admin_decision(admin, quotation)
    with transaction.atomic():
        quotation.checked_by, quotation.checked_at = admin, timezone.now()
        quotation.send()
    notify_customer_sent(quotation)
    if quotation.handyman:
        ref = quotation.request.reference
        notify_user(quotation.handyman, 'quotation', f"Quotation approved and sent for {ref}",
                    f"The administrator checked your quotation for {ref} and sent it to the customer.",
                    url=reverse('payments:handyman_quotation_detail', args=[quotation.pk]))
    return quotation


def return_held(admin, quotation, note):
    """The administrator sends a held quotation back to the handyman with a reason."""
    _check_admin_decision(admin, quotation)
    if not (note or '').strip():
        raise ValidationError("Say what the handyman should change.")
    quotation.status, quotation.admin_note = Quotation.RETURNED, note.strip()
    quotation.checked_by, quotation.checked_at = admin, timezone.now()
    quotation.save(update_fields=['status', 'admin_note', 'checked_by', 'checked_at'])
    if quotation.handyman:
        ref = quotation.request.reference
        notify_user(quotation.handyman, 'quotation', f"Quotation returned for {ref}",
                    f"The administrator returned your quotation for {ref}: {quotation.admin_note}",
                    url=reverse('payments:handyman_quotation_detail', args=[quotation.pk]))
    return quotation


def _check_admin_decision(admin, quotation):
    if getattr(admin, 'role', None) != 'admin':
        raise ValidationError("Only an administrator can decide on a held quotation.")
    if quotation.status != Quotation.HELD:
        raise ValidationError("Only a held quotation can be approved or returned.")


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


# ------------------------------------------------------------- higher material cost
WAITING = [Quotation.SENT, Quotation.REVISION_REQUESTED]


def approved_materials(service):
    """The material amount the customer agreed to: the approved higher cost, else the quotation's materials."""
    extra = service.extra_costs.filter(status=Quotation.ACCEPTED).first()
    return extra.materials_amount if extra else service.materials_amount


def waiting_higher_cost(service):
    """The higher material cost waiting for the customer (sent, or changes asked), or None."""
    return service.extra_costs.filter(status__in=WAITING).order_by('-created_at').first()


def latest_higher_cost(service):
    """The newest higher material cost of a Service Quotation (any status except replaced), or None."""
    return service.extra_costs.exclude(status=Quotation.REPLACED).order_by('-created_at').first()


def higher_cost_issue(handyman, purchase):
    """Why the handyman cannot send a higher material cost now. Empty text means they can."""
    service = purchase.quotation
    if purchase.handyman_id != getattr(handyman, 'pk', None):
        return "Only the handyman buying the materials can do this."
    if service is None or not service.is_service or service.status != Quotation.ACCEPTED:
        return "This is only for a Service Quotation the customer approved."
    if getattr(service, 'final_material', None) is not None:
        return "The final material quotation has already been sent."
    if service.request.status in ('cancelled', 'completed'):
        return "This request is closed."
    if service.materials_amount <= 0:
        return "This quotation has no materials."
    if purchase.receipts_done_at:
        return "You said every receipt is uploaded, so it is too late to raise the cost. Ask the administrator."
    spent = sum((r.amount_spent for r in purchase.receipts.all() if r.status != MaterialReceipt.REJECTED), Decimal('0'))
    approved = approved_materials(service)
    if spent > approved:
        return (f"You already spent MUR {spent:,.2f}, more than the MUR {approved:,.2f} the customer approved. "
                "A higher cost has to be approved before the materials are bought, so ask the administrator.")
    live = service.extra_costs.filter(status__in=WAITING + [Quotation.ACCEPTED]).first()
    if live is not None:
        return ("The customer already approved a higher cost." if live.status == Quotation.ACCEPTED
                else "A higher cost is already waiting for the customer.")
    return ""


def send_higher_cost(handyman, purchase, *, materials, reason, previous=None):
    """The handyman sends the new material prices before buying. Returns the new higher material cost.
    previous: the version the customer asked to change (it becomes "replaced")."""
    service = purchase.quotation
    if previous is not None:
        if not previous.is_extra or previous.extra_for_id != getattr(service, 'pk', None):
            raise ValidationError("This higher cost does not belong to this quotation.")
        if previous.status != Quotation.REVISION_REQUESTED:
            raise ValidationError("A new version can be sent only after the customer asks for changes.")
        if purchase.handyman_id != getattr(handyman, 'pk', None):
            raise ValidationError("Only the handyman buying the materials can do this.")
    else:
        issue = higher_cost_issue(handyman, purchase)
        if issue:
            raise ValidationError(issue)
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError("Explain why the materials cost more.")
    lines = clean_materials(materials)
    if not lines:
        raise ValidationError("Add the materials with their new prices.")
    new_total = sum((m['total'] for m in lines), Decimal('0'))
    base = service.materials_amount
    if new_total <= base:
        raise ValidationError(f"The new total (MUR {new_total:,.2f}) is not higher than the approved MUR {base:,.2f}. "
                              "If the prices are the same or lower, just buy the materials.")
    with transaction.atomic():
        if previous is not None:
            previous.status = Quotation.REPLACED
            previous.save(update_fields=['status'])
        extra = Quotation(request=service.request, quotation_type=Quotation.EXTRA, extra_for=service,
                          labour_estimate=service.labour_estimate, created_by=handyman,
                          work_description=reason, handyman_note=reason, materials_amount=new_total,
                          total_amount=new_total - base, previous=previous,
                          revision_number=previous.revision_number + 1 if previous else 1)
        extra.full_clean()
        extra.save()
        QuotationLine.objects.bulk_create([
            QuotationLine(quotation=extra, line_type=QuotationLine.MATERIAL, position=n, description=m['description'],
                          quantity=m['quantity'], unit_price=m['unit_price'], total=m['total'])
            for n, m in enumerate(lines, start=1)])
        extra.send()
    ref = service.request.reference
    declining = ("Declining keeps your job as quoted: the extra materials are not bought and you pay nothing more."
                 if auto_invoice.money_received(service.request)
                 else "Declining cancels your request: nothing has been paid or bought.")
    notify_user(service.request.customer, 'quotation', f"Higher material cost for {ref}",
                f"Your handyman needs to raise the materials for {ref} from MUR {base:,.2f} to "
                f"MUR {new_total:,.2f} (MUR {extra.total_amount:,.2f} more). Nothing more is bought until you "
                f"approve it and pay the difference. Approve it, ask for changes or decline. {declining}",
                url=reverse('payments:quotation_detail', args=[extra.pk]))
    return extra


def withdraw_higher_cost(handyman, extra):
    """The handyman takes back a higher cost (e.g. after the customer asked for changes, the original price
    works). Receipts can be uploaded again at the approved amount."""
    if not extra.is_extra or extra.handyman != handyman:
        raise ValidationError("Only the handyman who sent this higher cost can withdraw it.")
    if extra.status not in WAITING:
        raise ValidationError("Only a higher cost waiting for the customer can be withdrawn.")
    extra.status = Quotation.CANCELLED
    extra.save(update_fields=['status'])
    ref = extra.request.reference
    notify_user(extra.request.customer, 'quotation', f"Higher material cost withdrawn for {ref}",
                f"Your handyman withdrew the higher material cost for {ref}. The materials stay at "
                f"MUR {extra.extra_for.materials_amount:,.2f}, as in your quotation.",
                url=reverse('payments:quotation_detail', args=[extra.extra_for_id]))


def answer_higher_cost(customer, extra, answer, note=''):
    """The customer approves ('accept'), asks for changes ('revision') or declines ('decline').
    Approving issues an invoice for the difference. Declining cancels the request when nothing is paid yet;
    a job that is already paid stays open."""
    if not extra.is_extra:
        raise ValidationError("This is not a higher material cost.")
    service, ref = extra.extra_for, extra.request.reference
    handyman = extra.handyman
    with transaction.atomic():
        if answer == 'accept':
            extra.accept(customer)
            purchase = getattr(service, 'purchase_request', None)
            if purchase is not None:          # My Materials shows the approved amount and the new prices
                purchase.estimated_cost = extra.materials_amount
                purchase.items = '\n'.join(f"{l.quantity.normalize():f} x {l.description} @ MUR {l.unit_price}"
                                           for l in extra.lines.all())
                purchase.save(update_fields=['estimated_cost', 'items'])
        elif answer == 'revision':
            extra.request_revision(customer, note)
        elif answer == 'decline':
            extra.decline(customer)
            paid = auto_invoice.money_received(service.request)     # money paid: the job is not cancelled
            if not paid:
                _cancel_request(service)
        else:
            raise ValidationError("Unknown answer.")
    url = material_request_url(
        getattr(service, 'purchase_request', None)
    )
    if answer == 'accept':
        additional = auto_invoice.issue_additional_if_ready(extra)      # spec 5.5a: paid before the extra is bought
        title, message = (f"Higher material cost approved for {ref}",
                          f"The customer approved MUR {extra.materials_amount:,.2f} for the materials of {ref}. "
                          + (f"They now pay the difference (invoice {additional.number}). Buy the materials once "
                             "the administrator confirms the payment." if additional is not None
                             else "You can buy them now and upload each receipt."))
    elif answer == 'revision':
        title, message = (f"Changes asked on the higher cost for {ref}",
                          f"The customer asked for changes to the higher material cost for {ref}: {extra.customer_note}")
    elif paid:
        title, message = (f"Higher material cost declined for {ref}",
                          f"The customer declined the higher material cost for {ref}. The job is already paid, so it "
                          "is not cancelled: do not buy the extra materials. The administrator will decide.")
        notify_admins('service_request', f"Higher material cost declined for {ref}",
                      f"The customer declined the higher material cost (MUR {extra.total_amount:,.2f} more) for {ref}. "
                      "The job is already paid, so it was not cancelled. Decide how to continue.",
                      url=reverse('bookings:admin_request_detail', args=[extra.request_id]))
    else:
        title, message = (f"Request {ref} cancelled",
                          f"The customer declined the higher material cost for {ref}, so the request is cancelled. "
                          "Do not buy the materials.")
        notify_admins('service_request', f"Request {ref} cancelled",
                      f"The customer declined the higher material cost (MUR {extra.total_amount:,.2f} more) for {ref}. "
                      "The request is cancelled; nothing was bought.",
                      url=reverse('bookings:admin_request_detail', args=[extra.request_id]))
    if handyman:
        notify_user(handyman, 'quotation', title, message, url=url)
    return extra


def _cancel_request(service):
    """The customer declined a higher cost before paying anything: the request, its Service Quotation and its
    unpaid invoices are cancelled."""
    service.status = Quotation.CANCELLED
    service.save(update_fields=['status'])
    service_request = service.request
    cancel_unpaid_invoices(service_request)
    service_request.status = 'cancelled'
    service_request.save(update_fields=['status', 'updated_at'])


# ------------------------------------------------------------- final material quotation
def receipts_done(handyman, purchase):
    """The handyman says every receipt is uploaded. After this only a rejected receipt can be replaced.
    Sends the final material quotation straight away if every receipt is already approved."""
    if purchase.handyman_id != getattr(handyman, 'pk', None):
        raise ValidationError("Only the handyman who bought the materials can do this.")
    quotation = purchase.quotation
    if quotation is None or not quotation.is_service or quotation.status != Quotation.ACCEPTED:
        raise ValidationError("This is only for an approved Service Quotation.")
    if getattr(quotation, 'final_material', None) is not None:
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
    if purchase.quotation is not None and waiting_higher_cost(purchase.quotation) is not None:
        return "The customer has not answered the higher material cost."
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
    if (service is None or not service.is_service or service.status != Quotation.ACCEPTED
            or getattr(service, 'final_material', None) is not None or final_waiting_for(purchase)):
        return None
    approved = [r for r in purchase.receipts.order_by('created_at') if r.status == MaterialReceipt.APPROVED]
    actual = sum((r.amount_spent for r in approved), Decimal('0'))
    # Bought more than approved without asking first: the customer pays only the approved amount
    total = min(actual, approved_materials(service))
    reviewer = max(approved, key=lambda r: r.reviewed_at).reviewed_by or service.created_by
    ref = service.request.reference
    with transaction.atomic():
        # total_amount: what the customer pays; materials_amount: what the receipts came to
        final = Quotation(request=service.request, quotation_type=Quotation.FINAL, based_on=service,
                          labour_estimate=service.labour_estimate, created_by=reviewer, total_amount=total,
                          materials_amount=actual,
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
    auto_invoice.record_unused_materials(final)     # the customer paid for the materials first (spec 5.7a)
    return final


def _notify_final_sent(final):
    service, ref = final.based_on, final.request.reference
    agreed = approved_materials(service)
    if final.materials_amount > final.total_amount:
        message = (f"Your handyman bought the materials for {ref}. The receipts came to MUR {final.materials_amount:,.2f}, "
                   f"more than the MUR {agreed:,.2f} you approved, so you pay only MUR {final.total_amount:,.2f}.")
    else:
        same = final.total_amount == agreed
        message = (f"Your handyman bought the materials for {ref}. The actual cost is MUR {final.total_amount:,.2f}"
                   + (", the same as approved." if same else f" (you approved MUR {agreed:,.2f})."))
    if auto_invoice.paid_job_invoice(final.request) is not None:
        unused = agreed - final.total_amount
        message += (f" You already paid for the materials, so the unused MUR {unused:,.2f} is refunded to you."
                    if unused > 0 else " This is what you already paid for the materials.")
    else:
        message += " It will be on your invoice, paid before the work starts."
    notify_user(final.request.customer, 'quotation', f"Final material cost for {ref}", message,
                url=reverse('payments:quotation_detail', args=[final.pk]))
    if service.handyman:
        notify_user(service.handyman, 'quotation', f"Final material quotation sent for {ref}",
                    f"Every receipt for {ref} is approved. The customer was sent the material cost: "
                    f"MUR {final.total_amount:,.2f}."
                    + (f" Your receipts came to MUR {final.materials_amount:,.2f}, more than the approved "
                       f"MUR {agreed:,.2f}: the difference is not charged to the customer."
                       if final.materials_amount > final.total_amount else ''),
                    url=material_request_url(
                        getattr(service, 'purchase_request', None)
                    ))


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
