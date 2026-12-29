"""The Archive page of the three portals (spec 6.9): one list with filters by type and month and a search, and a
read-only page for each record. The Archive and Unarchive buttons only change the archive of the person who clicks."""
from datetime import date

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models.functions import TruncMonth
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST, require_safe

from accounts.paging import PAGE_SIZE, Pager
from jobs.models import Job
from jobs.permissions import base_template_for, get_role, role_required

from . import records, services

ALL_ROLES = ('admin', 'handyman', 'customer')


def _months(user, role):
    """The months that have archived records, newest first: [('2026-12', 'December 2026'), ...]."""
    found = set()
    for kind in records.KIND_NAMES:
        rows = services.in_archive(kind, user, role).order_by().annotate(month=TruncMonth('filed_at'))
        found.update((m.year, m.month) for m in rows.values_list('month', flat=True).distinct())
    return [(f'{year}-{month:02d}', f'{date(year, month, 1):%B %Y}') for year, month in sorted(found, reverse=True)]


@role_required(*ALL_ROLES)
@require_safe
def archive_list(request):
    user, role = request.user, get_role(request.user)
    kind = request.GET.get('type', '')
    month = request.GET.get('month', '')
    text = ' '.join(request.GET.get('q', '').replace('\x00', '').split())
    if kind not in records.KIND_NAMES:
        kind = ''
    months = _months(user, role)
    if month not in dict(months):
        month = ''
    keys, any_rows = [], bool(months)
    for key in ([kind] if kind else records.KIND_NAMES):
        rows = services.in_archive(key, user, role)
        if month:
            year, number = month.split('-')
            rows = rows.filter(filed_at__year=int(year), filed_at__month=int(number))
        if text:
            rows = records.search(key, rows, text, role)
        keys += [(archived, key, pk) for pk, archived in rows.order_by().values_list('pk', 'filed_at')]
    # The latest first, to the second. Records of the same run have the same time: the requests come first, newest first
    place = {key: n for n, key in enumerate(records.KIND_NAMES)}
    keys.sort(key=lambda k: (-k[0].timestamp(), place[k[1]], -k[2]))
    page = Paginator([(key, pk) for _, key, pk in keys], PAGE_SIZE).get_page(request.GET.get('page'))
    query = request.GET.copy()
    query.pop('page', None)
    pager = Pager(page, query, 'record', 'Latest archived first')
    pager.rows = records.rows_for(pager.rows, user, role)
    if role == 'admin':
        for row in pager.rows:
            row['actions'] = [_unarchive_action(row, user, role)]
    return render(request, 'archive/list.html', {
        'base': base_template_for(user), 'role': role, 'rows': pager.rows, 'pager': pager, 'any_rows': any_rows,
        # A job normally goes with its request, so this type is only offered when a job is archived on its own
        'kinds': [k for k in records.KINDS if k[0] != services.JOBS or services.entries(user, role, k[0]).filter(archived_at__isnull=False).exists()], 'months': months, 'kind': kind, 'month': month, 'q': text,
        'filtered': bool(kind or month or text), 'days': services.archive_after_days(),
        'person_label': {'admin': 'Person', 'handyman': 'Customer', 'customer': 'Handyman'}[role],
    })


def _unarchive_action(row, user, role):
    """The Unarchive button of a row (admin portal), with the warning pop-up of the admin lists."""
    kind, record = row['kind'], row['record']
    with_request = services.holder(kind, record, user, role)[0] != kind
    if with_request:
        text = 'It was archived with its request, so the whole request comes back to your lists.'
    elif kind == services.REQUESTS:
        text = 'The request comes back to your lists, with the records that were archived with it.'
    else:
        text = 'It comes back to your lists.'
    return {'label': 'Unarchive', 'tone': 'warn', 'url': reverse('archive:unarchive', args=[kind, record.pk]),
            'fields': 'stay=1', 'title': f'Unarchive {row["reference"]}?',
            'confirm': 'Unarchive its request' if with_request else 'Unarchive', 'text': text,
            'notes': ['It is not archived automatically again. Only the admin portal changes.']}


@role_required(*ALL_ROLES)
@require_safe
def archive_detail(request, kind, pk):
    if kind not in records.KIND_NAMES:
        raise Http404
    user, role = request.user, get_role(request.user)
    record = get_object_or_404(services.in_archive(kind, user, role), pk=pk)        # somebody else's record: 404
    return render(request, 'archive/detail.html', {
        'base': base_template_for(user), 'role': role, 'r': records.detail(kind, record, user, role)})


# ------------------------------------------------------------------ the buttons
def _normal_page(kind, record, user, role):
    """Where this person finds the record outside the archive."""
    if kind == services.REQUESTS:
        if role == 'admin':
            return reverse('bookings:admin_request_detail', args=[record.pk])
        if role == 'customer':
            return reverse('customer_portal:request_submitted', args=[record.pk])
        job = record.jobs.filter(handyman=user, status=Job.COMPLETED).order_by('-pk').first()
        return f"{reverse('dashboard:job_completed')}?job=j{job.pk}" if job else reverse('dashboard:job_requests')
    if kind == services.APPOINTMENTS:
        if role == 'admin':
            return reverse('accounts_admin:appointment_detail', args=[record.pk])
        return reverse('customer_portal:appointments' if role == 'customer' else 'dashboard:assigned_jobs')
    if kind == services.QUOTATIONS:
        return reverse({'admin': 'payments:quotation_detail_admin', 'customer': 'payments:quotation_detail',
                        'handyman': 'payments:handyman_quotation_detail'}[role], args=[record.pk])
    if kind == services.JOBS:
        if role == 'handyman':
            return f"{reverse('dashboard:job_completed')}?job=j{record.pk}"
        return reverse('accounts_admin:work_progress_job' if role == 'admin' else 'jobs:detail', args=[record.pk])
    if kind == services.COMPLAINTS:
        if role == 'handyman':
            return f"{reverse('dashboard:report_customer')}?complaint={record.pk}"
        return reverse('accounts_admin:complaint_case' if role == 'admin' else 'complaints:detail', args=[record.pk])
    if kind == services.TICKETS:
        return reverse('helpdesk:detail', args=[record.pk])
    if role == 'customer':
        return reverse('payments:invoice_detail', args=[record.pk])
    return reverse('payments:invoice_list' if role == 'admin' else 'payments:my_subscription')


def _came_from(request):
    """The page with the button, when it is a page of this website."""
    url = request.POST.get('next', '')
    return url if url_has_allowed_host_and_scheme(url, {request.get_host()}, require_https=request.is_secure()) else ''


def _own_record(kind, pk, user, role):
    if kind not in services.KINDS:
        raise Http404
    return get_object_or_404(services.own(kind, user, role), pk=pk)       # somebody else's record: 404


@role_required(*ALL_ROLES)
@require_POST
def archive_record(request, kind, pk):
    user, role = request.user, get_role(request.user)
    record = _own_record(kind, pk, user, role)
    if kind == services.JOBS and record.service_request_id and record.service_request.status in services.FINISHED:
        kind, record = services.REQUESTS, record.service_request        # they are archived together
    try:
        services.archive(kind, record, user)
    except ValidationError as error:
        messages.error(request, ' '.join(error.messages))
        return redirect(_came_from(request) or _normal_page(kind, record, user, role))
    messages.success(request, f'{services.reference(record)} was archived. Only your portal changed.')
    if request.POST.get('stay') and _came_from(request):        # a button in a list: stay in the list
        return redirect(_came_from(request))
    return redirect('archive:detail', kind, record.pk)


@role_required(*ALL_ROLES)
@require_POST
def unarchive_record(request, kind, pk):
    user, role = request.user, get_role(request.user)
    record = _own_record(kind, pk, user, role)
    if services.is_archived(kind, record, user):
        target, target_pk = services.unarchive(kind, record, user)
        if target != kind:              # it was archived with its request, so the whole request came back
            kind, record = target, _own_record(target, target_pk, user, role)
        messages.success(request, f'{services.reference(record)} is back in your lists.')
    if request.POST.get('stay') and _came_from(request):        # a button in the Archive list: stay there
        return redirect(_came_from(request))
    return redirect(_normal_page(kind, record, user, role))
