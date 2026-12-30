import logging
import os

from django.contrib import messages
from django.core.mail import send_mail
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from dashboard.permissions import role_required

from .admin_views import _local_date, _person_name
from .paging import paginate
from bookings.waiting import somebody_may_be_free

from .models import HandymanProfile, ProviderDocument

logger = logging.getLogger(__name__)

TEMPLATE = 'accounts/admin_handyman_verify.html'
LABELS = {
    HandymanProfile.STATUS_PENDING: 'Pending',
    HandymanProfile.STATUS_ACTIVE: 'Approved',
    HandymanProfile.STATUS_REJECTED: 'Rejected',
}


def _profile_of(pk):
    """The application of the handyman with this user id (404 when there is none)."""
    return get_object_or_404(HandymanProfile.objects.select_related('user'),
                             user__pk=pk, user__role='handyman')


def _documents(profile):
    documents, certificates = [], 0
    order = [kind for kind, _ in ProviderDocument.KIND_CHOICES]          # the ID photo, the BRN, then certificates
    for d in sorted(profile.documents.order_by('uploaded_at', 'pk'), key=lambda d: order.index(d.kind)):
        if d.kind != ProviderDocument.KIND_CERTIFICATE:
            title = d.get_kind_display()
            if d.kind == ProviderDocument.KIND_BRN and profile.brn_number:
                title += f': {profile.brn_number}'                       # to compare with the picture
        else:
            certificates += 1
            title = f'Certificate {certificates}'
        documents.append({
            'title': title, 'file': d.original_name, 'action': 'View PDF' if d.file.name.endswith('.pdf') else 'View image',
            'url': reverse('accounts_admin:handyman_document_file', args=[d.pk]),
        })
    return documents


def missing_message(profile):
    """Why this handyman cannot be approved yet ('' when nothing is missing)."""
    missing = [label for _, label in profile.missing_requirements()]
    return f'Cannot approve yet. Missing: {", ".join(missing)}.' if missing else ''


def _applicant(profile, error=''):
    user = profile.user
    return {
        'id': f'USR-{user.pk:04d}', 'name': _person_name(user), 'email': user.email or '-',
        'submitted': _local_date(profile.created_at), 'status': LABELS[profile.status],
        'decided': _local_date(profile.decided_at),
        'notes': profile.decision_notes or profile.rejection_reason,
        'documents': _documents(profile),
        'required': [{'label': label, 'ok': there} for _, label, there in profile.requirements()],
        'blocked': missing_message(profile),
        'decide_url': reverse('accounts_admin:handyman_decide', args=[user.pk]),
        'error': error,
    }


def _render(request, applicant):
    """The page, with the documents cut into pages (5 per page, ?docs_page=)."""
    pager = paginate(request, applicant['documents'], noun='document', param='docs_page', anchor='documents')
    applicant['documents'] = pager.rows
    return render(request, TEMPLATE, {'applicant': applicant, 'docs_pager': pager})


@role_required('admin')
def handyman_verify(request, pk):
    """Registration Verification: one handyman's documents and, while pending, the decision form."""
    return _render(request, _applicant(_profile_of(pk)))


def _notify(profile, approved, notes):
    """Email the decision. Returns False when it could not be sent: the decision itself is already saved."""
    if approved:
        subject = 'Your HandyConnect registration was approved'
        body = 'Your registration was approved. You can now log in.'
    else:
        subject = 'Your HandyConnect registration was not approved'
        body = 'Your registration was not approved. Reason: ' + notes
    try:
        send_mail(subject, body, None, [profile.user.email])
        return True
    except Exception:
        logger.exception('Could not email handyman %s about the registration decision', profile.user_id)
        return False


@role_required('admin')
@require_POST
def handyman_decide(request, pk):
    profile = _profile_of(pk)
    if profile.status != HandymanProfile.STATUS_PENDING:      # a decision is final
        return redirect('accounts_admin:handyman_verify', pk=pk)
    decision = request.POST.get('decision')
    notes = request.POST.get('notes', '').strip()[:1000]
    if decision not in ('approve', 'reject'):
        return redirect('accounts_admin:handyman_verify', pk=pk)
    if decision == 'reject' and not notes:
        return _render(request, _applicant(profile, error='Write the reason for rejecting this registration.'))
    if decision == 'approve' and profile.missing_requirements():   # the button is disabled too, but never trust the page
        return _render(request, _applicant(profile, error=missing_message(profile)))
    approved = decision == 'approve'
    profile.status = HandymanProfile.STATUS_ACTIVE if approved else HandymanProfile.STATUS_REJECTED
    profile.rejection_reason = '' if approved else notes
    profile.decision_notes = notes
    profile.decided_at = timezone.now()
    profile.decided_by = request.user
    profile.save()
    if approved:
        somebody_may_be_free()
    if not _notify(profile, approved, notes):
        messages.warning(request, f'The decision was saved, but the email to {profile.user.email} could not be sent. '
                                  'Please tell the handyman yourself.')
    return redirect('accounts_admin:handyman_verify', pk=pk)


@role_required('admin')
def handyman_document_file(request, doc_pk):
    """An uploaded ID, BRN document or certificate. Administrators only: the files are never served publicly."""
    document = get_object_or_404(ProviderDocument, pk=doc_pk)
    try:
        response = FileResponse(document.file.open('rb'), as_attachment=False,
                                filename=os.path.basename(document.file.name))
    except (FileNotFoundError, ValueError):
        raise Http404
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response