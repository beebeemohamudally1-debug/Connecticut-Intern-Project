"""A handyman asks for a new skill; an administrator approves or rejects it. Every rule is here.

The request is a bookings.HandymanProfileRequest (request_type = skill). It has no columns for the category of a
skill that is not in the catalogue yet, or for the certificate, so those two go on their own lines at the end of
the reason (see _tail and details). The certificate itself is a ProviderDocument: only administrators can open it.
"""
import os
import re
import uuid

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from bookings.models import HandymanProfileRequest as Request
from notifications.services import notify_admins, notify_user
from services.models import ServiceCategory, Skill

from . import validators
from .models import HandymanProfile, ProviderDocument

MAX_NOTE = 1000
CERTIFICATE_ERROR = 'Attach a JPG, PNG or PDF file of 5 MB or less.'
_TAIL = re.compile(r'\n\n(?:Suggested category: (?P<category>[^\n]+))?\n?(?:Certificate: [^\n]* \[document (?P<document>\d+)\])?\Z')


def pending_requests(handyman):
    return Request.objects.filter(handyman=handyman, request_type=Request.TYPE_SKILL, status=Request.STATUS_PENDING)


def skill_of(request):
    """The skill a request is about: the new name for add and modify, the current one for remove."""
    return request.requested_value or request.current_value


def details(request):
    """{'reason', 'category', 'document'}: the handyman's own words, and what was added after them."""
    found = _TAIL.search(request.reason)
    if not found or not (found['category'] or found['document']):
        return {'reason': request.reason, 'category': '', 'document': None}
    document = ProviderDocument.objects.filter(
        pk=found['document'] or 0, profile__user=request.handyman_id, kind=ProviderDocument.KIND_CERTIFICATE).first()
    return {'reason': request.reason[:found.start()], 'category': found['category'] or '', 'document': document}


def _tail(category, document):
    lines = []
    if category:
        lines.append(f'Suggested category: {category}')
    if document:
        lines.append(f'Certificate: {document.original_name} [document {document.pk}]')
    return '\n\n' + '\n'.join(lines) if lines else ''


def certificate_extension(upload):
    """'.jpg', '.png' or '.pdf' from the content of the file, never from its name."""
    if upload.size > 5 * 1024 * 1024:
        raise ValidationError(CERTIFICATE_ERROR)
    upload.seek(0)
    start = upload.read(5)
    upload.seek(0)
    if start == b'%PDF-':
        return '.pdf'
    message, extension = validators.check_image(upload)
    if message:
        raise ValidationError(CERTIFICATE_ERROR)
    return extension


def send(handyman, skill, reason, category='', certificate=None):
    """Save a request to add a skill and tell the administrators. Returns the request."""
    name = ' '.join((skill or '').split())
    if not name:
        raise ValidationError('Choose a skill or add your own.')
    stored = None
    try:
        with transaction.atomic():
            # Locking the profile makes two quick clicks wait for each other, so the checks below see the first one
            profile = HandymanProfile.objects.select_for_update().filter(user=handyman).first()
            if profile is None:
                raise ValidationError('Your handyman profile is not set up yet. Contact the administrator.')
            known = Skill.objects.filter(name__iexact=name).first()
            if known is not None:
                name, category = known.name, ''
                if not known.is_active:
                    raise ValidationError(f'{name} is not offered at the moment. Choose another skill.')
            if profile.skills.filter(name__iexact=name).exists():
                raise ValidationError(f'{name} is already on your profile.')
            if pending_requests(handyman).filter(requested_value__iexact=name).exists():
                raise ValidationError(f'You already asked for {name}. The administrator has not answered yet.')
            document = None
            if certificate is not None:
                original = os.path.basename(certificate.name).replace('[', '(').replace(']', ')')[:120]
                certificate.name = uuid.uuid4().hex + certificate_extension(certificate)
                document = ProviderDocument(profile=profile, kind=ProviderDocument.KIND_CERTIFICATE, file=certificate,
                                            original_name=original)
                document.save()
                stored = document.file
            request = Request(handyman=handyman, request_type=Request.TYPE_SKILL, action=Request.ACTION_ADD,
                              requested_value=name, reason=reason.strip() + _tail(category, document))
            request.full_clean()
            request.save()
            notify_admins('service_request', 'New skill request',
                          f'{handyman.get_full_name() or handyman.username} asked to add the skill {name}.',
                          reverse('accounts_admin:skill_request_detail', args=[request.pk]))
    except Exception:
        if stored:
            stored.storage.delete(stored.name)          # nothing was saved, so this file belongs to nobody
        raise
    return request


def _apply(request, profile, category):
    """Change the handyman's skills as the request asks."""
    def on_profile(name):
        return profile.skills.filter(name__iexact=name).first()

    current = None
    if request.action in (Request.ACTION_MODIFY, Request.ACTION_REMOVE):
        current = on_profile(request.current_value)
        if current is None:
            raise ValidationError(f'{request.current_value} is no longer on this profile, so there is nothing to '
                                  f'{"change" if request.action == Request.ACTION_MODIFY else "remove"}. Reject the request instead.')
    if request.action in (Request.ACTION_ADD, Request.ACTION_MODIFY):
        name = request.requested_value
        if on_profile(name):
            raise ValidationError(f'{name} is already on this profile. Reject the request instead.')
        skill = Skill.objects.filter(name__iexact=name).first()
        if skill is None:
            group = ServiceCategory.objects.filter(name=category, is_active=True).first()
            if group is None:
                raise ValidationError(f'{name} is not in the skill catalogue yet. Choose its category to add it.')
            skill = Skill.objects.create(name=name, category=group)
        elif not skill.is_active:
            raise ValidationError(f'{skill.name} is deactivated in the skill catalogue. Reject the request instead.')
        profile.skills.add(skill)
    if current is not None:
        profile.skills.remove(current)


def withdraw(request_id, handyman):
    """The handyman takes back a request nobody has answered yet. Returns the skill's name. The attached
    certificate stays with his documents."""
    with transaction.atomic():
        request = (Request.objects.select_for_update()
                   .filter(pk=request_id, handyman=handyman, request_type=Request.TYPE_SKILL).first())
        if request is None:
            raise ValidationError('This request was not found.')
        if request.status != Request.STATUS_PENDING:
            raise ValidationError('This request was already answered, so it cannot be withdrawn.')
        request.status, request.reviewed_at = Request.STATUS_WITHDRAWN, timezone.now()
        request.save(update_fields=['status', 'reviewed_at'])
    return skill_of(request)


def decide(request_id, admin, decision, note='', category=''):
    """Approve or reject, once. The handyman is told. Returns the request."""
    note = (note or '').strip()
    if decision not in ('approve', 'reject'):
        raise ValidationError('Choose approve or reject.')
    if len(note) > MAX_NOTE:
        raise ValidationError(f'Keep the note to {MAX_NOTE} characters.')
    if decision == 'reject' and not note:
        raise ValidationError('Give a reason before rejecting. The handyman sees it.')
    with transaction.atomic():
        request = Request.objects.select_for_update().select_related('handyman').get(
            pk=request_id, request_type=Request.TYPE_SKILL)
        if request.status != Request.STATUS_PENDING:
            raise ValidationError('This request has already been answered.')
        if decision == 'approve':
            profile = HandymanProfile.objects.select_for_update().filter(user=request.handyman).first()
            if profile is None:
                raise ValidationError('This handyman has no profile to add the skill to.')
            _apply(request, profile, category)
        request.status = Request.STATUS_APPROVED if decision == 'approve' else Request.STATUS_REJECTED
        request.admin_note, request.reviewed_by, request.reviewed_at = note, admin, timezone.now()
        request.save(update_fields=['status', 'admin_note', 'reviewed_by', 'reviewed_at'])
        answer = request.get_status_display().lower()
        notify_user(request.handyman, 'service_request', f'Skill request {answer}',
                    f'Your request to {request.get_action_display().lower()} {skill_of(request)} was {answer}.'
                    + (f' Administrator note: {note}' if note else ''),
                    reverse('dashboard:handyman_profile') + '?tab=skills')
    return request
