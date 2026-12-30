"""Admin portal - Manage Skills: real data from services.Skill, accounts.HandymanProfile and
bookings.HandymanProfileRequest (request_type = skill).

Approving and rejecting a handyman's skill request is saved (rules: accounts/skill_requests.py).
Administrators can also add, edit, deactivate and reactivate catalogue skills without
removing existing profile assignments.
"""
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from accounts.models import HandymanProfile
from bookings.models import HandymanProfileRequest
from dashboard.permissions import role_required
from services.models import ServiceCategory, Skill

from . import skill_requests as skill_rules
from .admin_skill_forms import SkillForm, pending_skill_references
from .admin_views import _initials, _person_name
from .paging import filter_rows, paginate
from .row_actions import back

REQ = HandymanProfileRequest
# Words used on the pages for the request actions (the model says Add / Modify / Remove)
ACTION_LABEL = {REQ.ACTION_ADD: 'Add', REQ.ACTION_MODIFY: 'Change', REQ.ACTION_REMOVE: 'Remove'}
STATUS_TONE = {REQ.STATUS_PENDING: 'wait', REQ.STATUS_APPROVED: 'on', REQ.STATUS_REJECTED: 'bad',
               REQ.STATUS_WITHDRAWN: 'off'}
PROFILE_TONE = {HandymanProfile.STATUS_ACTIVE: 'on', HandymanProfile.STATUS_PENDING: 'wait',
                HandymanProfile.STATUS_REJECTED: 'bad'}
PROFILE_LABEL = {HandymanProfile.STATUS_ACTIVE: 'Approved', HandymanProfile.STATUS_PENDING: 'Pending',
                 HandymanProfile.STATUS_REJECTED: 'Rejected'}


def _skill_ref(skill):
    return f'SKL-{skill.pk:03d}'


def _request_ref(r):
    return f'SKR-{100 + r.pk}'


def _skill_requests():
    return REQ.objects.filter(request_type=REQ.TYPE_SKILL).select_related('handyman')


def _request_skill(r):
    """The skill a request is about: the new name for Add / Change, the current one for Remove."""
    return r.requested_value or r.current_value


def _categories():
    return list(ServiceCategory.objects.order_by('name').values_list('name', flat=True))


@role_required('admin')
def skills(request):
    """Skills list: totals, search, category / status filters and pages (done on the server)."""
    qs = Skill.objects.select_related('category').annotate(handymen_count=Count('handymen')).order_by('name')
    rows = [{
        'name': s.name,
        'category': s.category.name if s.category else '',
        'handymen': s.handymen_count,
        'updated_at': s.updated_at,
        'active': s.is_active,
        'view_url': reverse('accounts_admin:skill_detail', args=[s.pk]),
        'edit_url': reverse('accounts_admin:skill_edit', args=[s.pk]),
        'status_url': reverse('accounts_admin:skill_availability', args=[s.pk]),
    } for s in qs]
    for r in rows:
        r['status_key'] = 'active' if r['active'] else 'inactive'
        r['category_key'] = r['category'] or '-'          # '-' = the "No category" filter
    pager = paginate(request, filter_rows(request, rows, search=('name', 'category'),
                                          exact={'category': 'category_key', 'status': 'status_key'}), noun='skill')
    for r in pager.rows:
        r['actions'] = [_status_action(r)]              # Deactivate / Reactivate (section 6.12)
    page = {
        'stats': {
            'total': len(rows),
            'active': sum(1 for r in rows if r['active']),
            'inactive': sum(1 for r in rows if not r['active']),
            'pending': _skill_requests().filter(status=REQ.STATUS_PENDING).count(),
        },
        'rows': pager.rows,
        'categories': _categories(),
    }
    return render(request, 'services/admin_skills.html', {'page': page, 'pager': pager, 'any_rows': bool(rows)})


def _status_action(row):
    """Deactivate or Reactivate a skill from its row, with the same warning as on the skill page."""
    name = row['name']
    if not row['active']:
        return {'label': 'Reactivate', 'tone': 'ok', 'url': row['status_url'], 'fields': 'is_active=true',
                'title': f'Reactivate {name}?', 'confirm': 'Reactivate skill',
                'text': 'Handymen will be able to choose it for their profile again.'}
    notes = []
    if row['handymen']:
        one = row['handymen'] == 1
        notes.append(f"{row['handymen']} handyman{'' if one else 'men'} already {'has' if one else 'have'} it and "
                     f"{'keeps' if one else 'keep'} it on their profile.")
    pending = pending_skill_references(name).count()
    if pending:
        notes.append(f"{pending} pending skill request{'' if pending == 1 else 's'} name{'s' if pending == 1 else ''} "
                     'this skill: a request to add it cannot be approved while it is inactive.')
    return {'label': 'Deactivate', 'tone': 'bad', 'url': row['status_url'], 'fields': 'is_active=false',
            'title': f'Deactivate {name}?', 'confirm': 'Deactivate skill', 'notes': notes,
            'text': 'It will no longer be available for new handyman skill selections. You can reactivate it later.'}


@role_required('admin')
def skill_detail(request, pk):
    """One skill: overview, the handymen who have it, Edit and Deactivate / Reactivate."""
    skill = get_object_or_404(Skill.objects.select_related('category'), pk=pk)
    profiles = (skill.handymen.select_related('user', 'user__region')
                .prefetch_related('service_areas').order_by('user__first_name', 'user__last_name'))
    handymen = [{
        'name': _person_name(p.user),
        'initials': _initials(p.user),
        'areas': ', '.join(a.name for a in p.service_areas.all()) or (p.user.region.name if p.user.region else ''),
        'status': PROFILE_LABEL.get(p.status, p.get_status_display()),
        'tone': PROFILE_TONE.get(p.status, 'wait'),
        'url': reverse('accounts_admin:handyman_profile', args=[p.user.pk]),
    } for p in profiles]
    page = {
        'ref': _skill_ref(skill),
        'name': skill.name,
        'category': skill.category.name if skill.category else '',
        'active': skill.is_active,
        'handymen': handymen,
        'pending': pending_skill_references(skill.name).count(),
        'edit_url': reverse('accounts_admin:skill_edit', args=[skill.pk]),
        'status_url': reverse('accounts_admin:skill_availability', args=[skill.pk]),
    }
    pager = paginate(request, handymen, noun=('handyman', 'handymen'), param='handymen_page', anchor='handymen')
    page['handymen'] = pager.rows
    return render(request, 'services/admin_skill_detail.html', {'page': page, 'handymen_pager': pager})


@role_required('admin')
@require_http_methods(['GET', 'POST'])
def skill_form(request, pk=None):
    """Add or edit a skill, retaining profile memberships and showing validation errors."""
    skill = get_object_or_404(Skill.objects.select_related('category'), pk=pk) if pk is not None else None
    # Keep the original title and back link even when a bound ModelForm modifies its instance.
    page = {
        'editing': skill is not None,
        'ref': _skill_ref(skill) if skill else '',
        'name': skill.name if skill else '',
        'taken': list(Skill.objects.exclude(pk=pk).values_list('name', flat=True)),
        'back_url': reverse('accounts_admin:skill_detail', args=[skill.pk]) if skill else reverse('accounts_admin:skills'),
    }
    form = SkillForm(request.POST if request.method == 'POST' else None, instance=skill)
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                saved = form.save()
        except IntegrityError:
            # An exact duplicate may have been created after form validation.
            form.add_error('name', 'The skill could not be saved. Check that its name is unique and try again.')
        else:
            messages.success(request, f'{saved.name} {"updated" if page["editing"] else "added"}.')
            return redirect('accounts_admin:skill_detail', pk=saved.pk)
    return render(request, 'services/admin_skill_form.html', {'page': page, 'form': form})


@role_required('admin')
@require_POST
def skill_availability(request, pk):
    """Set (rather than toggle) availability; existing handyman skills are preserved."""
    skill = get_object_or_404(Skill, pk=pk)
    value = request.POST.get('is_active')
    if value not in ('true', 'false'):
        messages.error(request, 'Choose Active or Inactive.')
    else:
        active = value == 'true'
        if skill.is_active != active:
            skill.is_active = active
            skill.save(update_fields=['is_active', 'updated_at'])
        messages.success(request, f'{skill.name} {"reactivated" if skill.is_active else "deactivated"}.')
    return back(request, 'accounts_admin:skill_detail', pk)


@role_required('admin')
def skill_requests(request):
    """Handyman skill requests: search, status / type filters and pages (done on the server)."""
    rows = [{
        'ref': _request_ref(r),
        'handyman': _person_name(r.handyman),
        'skill': _request_skill(r),
        'current': r.current_value if r.action == REQ.ACTION_MODIFY else '',
        'action': r.action,
        'action_label': ACTION_LABEL.get(r.action, r.get_action_display()),
        'status': r.status,
        'status_label': r.get_status_display(),
        'submitted': f'{r.submitted_at:%d %b %Y}',
        'url': reverse('accounts_admin:skill_request_detail', args=[r.pk]),
        'record': r,
    } for r in _skill_requests().order_by('-submitted_at')]
    pager = paginate(request, filter_rows(request, rows, search=('ref', 'handyman', 'skill', 'current'),
                                          exact={'status': 'status', 'change': 'action'}),
                     noun='request', order='Newest first')
    for row in pager.rows:
        row['actions'] = _decision_actions(row) if row['status'] == REQ.STATUS_PENDING else []
    page = {
        'rows': pager.rows,
        'pending': sum(1 for r in rows if r['status'] == REQ.STATUS_PENDING),
        'statuses': REQ.STATUS_CHOICES,
        'actions': ACTION_LABEL,
    }
    return render(request, 'services/admin_skill_requests.html', {'page': page, 'pager': pager,
                                                                  'any_rows': bool(rows)})


def _profile_block(r, who):
    """Why the handyman's own skills stop an approval, or '' (the same checks as skill_requests.decide)."""
    profile = HandymanProfile.objects.filter(user=r.handyman).first()
    if profile is None:
        return f'{who} has no handyman profile, so the request cannot be approved. Reject the request instead.'

    def has(name):
        return profile.skills.filter(name__iexact=name).exists()

    if r.action in (REQ.ACTION_MODIFY, REQ.ACTION_REMOVE) and not has(r.current_value):
        return (f'{r.current_value} is no longer on {who}\'s profile, so there is nothing to '
                f'{"change" if r.action == REQ.ACTION_MODIFY else "remove"}. Reject the request instead.')
    if r.action in (REQ.ACTION_ADD, REQ.ACTION_MODIFY) and has(r.requested_value):
        return f'{r.requested_value} is already on {who}\'s profile. Reject the request instead.'
    return ''


def _decision_actions(row):
    """Approve / Reject a pending skill request from its row (the same rules as the request page)."""
    r, ref, who, name = row['record'], row['ref'], row['handyman'], row['skill']
    known = Skill.objects.filter(name__iexact=name).first()
    blocked = ''
    if r.action != REQ.ACTION_REMOVE and known is None:
        blocked = f'{name} is not in the skill catalogue yet. Open the request to choose its category before approving.'
    elif r.action != REQ.ACTION_REMOVE and not known.is_active:
        blocked = f'{known.name} is deactivated in the skill catalogue, so it cannot be added. Reject the request instead.'
    blocked = _profile_block(r, who) or blocked
    what = {REQ.ACTION_ADD: f'{name} is added to {who}\'s profile.',
            REQ.ACTION_MODIFY: f"{r.current_value} is replaced by {name} on {who}'s profile.",
            REQ.ACTION_REMOVE: f"{name} is removed from {who}'s profile."}.get(r.action, '')
    return [
        {'label': 'Approve', 'tone': 'ok', 'url': row['url'], 'fields': 'decision=approve',
         'title': f'Approve {ref}?', 'confirm': 'Approve', 'blocked': blocked,
         'link': row['url'] if blocked else '', 'link_label': 'Open request',
         'text': f'{what} {who} is told. A decision is final.'},
        {'label': 'Reject', 'tone': 'bad', 'url': row['url'], 'fields': 'decision=reject',
         'title': f'Reject {ref}?', 'confirm': 'Reject', 'reason': 'required', 'reason_name': 'admin_note',
         'reason_label': f'Reason (shown to {who})', 'reason_max': skill_rules.MAX_NOTE,
         'text': f"Nothing changes on {who}'s profile. A decision is final."},
    ]


@role_required('admin')
def skill_request_detail(request, pk):
    """One skill request: summary, the handyman's profile and the decision. A decision is final."""
    r = get_object_or_404(_skill_requests().select_related('reviewed_by', 'handyman__region'), pk=pk)
    if request.method == 'POST':
        try:
            r = skill_rules.decide(r.pk, request.user, request.POST.get('decision'), request.POST.get('admin_note', ''),
                                 request.POST.get('category', ''))
        except ValidationError as error:
            messages.error(request, ' '.join(error.messages))
            if request.POST.get('next'):              # sent from a list row: back to that list with the reason
                return back(request, 'accounts_admin:skill_request_detail', pk)
        else:
            messages.success(request, f'{_request_ref(r)} {r.get_status_display().lower()}. {_person_name(r.handyman)} was told.')
            return back(request, 'accounts_admin:skill_request_detail', pk)
    more = skill_rules.details(r)
    name = _request_skill(r)
    skill = Skill.objects.select_related('category').filter(name__iexact=name).first()
    profile = HandymanProfile.objects.filter(user=r.handyman).first()
    page = {
        'ref': _request_ref(r),
        'handyman': _person_name(r.handyman),
        'initials': _initials(r.handyman),
        'handyman_url': reverse('accounts_admin:handyman_profile', args=[r.handyman.pk]),
        'region': r.handyman.region.name if r.handyman.region else '',
        'profile_status': PROFILE_LABEL.get(profile.status, '') if profile else '',
        'profile_tone': PROFILE_TONE.get(profile.status, 'wait') if profile else 'wait',
        'skill_count': profile.skills.count() if profile else 0,
        'action': r.action,
        'action_label': ACTION_LABEL.get(r.action, r.get_action_display()),
        'current': r.current_value,
        'requested': r.requested_value,
        'skill': name,
        # The request stores the skill as text; when it matches a skill in the catalogue, link to it
        'skill_url': reverse('accounts_admin:skill_detail', args=[skill.pk]) if skill else '',
        'category': skill.category.name if skill and skill.category else '',
        'submitted': f'{r.submitted_at:%d %b %Y}',
        'reason': more['reason'],
        'document': more['document'],
        'document_url': (reverse('accounts_admin:handyman_document_file', args=[more['document'].pk])
                         if more['document'] else ''),
        # A skill that is not in the catalogue yet is added when the request is approved, in this category
        'needs_category': skill is None and r.action != REQ.ACTION_REMOVE,
        'suggested_category': request.POST.get('category') or more['category'],
        'categories': ServiceCategory.objects.filter(is_active=True).order_by('name'),
        'note': request.POST.get('admin_note', ''),
        'status_label': r.get_status_display(),
        'tone': STATUS_TONE.get(r.status, 'wait'),
        'pending': r.status == REQ.STATUS_PENDING,
        'admin_note': r.admin_note,
        'reviewed': f'{r.reviewed_at:%d %b %Y}' if r.reviewed_at else '',
        'reviewed_by': _person_name(r.reviewed_by) if r.reviewed_by else '',
    }
    return render(request, 'services/admin_skill_request_detail.html', {'page': page})