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

Higher material cost: before buying anything, the handyman checks the prices. If the materials will cost
more than the approved quotation, they send the new prices (send_higher_cost) instead of buying. Receipt
uploads wait for the customer's answer:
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
    missing hours    no estimated hours were given
    hours and price  labour divided by the hours is outside the hourly rate range on the admin Settings page
    materials        only when the Settings page says an administrator confirms who provides the materials
    high amount      total above the quotation hold amount on the admin Settings page (none when it is empty)
    missing details  work to be done, or parts or areas, is empty
    too short        the work to be done has fewer than QUOTATION_MIN_WORDS words (settings.py, default 5)
    does not match   the description shares no word with the service, its category or their keywords

Declined or expired: the customer has until valid_until to answer (sent date + the days on the Settings page).
Declining, or no answer by then (python manage.py expire_quotations, every day), releases the handyman and
reopens the request, so the customer can choose another handyman under the same reference.

Materials the customer supplies: when the customer said they provide the materials, the handyman lists what is
needed (CustomerMaterial). After approving the quotation, the customer adds a photo of each item.
This module must not import payments.views."""
import re
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import timezone

from bookings.attachments import check_photo
from bookings.models import ServiceRequest, ServiceRequestAssignment
from notifications.services import notify_admins, notify_user
from services.models import Service, ServiceCategory
from site_settings.values import current as current_settings
from .material_navigation import material_request_url
from . import auto_invoice
from .cancellation import cancel_unpaid_invoices
from .models import (
    CustomerMaterial,
    Invoice,
    LabourEstimate,
    MaterialPurchaseRequest,
    MaterialReceipt,
    Quotation,
    QuotationLine,
    processing_fee_percent,
)

CENT = Decimal('0.01')
LIVE = [Quotation.DRAFT, Quotation.SENT, Quotation.REVISION_REQUESTED, Quotation.REVISED, Quotation.ACCEPTED,
        Quotation.HELD, Quotation.RETURNED]
# The default for estimated_hours: a caller that does not know about hours, so they are not checked. The
# website always passes the field: empty (None) means the handyman left it out, which holds the quotation.
HOURS_NOT_ASKED = object()
MAX_HOURS = Decimal('999.99')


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


def clean_hours(value):
    """The estimated hours as a number, or None when they were left empty."""
    if value is HOURS_NOT_ASKED or value is None or str(value).strip() == '':
        return None
    hours = _money(value, 'the estimated hours')
    if not hours.is_finite() or not 0 < hours <= MAX_HOURS:
        raise ValidationError("The estimated hours must be more than 0 and less than 1,000.")
    return hours


def clean_customer_materials(rows, service_request):
    """The items the customer must supply, from the form. Empty rows are skipped.
    Each row: description, quantity (a whole number)."""
    items = []
    for number, row in enumerate(rows, start=1):
        description, quantity = (row.get('description') or '').strip(), str(row.get('quantity') or '').strip()
        if not description and not quantity:
            continue
        if not description:
            raise ValidationError(f"Customer item {number}: describe the item.")
        if len(description) > 200:
            raise ValidationError(f"Customer item {number}: keep the description under 200 characters.")
        if not re.fullmatch(r'[0-9]{1,5}', quantity) or int(quantity) < 1:
            raise ValidationError(f"Customer item {number}: the quantity must be a whole number of at least 1.")
        items.append({'description': description, 'quantity': int(quantity)})
    if items and service_request.materials_provider == ServiceRequest.MATERIALS_HANDYMAN:
        raise ValidationError("You provide the materials for this request, so list them under Materials.")
    return items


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
    # (cancelled ones belong to a handyman who left the job: the next one starts with a Service Quotation)
    if (service_request.quotations.filter(quotation_type=Quotation.LABOUR).exclude(status=Quotation.CANCELLED).exists()
            or service_request.labour_estimates.filter(handyman=handyman)
            .exclude(quotations__quotation_type=Quotation.SERVICE).exists()):
        return "This request uses the earlier estimate process."
    # The customer pays for the visit, so the price comes after it
    if service_request.appointments.filter(appointment_type='inspection', status__in=['pending', 'confirmed']).exists():
        return ("An inspection visit is scheduled. Mark it as done on Job Requests before you send the quotation, "
                "or ask the administrator to cancel it.")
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


def _build(service_request, handyman, *, work_to_do, parts_or_areas, labour, materials, note, previous=None,
           service=None, hours=HOURS_NOT_ASKED, customer_materials=()):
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
        estimated_hours=clean_hours(hours),
        revision_number=previous.revision_number + 1 if previous else 1)
    if materials and service_request.materials_provider == ServiceRequest.MATERIALS_CUSTOMER:
        raise ValidationError("The customer provides the materials for this request, so remove the Materials lines. "
                              "List what they need under \"The customer supplies\".")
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
    CustomerMaterial.objects.bulk_create([
        CustomerMaterial(quotation=quotation, position=n, **item) for n, item in enumerate(customer_materials, start=1)])
    _sync_purchase(quotation, handyman, materials)
    reasons = check_quotation(quotation, work_to_do, parts_or_areas, hours_asked=hours is not HOURS_NOT_ASKED)
    if reasons:
        quotation.status, quotation.hold_reasons = Quotation.HELD, '\n'.join(reasons)
        quotation.save(update_fields=['status', 'hold_reasons'])
    else:
        quotation.send()
    return quotation


def _sync_purchase(quotation, handyman, materials):
    purchase = MaterialPurchaseRequest.objects.filter(
        request=quotation.request,
        handyman=handyman,
    ).first()

    if not materials:
        if purchase and not purchase.receipts.exists():
            purchase.delete()
        elif purchase:
            purchase.quotation = quotation
            purchase.save(update_fields=['quotation'])
        return

    items = '\n'.join(
        f"{m['quantity'].normalize():f} x "
        f"{m['description']} @ MUR {m['unit_price']}"
        for m in materials
    )

    if purchase is None:
        purchase = MaterialPurchaseRequest(
            request=quotation.request,
            handyman=handyman,
        )

    purchase.items = items
    purchase.estimated_cost = quotation.materials_amount
    purchase.status = MaterialPurchaseRequest.FORWARDED
    purchase.quotation = quotation
    purchase.save()

def ensure_on_site_purchase(job):
    """Get or create the purchase record for an active job."""

    from jobs.models import Job

    if job.status != Job.IN_PROGRESS:
        return None

    if not job.service_request_id:
        return None

    quotation = Quotation.objects.filter(
        request_id=job.service_request_id,
        labour_estimate__handyman_id=job.handyman_id,
        quotation_type=Quotation.SERVICE,
        status=Quotation.ACCEPTED,
    ).order_by('-pk').first()

    if quotation is None:
        return None

    purchase, _ = MaterialPurchaseRequest.objects.get_or_create(
        quotation=quotation,
        defaults={
            'request': job.service_request,
            'handyman': job.handyman,
            'items': '',
            'estimated_cost': quotation.materials_amount,
            'status': MaterialPurchaseRequest.FORWARDED,
        },
    )

    return purchase

def submit_service_quotation(handyman, service_request, *, work_to_do, parts_or_areas, labour_amount,
                             materials=(), note='', service=None, estimated_hours=HOURS_NOT_ASKED,
                             customer_materials=()):
    """The handyman sends a new Service Quotation. It goes straight to the customer unless a check holds it."""
    if getattr(handyman, 'role', None) != 'handyman':
        raise ValidationError("Only a handyman can send a quotation.")
    reason = can_quote(handyman, service_request)
    if reason:
        raise ValidationError(reason)
    labour = _validate(work_to_do, parts_or_areas, labour_amount)
    materials = clean_materials(materials)
    service = _clean_service(service, service_request)
    customer_materials = clean_customer_materials(customer_materials, service_request)
    with transaction.atomic():
        quotation = _build(service_request, handyman, work_to_do=work_to_do, parts_or_areas=parts_or_areas,
                           labour=labour, materials=materials, note=note, service=service, hours=estimated_hours,
                           customer_materials=customer_materials)
        from bookings.services import close_inspection      # local import avoids a circular import
        close_inspection(service_request, handyman)
    _after_check(quotation)
    return quotation


def revise_service_quotation(handyman, quotation, *, work_to_do, parts_or_areas, labour_amount,
                             materials=(), note='', service=None, estimated_hours=HOURS_NOT_ASKED,
                             customer_materials=()):
    """The handyman sends a new version: after the customer asked for changes, or after the administrator
    returned a held quotation. The new version is checked again."""
    quotation.refresh_from_db()

    if not quotation.is_service:
        raise ValidationError("Only a Service Quotation can be revised by the handyman.")

    if quotation.handyman != handyman:
        raise ValidationError("Only the handyman who sent this quotation can revise it.")

    if quotation.status not in (Quotation.REVISION_REQUESTED, Quotation.RETURNED):
        raise ValidationError(
            "This quotation can be changed only after the customer asks for changes or the "
            "administrator returns it."
        )
    labour = _validate(work_to_do, parts_or_areas, labour_amount)
    materials = clean_materials(materials)
    service = _clean_service(service, quotation.request)
    customer_materials = clean_customer_materials(customer_materials, quotation.request)
    with transaction.atomic():
        quotation.status = Quotation.REPLACED
        quotation.save(update_fields=['status'])
        new = _build(quotation.request, handyman, work_to_do=work_to_do, parts_or_areas=parts_or_areas,
                     labour=labour, materials=materials, note=note, previous=quotation, service=service,
                     hours=estimated_hours, customer_materials=customer_materials)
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


def _range_text(low, high, each=''):
    if low is not None and high is not None:
        return f"MUR {low:,.2f} to {high:,.2f}{each}"
    return f"at least MUR {low:,.2f}{each}" if low is not None else f"up to MUR {high:,.2f}{each}"


def _outside(value, low, high):
    return (low is not None and value < low) or (high is not None and value > high)


def check_quotation(quotation, work_to_do, parts_or_areas, *, hours_asked=True):
    """The quotation checks. Returns the failed checks in plain words; empty means it can be sent.
    hours_asked=False: the quotation was not made on the website form, so missing hours are not a failure."""
    reasons = []
    site = current_settings()
    if not (work_to_do or '').strip() or not (parts_or_areas or '').strip():
        reasons.append("Missing details: the work to be done or the parts or areas involved are empty.")
    count = len(re.findall(r'\w+', work_to_do or ''))
    if 0 < count < min_words():
        reasons.append(f"Too short: the work to be done has {count} word{'s' if count != 1 else ''} "
                       f"(at least {min_words()} needed).")
    svc = quotation.service
    if (
        not quotation.is_extra
        and svc is not None
        and (svc.price_min is not None or svc.price_max is not None)
    ):
        low, high, total = svc.price_min, svc.price_max, quotation.total_amount
        if _outside(total, low, high):
            reasons.append(f"Price: the total MUR {total:,.2f} is outside the usual range for {svc.name} "
                           f"({_range_text(low, high)}).")
    # Compared without rounding; the text shows the rate rounded to cents
    if quotation.estimated_hours is None:
        if hours_asked and not quotation.is_extra:          # hours price labour: materials alone have none
            reasons.append("Missing hours: the handyman did not say how many hours the work takes.")
    elif _outside(quotation.labour_amount / quotation.estimated_hours, site.hourly_rate_min, site.hourly_rate_max):
        reasons.append(f"Hours and price: MUR {quotation.labour_amount:,.2f} for {quotation.hours_text} "
                       f"is MUR {quotation.hourly_rate:,.2f} an hour, outside the usual rate "
                       f"({_range_text(site.hourly_rate_min, site.hourly_rate_max, ' an hour')}).")
    if not quotation.is_extra and needs_provider_confirmation(quotation.request, site):
        said = quotation.request.get_materials_provider_display() or 'no answer on the request'
        reasons.append(f"Materials: confirm who provides the materials (customer's answer: {said}).")
    hold = site.quotation_hold_amount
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


def needs_provider_confirmation(service_request, site=None):
    """True when the Settings page asks an administrator to confirm who provides the materials, and nobody has
    done it for this request yet."""
    site = site or current_settings()
    return site.confirm_materials_provider and service_request.materials_confirmed_at is None


def materials_mismatch(quotation):
    """Why the quotation contradicts who provides the materials, or ''."""
    provider = quotation.request.materials_provider
    if provider == ServiceRequest.MATERIALS_CUSTOMER and quotation.materials_amount > 0:
        return (f"The customer provides the materials, but this quotation charges MUR "
                f"{quotation.materials_amount:,.2f} for materials.")
    if provider == ServiceRequest.MATERIALS_HANDYMAN and quotation.customer_materials.exists():
        return "The handyman provides the materials, but this quotation lists items for the customer to supply."
    return ''


def confirm_materials_provider(admin, quotation, provider):
    """The administrator confirms, or corrects, who provides the materials while the quotation is held.
    A correction is told to the customer and the handyman. A quotation that no longer matches the answer goes
    back to the handyman at once. Returns True when the answer changed."""
    _check_admin_decision(admin, quotation)
    if provider not in dict(ServiceRequest.MATERIALS_CHOICES):
        raise ValidationError("Choose who provides the materials.")
    sr = quotation.request
    changed = sr.materials_provider != provider
    sr.materials_provider = provider
    sr.materials_confirmed_by, sr.materials_confirmed_at = admin, timezone.now()
    with transaction.atomic():
        _check_admin_decision(admin, Quotation.objects.select_for_update().get(pk=quotation.pk))
        sr.save(update_fields=['materials_provider', 'materials_confirmed_by', 'materials_confirmed_at', 'updated_at'])
        mismatch = materials_mismatch(quotation)
        if mismatch:
            return_held(admin, quotation, f"{mismatch} Correct it and send it again.")
        if changed:
            text = (f"The administrator confirmed who provides the materials for {sr.reference}: "
                    + ("the customer provides them." if provider == ServiceRequest.MATERIALS_CUSTOMER
                       else "the handyman buys them and the customer repays the cost."))
            notify_user(sr.customer, 'quotation', f"Materials for {sr.reference}", text,
                        url=reverse('customer_portal:request_submitted', args=[sr.pk]))
            notify_user(quotation.handyman, 'quotation', f"Materials for {sr.reference}", text,
                        url=reverse('payments:handyman_quotation_detail', args=[quotation.pk]))
    return changed


def approve_held(admin, quotation):
    """Approve a held quotation and send it to the customer."""
    from jobs.models import Job

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update().get(
            pk=quotation.pk
        )

        _check_admin_decision(admin, quotation)

        if quotation.is_service:
            if needs_provider_confirmation(quotation.request):
                raise ValidationError("Confirm who provides the materials first.")
            mismatch = materials_mismatch(quotation)
            if mismatch:
                raise ValidationError(f"{mismatch} Return it to the handyman to correct.")

        if quotation.is_extra and quotation.on_site:
            job = Job.objects.select_for_update().filter(
                service_request=quotation.request,
                handyman=quotation.handyman,
                status=Job.ON_HOLD,
                waiting_on='quotation_review',
            ).first()

            if job is None:
                raise ValidationError(
                    "No matching job is awaiting quotation review."
                )

            job.waiting_on = 'customer_decision'
            job.save(update_fields=['waiting_on'])

        quotation.checked_by = admin
        quotation.checked_at = timezone.now()
        quotation.send()

    notify_customer_sent(quotation)

    if quotation.handyman:
        ref = quotation.request.reference

        if quotation.is_extra and quotation.on_site:
            url = material_request_url(
                getattr(quotation.extra_for, 'purchase_request', None)
            )
        else:
            url = reverse(
                'payments:handyman_quotation_detail',
                args=[quotation.pk],
            )

        notify_user(
            quotation.handyman,
            'quotation',
            f"Quotation approved and sent for {ref}",
            f"The administrator checked your quotation for {ref} "
            "and sent it to the customer.",
            url=url,
        )

    return quotation


def return_held(admin, quotation, note):
    """Return a held quotation to the handyman for correction."""
    from jobs.models import Job

    if not (note or '').strip():
        raise ValidationError("Say what the handyman should change.")

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update().get(
            pk=quotation.pk
        )

        _check_admin_decision(admin, quotation)

        if quotation.is_extra and quotation.on_site:
            job = Job.objects.select_for_update().filter(
                service_request=quotation.request,
                handyman=quotation.handyman,
                status=Job.ON_HOLD,
                waiting_on='quotation_review',
            ).first()

            if job is None:
                raise ValidationError(
                    "No matching job is awaiting quotation review."
                )

            job.waiting_on = 'quotation_correction'
            job.save(update_fields=['waiting_on'])

        quotation.status = Quotation.RETURNED
        quotation.admin_note = note.strip()
        quotation.checked_by = admin
        quotation.checked_at = timezone.now()

        quotation.save(update_fields=[
            'status',
            'admin_note',
            'checked_by',
            'checked_at',
        ])

    if quotation.handyman:
        ref = quotation.request.reference

        if quotation.is_extra and quotation.on_site:
            url = material_request_url(
                getattr(quotation.extra_for, 'purchase_request', None)
            )
        else:
            url = reverse(
                'payments:handyman_quotation_detail',
                args=[quotation.pk],
            )

        notify_user(
            quotation.handyman,
            'quotation',
            f"Quotation returned for {ref}",
            f"The administrator returned your quotation for {ref}: "
            f"{quotation.admin_note}",
            url=url,
        )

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


def customer_materials_for_form(quotation):
    """The items the customer supplies, as rows for the handyman form."""
    return [{'description': m.description, 'quantity': m.quantity} for m in quotation.customer_materials.all()]


# ------------------------------------------------------------- declined or expired
def _reopen_request(quotation):
    """After a decline or expiry: release the handyman, so the customer can choose another one. Nothing is
    deleted: the quotation, its lines and its material record stay as history. When work, a booking or money
    depends on this handyman, nobody is released and the administrators are told. Returns True when reopened."""
    from bookings.services import release_blocker, release_handyman
    handyman, sr = quotation.handyman, quotation.request
    if handyman is None or sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        return False
    if not sr.handyman_responses.filter(handyman=handyman, status=ServiceRequestAssignment.STATUS_ACCEPTED).exists():
        return False
    blocker = release_blocker(sr, handyman)
    if blocker:
        notify_admins('quotation', f"Action needed for {sr.reference}",
                      f"Quotation {quotation.number} was {quotation.get_status_display().lower()}, but the handyman "
                      f"was not released because {blocker}. Decide how the request continues.",
                      url=reverse('bookings:admin_request_detail', args=[sr.pk]))
        return False
    return release_handyman(sr, handyman)


def decline_service_quotation(customer, quotation):
    """The customer declines a Service Quotation: the request reopens for another handyman (spec 11.5)."""
    if not quotation.is_service:
        raise ValidationError("Only a Service Quotation can be declined here.")
    with transaction.atomic():
        quotation.decline(customer)
        if _reopen_request(quotation):
            sr = quotation.request
            notify_admins('quotation', f"Quotation declined for {sr.reference}",
                          f"The customer declined quotation {quotation.number} and can now choose another handyman.",
                          url=reverse('bookings:admin_request_detail', args=[sr.pk]))
    return quotation


def expire_quotation(quotation, today=None):
    """Expire one sent Service Quotation that is past its validity date, then do the same as a decline. Safe to
    call twice: the second call, or one after the customer answered, changes nothing and returns False."""
    today = today or timezone.localdate()
    with transaction.atomic():
        expired = Quotation.objects.filter(pk=quotation.pk, quotation_type=Quotation.SERVICE, status=Quotation.SENT,
                                           valid_until__lt=today).update(status=Quotation.EXPIRED)
        if not expired:
            return False
        quotation.refresh_from_db()
        reopened = _reopen_request(quotation)
        sr, ref = quotation.request, quotation.request.reference
        until = f"{quotation.valid_until:%d/%m/%Y}"
        notify_user(sr.customer, 'quotation', f"Quotation expired for {ref}",
                    f"Quotation {quotation.number} was valid until {until}."
                    + (" You can choose another handyman for the same request." if reopened else ""),
                    url=reverse('customer_portal:request_submitted', args=[sr.pk]))
        notify_user(quotation.handyman, 'quotation', f"Quotation expired for {ref}",
                    f"The customer did not answer your quotation for {ref} by {until}. No further action is needed.",
                    url=reverse('payments:handyman_quotation_detail', args=[quotation.pk]))
        notify_admins('quotation', f"Quotation expired for {ref}",
                      f"The customer did not answer quotation {quotation.number} by {until}.",
                      url=reverse('payments:quotation_detail_admin', args=[quotation.pk]))
    return True


def expire_quotations(today=None):
    """Expire every unanswered Service Quotation past its validity date. Returns the ones expired now."""
    today = today or timezone.localdate()
    due = (Quotation.objects.filter(quotation_type=Quotation.SERVICE, status=Quotation.SENT, valid_until__lt=today)
           .exclude(request__status__in=[ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED])
           .select_related('request', 'request__customer', 'labour_estimate__handyman').order_by('pk'))
    return [q for q in due if expire_quotation(q, today)]


def reopen_stuck_requests():
    """Requests whose Service Quotation ended without releasing the handyman (an older decline, or something
    depended on them at the time): reopen them once nothing does."""
    live = Quotation.objects.filter(request=OuterRef('request'), quotation_type=Quotation.SERVICE, status__in=LIVE)
    declined = (Quotation.objects.filter(~Exists(live), quotation_type=Quotation.SERVICE,
                                         status__in=[Quotation.DECLINED, Quotation.EXPIRED],
                                         request__status=ServiceRequest.STATUS_ASSIGNED)
                .select_related('request', 'labour_estimate__handyman').order_by('pk'))
    from bookings.services import release_blocker
    # A blocked one was already reported when it was declined: do not report it again every day
    return [q.request for q in declined
            if not release_blocker(q.request, q.handyman) and _reopen_request(q)]


# ------------------------------------------------------------- materials the customer supplies
def photo_issue(quotation):
    """Why the customer cannot add a photo of their materials now, or '' when they can."""
    if quotation.status != Quotation.ACCEPTED:
        return "Approve the quotation first, then add the photos."
    if quotation.request.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        return "This request is closed."
    return ""


def save_material_photo(customer, item, photo):
    """The customer adds, or replaces, the photo of one item they supply. The handyman is told once every item
    has a photo."""
    quotation = item.quotation
    if quotation.request.customer_id != customer.pk:
        raise ValidationError("Only the customer who made the request can add photos.")
    issue = photo_issue(quotation)
    if issue:
        raise ValidationError(issue)
    if not photo:
        raise ValidationError("Choose a photo.")
    error, extension = check_photo(photo)
    if error:
        raise ValidationError(error)
    old, storage = item.photo.name, item.photo.storage
    photo.name = uuid.uuid4().hex + extension            # never trust the uploaded name
    with transaction.atomic():
        item.photo, item.photo_at = photo, timezone.now()
        item.save(update_fields=['photo', 'photo_at'])
        if old:
            transaction.on_commit(lambda: storage.delete(old))
        elif not quotation.customer_materials.filter(photo='').exists():
            ref = quotation.request.reference
            notify_user(quotation.handyman, 'quotation', f"Customer's materials ready for {ref}",
                        f"The customer added a photo of every item they supply for {ref}. Check them before the job.",
                        url=reverse('payments:handyman_quotation_detail', args=[quotation.pk]))
    return item


# ------------------------------------------------------------- higher material cost
WAITING = [Quotation.SENT, Quotation.REVISION_REQUESTED]


def approved_materials(service):
    """Return the total approved material budget."""
    latest = service.extra_costs.filter(
        status=Quotation.ACCEPTED,
    ).exclude(
        supply_decision='self_supply',
    ).order_by('-pk').first()

    if latest is not None:
        return latest.materials_amount

    return service.materials_amount

def waiting_higher_cost(service):
    """The higher material cost waiting for the customer (sent, or changes asked), or None."""
    return service.extra_costs.filter(status__in=WAITING).order_by('-created_at').first()


def latest_higher_cost(service):
    """The newest higher material cost of a Service Quotation (any status except replaced), or None."""
    return service.extra_costs.exclude(status=Quotation.REPLACED).order_by('-created_at').first()


def higher_cost_issue(handyman, purchase):
    """Return why an additional material quotation cannot be sent."""
    from jobs.models import Job

    service = purchase.quotation

    if purchase.handyman_id != getattr(handyman, 'pk', None):
        return "Only the handyman buying the materials can do this."

    if service is None or not service.is_service or service.status != Quotation.ACCEPTED:
        return "This is only for a Service Quotation the customer approved."

    if getattr(service, 'final_material', None) is not None:
        return "The final material quotation has already been sent."

    jobs = Job.objects.filter(
        service_request=service.request,
        handyman=handyman,
    )

    if jobs.filter(status=Job.ON_HOLD).exists():
        return "Resolve the existing material request before submitting another one."

    on_site = jobs.filter(status=Job.IN_PROGRESS).exists()
    if on_site and not service.is_paid:
        return (
            "The original service quotation must be paid "
            "in full before requesting additional materials."
        )
    
    if not on_site and jobs.filter(
        status__in=[Job.COMPLETED, Job.CANCELLED],
    ).exists():
        return "Additional materials cannot be requested after work has ended."

    if not on_site:
        if service.materials_amount <= 0:
            return "This quotation has no materials."

        if purchase.receipts.exists():
            return "You already uploaded receipts. A higher cost must be sent before buying anything."

    pending = service.extra_costs.filter(
        status__in=[
            Quotation.DRAFT,
            Quotation.SENT,
            Quotation.REVISION_REQUESTED,
            Quotation.REVISED,
            Quotation.HELD,
            Quotation.RETURNED,
        ]
    ).exists()

    if pending:
        return "An additional material quotation is already waiting for a decision."

    for extra in service.extra_costs.filter(status=Quotation.ACCEPTED):
        if extra.supply_decision == 'self_supply':
            continue

        if not on_site:
            return "The customer already approved a higher cost."

        if not extra.is_paid:
            return "The previous additional material payment is still pending."

    return ""


def send_higher_cost(handyman, purchase, *, materials, reason,
                     previous=None, report='', photos=None):
    """Submit or revise an additional material quotation."""
    from jobs.models import Job, validate_file_size
    from .models import AdditionalMaterialEvidence
    from django.core.validators import FileExtensionValidator
    from django.forms import ImageField

    if purchase.handyman_id != handyman.pk:
        raise ValidationError(
            "Only the handyman buying the materials can do this."
        )

    reason = (reason or '').strip()
    report = (report or '').strip()
    photos = list(photos or [])

    if not reason:
        raise ValidationError("Explain why the materials cost more.")

    lines = clean_materials(materials)

    if not lines:
        raise ValidationError("Add the materials with their new prices.")

    with transaction.atomic():
        service = Quotation.objects.select_for_update().get(
            pk=purchase.quotation_id
        )
        if service.request.status == ServiceRequest.STATUS_CANCELLED:
            raise ValidationError("This request has been cancelled.")

        if service.status != Quotation.ACCEPTED:
            raise ValidationError(
                "The original Service Quotation must be accepted."
            )

        if getattr(service, 'final_material', None) is not None:
            raise ValidationError(
                "The final material quotation has already been sent."
            )

        if previous is not None:
            previous = Quotation.objects.select_for_update().get(
                pk=previous.pk
            )

            if (
                not previous.is_extra
                or previous.extra_for_id != service.pk
                or previous.handyman != handyman
            ):
                raise ValidationError(
                    "This additional quotation does not belong to you."
                )

            on_site = previous.on_site

            expected_status = (
                Quotation.RETURNED
                if on_site
                else Quotation.REVISION_REQUESTED
            )

            if previous.status != expected_status:
                raise ValidationError(
                    "This quotation cannot currently be revised."
                )

        else:
            issue = higher_cost_issue(handyman, purchase)

            if issue:
                raise ValidationError(issue)

            on_site = Job.objects.filter(
                service_request=service.request,
                handyman=handyman,
                status=Job.IN_PROGRESS,
            ).exists()

        job = None

        if on_site:
            jobs = Job.objects.select_for_update().filter(
                service_request=service.request,
                handyman=handyman,
            )

            if previous is not None:
                job = jobs.filter(
                    status=Job.ON_HOLD,
                    waiting_on='quotation_correction',
                ).first()
            else:
                job = jobs.filter(
                    status=Job.IN_PROGRESS,
                ).first()

            if job is None:
                raise ValidationError(
                    "No matching job is available for this quotation."
                )

            if not report:
                raise ValidationError(
                    "Provide a short report explaining why "
                    "additional materials are required."
                )

            if not photos and previous is None:
                raise ValidationError(
                    "Upload photographic evidence of the "
                    "additional materials required."
                )

            validate_extension = FileExtensionValidator(
                allowed_extensions=['jpg', 'jpeg', 'png']
            )

            for photo in photos:
                validate_file_size(photo)
                validate_extension(photo)
                ImageField().clean(photo)
                photo.seek(0)

        base = approved_materials(service)

        quoted_total = sum(
            (m['total'] for m in lines),
            Decimal('0'),
        )

        new_total = (
            base + quoted_total
            if on_site
            else quoted_total
        )

        if new_total <= base:
            raise ValidationError(
                f"The new total (MUR {new_total:,.2f}) "
                f"is not higher than the approved MUR {base:,.2f}."
            )

        if previous is not None:
            previous.status = Quotation.REPLACED
            previous.save(update_fields=['status'])

        extra = Quotation(
            request=service.request,
            quotation_type=Quotation.EXTRA,
            extra_for=service,
            labour_estimate=service.labour_estimate,
            created_by=handyman,
            work_description=reason,
            handyman_note=reason,
            materials_amount=new_total,
            total_amount=new_total - base,
            previous=previous,
            on_site=on_site,
            on_site_report=report if on_site else '',
            revision_number=(
                previous.revision_number + 1
                if previous else 1
            ),
        )

        extra.full_clean()
        extra.save()

        QuotationLine.objects.bulk_create([
            QuotationLine(
                quotation=extra,
                line_type=QuotationLine.MATERIAL,
                position=n,
                description=m['description'],
                quantity=m['quantity'],
                unit_price=m['unit_price'],
                total=m['total'],
            )
            for n, m in enumerate(lines, start=1)
        ])

        if on_site:
            if previous is not None:
                for evidence in previous.on_site_evidence.filter(
                    uploaded_by=handyman
                ):
                    AdditionalMaterialEvidence.objects.create(
                        quotation=extra,
                        image=evidence.image.name,
                        uploaded_by=handyman,
                    )

            for photo in photos:
                AdditionalMaterialEvidence.objects.create(
                    quotation=extra,
                    image=photo,
                    uploaded_by=handyman,
                )

            if not extra.on_site_evidence.exists():
                raise ValidationError(
                    "Photographic evidence is required."
                )

            reasons = check_quotation(
                extra,
                report,
                ' '.join(m['description'] for m in lines),
            )

            if reasons:
                extra.status = Quotation.HELD
                extra.hold_reasons = '\n'.join(reasons)
                extra.save(update_fields=[
                    'status',
                    'hold_reasons',
                ])
            else:
                extra.send()

            job.status = Job.ON_HOLD
            job.hold_reason = report
            job.waiting_on = (
                'quotation_review'
                if extra.status == Quotation.HELD
                else 'customer_decision'
            )

            job.save(update_fields=[
                'status',
                'hold_reason',
                'waiting_on',
            ])

        else:
            extra.send()

    ref = service.request.reference

    if on_site:
        _after_check(extra)
    else:
        notify_user(
            service.request.customer,
            'quotation',
            f"Higher material cost for {ref}",
            f"Your handyman checked the prices before buying: "
            f"the materials for {ref} now cost "
            f"MUR {new_total:,.2f} instead of MUR {base:,.2f} "
            f"(MUR {extra.total_amount:,.2f} more). "
            "Approve it, ask for changes or decline. "
            "Declining cancels the request.",
            url=reverse(
                'payments:quotation_detail',
                args=[extra.pk],
            ),
        )

    return extra


def withdraw_higher_cost(handyman, extra):
    """The handyman takes back a higher cost (e.g. after the customer asked for changes, the original price
    works). Receipts can be uploaded again at the approved amount."""
    if not extra.is_extra or extra.handyman != handyman:
        raise ValidationError("Only the handyman who sent this higher cost can withdraw it.")
    if extra.on_site:
        raise ValidationError(
            'An on-site additional material quotation cannot be withdrawn. '
            'The administrator must resolve the material hold.'
        )
    if extra.status not in WAITING:
        raise ValidationError("Only a higher cost waiting for the customer can be withdrawn.")
    extra.status = Quotation.CANCELLED
    extra.save(update_fields=['status'])
    ref = extra.request.reference
    notify_user(extra.request.customer, 'quotation', f"Higher material cost withdrawn for {ref}",
                f"Your handyman withdrew the higher material cost for {ref}. The materials stay at "
                f"MUR {extra.extra_for.materials_amount:,.2f}, as in your quotation.",
                url=reverse('payments:quotation_detail', args=[extra.extra_for_id]))


def answer_higher_cost(customer, extra, answer, note='', photos=None):
    """The customer approves ('accept'), asks for changes ('revision') or declines ('decline').
    Approving issues an invoice for the difference. Declining cancels the request when nothing is paid yet;
    a job that is already paid stays open."""
    if not extra.is_extra:
        raise ValidationError("This is not a higher material cost.")
    if extra.on_site:
        return answer_on_site_extra(
            customer,
            extra,
            answer,
            note=note,
            photos=photos,
        )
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

def answer_on_site_extra(customer, extra, answer, note='', photos=None):
    from jobs.models import Job

    with transaction.atomic():
        extra = Quotation.objects.select_for_update().get(pk=extra.pk)

        if not extra.on_site or not extra.is_extra:
            raise ValidationError("This is not an on-site quotation.")

        if extra.request.customer_id != customer.pk:
            raise ValidationError("Only the customer can answer this quotation.")

        if extra.status != Quotation.SENT:
            raise ValidationError("This quotation is no longer awaiting a decision.")

        service = extra.extra_for
        ref = extra.request.reference

        job = Job.objects.select_for_update().filter(
            service_request=extra.request,
            handyman=extra.handyman,
            status=Job.ON_HOLD,
            waiting_on='customer_decision',
        ).first()

        if job is None:
            raise ValidationError("No matching job is awaiting this decision.")

        if answer == 'accept':
            extra.accept(customer)
            extra.supply_decision = 'pay'
            extra.save(update_fields=['supply_decision'])

            invoice = auto_invoice.issue_additional_if_ready(extra)

            if invoice is None:
                raise ValidationError("The additional invoice could not be issued.")

            purchase = getattr(service, 'purchase_request', None)

            if purchase is not None:
                additional_items = '\n'.join(
                    f"{l.quantity.normalize():f} x {l.description} @ MUR {l.unit_price}"
                    for l in extra.lines.all()
                )

                purchase.estimated_cost = extra.materials_amount
                purchase.items = '\n'.join(
                    item for item in [
                        purchase.items,
                        additional_items,
                    ] if item
                )

                purchase.save(
                    update_fields=['estimated_cost', 'items']
                )

            job.waiting_on = 'additional_payment'
            job.save(update_fields=['waiting_on'])

            message = (
                f"The customer approved the additional materials for {ref}. "
                "Wait until the administrator confirms payment before buying."
            )

        elif answer == 'self_supply':
            from .models import AdditionalMaterialEvidence
            from jobs.models import validate_file_size
            from django.core.validators import FileExtensionValidator
            from django.forms import ImageField

            photos = list(photos or [])

            if not photos:
                raise ValidationError(
                    "Upload photographic proof of the materials you will supply."
                )

            validate_extension = FileExtensionValidator(
                allowed_extensions=['jpg', 'jpeg', 'png']
            )

            for photo in photos:
                validate_file_size(photo)
                validate_extension(photo)
                ImageField().clean(photo)

                AdditionalMaterialEvidence.objects.create(
                    quotation=extra,
                    image=photo,
                    uploaded_by=customer,
                )

            extra.accept(customer)
            extra.supply_decision = 'self_supply'
            extra.save(update_fields=['supply_decision'])

            job.waiting_on = 'material_confirmation'
            job.save(update_fields=['waiting_on'])

            message = (
                f"The customer will supply the additional materials for {ref}. "
                "Check the supplied materials before resuming work."
            )

        elif answer == 'decline':
            extra.decline(customer)
            extra.supply_decision = 'decline'
            extra.save(update_fields=['supply_decision'])

            job.waiting_on = 'admin_decision'
            job.save(update_fields=['waiting_on'])

            message = (
                f"The customer declined the additional materials for {ref}. "
                "Wait for the administrator to decide how work should continue."
            )

            notify_admins(
                'service_request',
                f"Additional materials declined for {ref}",
                message,
                url=reverse(
                    'bookings:admin_request_detail',
                    args=[extra.request_id],
                ),
            )

        else:
            raise ValidationError("Unknown on-site decision.")

        if extra.handyman:
            notify_user(
                extra.handyman,
                'quotation',
                f"Additional material decision for {ref}",
                message,
                url=material_request_url(
                    getattr(service, 'purchase_request', None)
                ),
            )

    return extra

def confirm_customer_materials(handyman, extra):
    from jobs.models import Job

    with transaction.atomic():
        extra = Quotation.objects.select_for_update().get(pk=extra.pk)

        if extra.handyman != handyman:
            raise ValidationError(
                "You cannot confirm materials for this quotation."
            )

        if (
            not extra.is_extra
            or not extra.on_site
            or extra.status != Quotation.ACCEPTED
            or extra.supply_decision != 'self_supply'
        ):
            raise ValidationError(
                "This quotation is not awaiting material confirmation."
            )

        job = Job.objects.select_for_update().filter(
            service_request=extra.request,
            handyman=handyman,
            status=Job.ON_HOLD,
            waiting_on='material_confirmation',
        ).first()

        if job is None:
            raise ValidationError(
                "No job is awaiting confirmation of these materials."
            )

        latest = Quotation.objects.filter(
            request=extra.request,
            quotation_type=Quotation.EXTRA,
            on_site=True,
        ).exclude(
            status=Quotation.REPLACED,
        ).order_by('-pk').first()

        if latest is None or latest.pk != extra.pk:
            raise ValidationError(
                "This is not the current additional material quotation."
            )

        if not extra.on_site_evidence.filter(
            uploaded_by=extra.request.customer,
        ).exists():
            raise ValidationError(
                "The customer must provide photographic evidence."
            )

        job.status = Job.IN_PROGRESS
        from django.utils import timezone
        extra.materials_confirmed_at = timezone.now()
        extra.save(update_fields=['materials_confirmed_at'])
        job.hold_reason = ''
        job.waiting_on = ''

        job.save(update_fields=[
            'status',
            'hold_reason',
            'waiting_on',
        ])

        notify_user(
            extra.request.customer,
            'quotation',
            'Supplied materials confirmed',
            'Your handyman has confirmed that the supplied '
            'materials are suitable. Work can now resume.',
            url=reverse(
                'payments:quotation_detail',
                args=[extra.pk],
            ),
        )

    return job

def resolve_declined_materials(admin, job, note):
    from jobs.models import Job

    if getattr(admin, 'role', None) != 'admin' and not admin.is_superuser:
        raise ValidationError(
            "Only an administrator can resolve this hold."
        )

    note = (note or '').strip()

    if not note:
        raise ValidationError(
            "Enter instructions explaining how the remaining work should proceed."
        )

    with transaction.atomic():
        job = Job.objects.select_for_update().get(pk=job.pk)

        if (
            job.status != Job.ON_HOLD
            or job.waiting_on != 'admin_decision'
        ):
            raise ValidationError(
                "This job is not awaiting an administrator decision."
            )

        extra = Quotation.objects.select_for_update().filter(
            request=job.service_request,
            quotation_type=Quotation.EXTRA,
            on_site=True,
        ).exclude(
            status=Quotation.REPLACED,
        ).order_by('-pk').first()

        if extra is None or extra.handyman != job.handyman:
            raise ValidationError(
                "No matching additional material quotation was found."
            )

        declined = (
            extra.status == Quotation.DECLINED
            and extra.supply_decision == 'decline'
        )

        cancelled = extra.status == Quotation.CANCELLED

        if not (declined or cancelled):
            raise ValidationError(
                "Only declined or cancelled additional material "
                "quotations can be resolved here."
            )

        if extra.hold_resolved_at:
            raise ValidationError(
                "This material hold has already been resolved."
            )

        if Invoice.objects.filter(
            material_quotation=extra,
            invoice_type=Invoice.ADDITIONAL,
            status__in=[Invoice.ISSUED, Invoice.PAID],
        ).exists():
            raise ValidationError(
                "An active additional material invoice still exists."
            )

        if cancelled:
            service = extra.extra_for

            purchase = MaterialPurchaseRequest.objects.select_for_update().filter(
                quotation=service,
                handyman=job.handyman,
            ).first()

            if purchase is not None:
                material_lines = list(
                    service.lines.filter(line_type='material')
                )

                accepted_extras = service.extra_costs.filter(
                    status=Quotation.ACCEPTED,
                ).exclude(
                    supply_decision='self_supply',
                ).order_by('pk')

                for approved_extra in accepted_extras:
                    if approved_extra.on_site:
                        material_lines.extend(
                            approved_extra.lines.all()
                        )
                    else:
                        material_lines = list(
                            approved_extra.lines.all()
                        )

                purchase.items = '\n'.join(
                    f"{line.quantity.normalize():f} x "
                    f"{line.description} @ MUR {line.unit_price}"
                    for line in material_lines
                )

                purchase.estimated_cost = approved_materials(service)

                purchase.save(update_fields=[
                    'items',
                    'estimated_cost',
                ])

        from django.utils import timezone

        extra.admin_note = note
        extra.hold_resolved_at = timezone.now()
        extra.hold_resolved_by = admin

        extra.save(update_fields=[
            'admin_note',
            'hold_resolved_at',
            'hold_resolved_by',
        ])

        job.status = Job.IN_PROGRESS
        job.hold_reason = ''
        job.waiting_on = ''

        job.save(update_fields=[
            'status',
            'hold_reason',
            'waiting_on',
        ])

        notify_user(
            job.handyman,
            'quotation',
            'Administrator authorised work to resume',
            note,
            url=material_request_url(
                getattr(extra.extra_for, 'purchase_request', None)
            ),
        )

        notify_user(
            job.customer,
            'quotation',
            'Additional material decision resolved',
            note,
            url=reverse(
                'payments:quotation_detail',
                args=[extra.pk],
            ),
        )

    return job

def _cancel_request(service):
    """The customer declined a higher cost before paying anything: the request, its Service Quotation and its
    unpaid invoices are cancelled."""
    service.status = Quotation.CANCELLED
    service.save(update_fields=['status'])
    service_request = service.request
    cancel_unpaid_invoices(service_request)
    service_request.status, service_request.cancelled_by = 'cancelled', service_request.customer
    service_request.cancel_reason = 'The customer declined the higher material cost.'
    service_request.save(update_fields=['status', 'cancelled_by', 'cancel_reason', 'updated_at'])
    from bookings.cancellation import close_handyman_side       # local import avoids a circular import
    close_handyman_side(service_request, service_request.customer, service_request.cancel_reason)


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
    from jobs.models import Job

    if Job.objects.filter(
        service_request=purchase.request,
        handyman=handyman,
        status__in=[Job.IN_PROGRESS, Job.ON_HOLD],
    ).exists():
        raise ValidationError(
            "Finish the work before finalising the material receipts."
        )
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
    """Return why the final material quotation cannot be sent,
    or an empty string when it is ready."""

    from jobs.models import Job
    from .completion import confirmation_blocker

    jobs = Job.objects.filter(
        service_request=purchase.request,
        handyman_id=purchase.handyman_id,
    )

    if jobs.filter(
        status__in=[
            Job.ASSIGNED,
            Job.IN_PROGRESS,
            Job.ON_HOLD,
        ],
    ).exists():
        return "The handyman has not completed the work."

    job = jobs.filter(status=Job.COMPLETED).order_by(
        '-completed_at', '-pk'
    ).first()

    if (
        purchase.quotation is not None
        and purchase.quotation.quotation_type == Quotation.SERVICE
        and job is None
    ):
        return "The handyman has not completed the work."

    if job is not None:
        blocker = confirmation_blocker(job)
        if blocker:
            return blocker

    if purchase.request.invoices.filter(
        invoice_type__in=[
            Invoice.JOB,
            Invoice.ADDITIONAL,
        ],
        status=Invoice.ISSUED,
    ).exists():
        return "An outstanding payment must be confirmed first."

    if purchase.quotation is not None:
        if purchase.quotation.extra_costs.filter(
            status__in=[
                Quotation.DRAFT,
                Quotation.SENT,
                Quotation.REVISION_REQUESTED,
                Quotation.REVISED,
                Quotation.HELD,
                Quotation.RETURNED,
            ],
        ).exists():
            return "An additional material quotation is awaiting resolution."

    if not purchase.receipts_done_at:
        return "The handyman has not finished uploading the receipts."

    receipts = list(purchase.receipts.all())

    if any(
        r.status == MaterialReceipt.SUBMITTED
        for r in receipts
    ):
        return "Some receipts are waiting for review."

    if purchase.replacements_needed:
        return "A rejected receipt is waiting for its replacement."

    if purchase.no_materials_purchased:
        if receipts:
            return "The no-purchase declaration conflicts with uploaded receipts."

        return ""

    if not any(
        r.status == MaterialReceipt.APPROVED
        for r in receipts
    ):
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
    reviewer = (
        max(approved, key=lambda r: r.reviewed_at).reviewed_by
        or service.created_by
    ) if approved else service.created_by
    ref = service.request.reference
    with transaction.atomic():
        # total_amount: what the customer pays; materials_amount: what the receipts came to
        final = Quotation(request=service.request, quotation_type=Quotation.FINAL, based_on=service,
                          labour_estimate=service.labour_estimate, created_by=reviewer, total_amount=total,
                          materials_amount=actual,
                          work_description=(
                            f"No material expenditure declared for {ref}."
                            if purchase.no_materials_purchased
                            else f"Actual material cost for {ref}, from the approved receipts."
                        ))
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
    if final.materials_amount == 0:
        message = (
            f"No material expenditure was recorded for {ref}. "
            "The final material cost is MUR 0.00."
        )
    elif final.materials_amount > final.total_amount:
        message = (f"Your handyman bought the materials for {ref}. The receipts came to MUR {final.materials_amount:,.2f}, "
                   f"more than the MUR {agreed:,.2f} you approved, so you pay only MUR {final.total_amount:,.2f}.")
    else:
        same = final.total_amount == agreed
        message = (f"Your handyman bought the materials for {ref}. The actual cost is MUR {final.total_amount:,.2f}"
                   + (", the same as approved." if same else f" (you approved MUR {agreed:,.2f})."))
    if auto_invoice.paid_job_invoice(final.request) is not None:
        unused = agreed - final.total_amount
        message += (f" You already paid for the materials, so the unused MUR {unused:,.2f} is due to be refunded to you."
                    if unused > 0 else " This is what you already paid for the materials.")
    else:
        message += " It will be included on your invoice."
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
    if quotation.is_extra and quotation.on_site:
        notify_user(
            quotation.request.customer,
            'quotation',
            'Additional materials required',
            'Your handyman has requested additional materials during work. '
            'Review the report and photos, then approve and pay, '
            'supply the materials yourself, or decline.',
            url=reverse(
                'payments:quotation_detail',
                args=[quotation.pk],
            ),
        )
        return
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
