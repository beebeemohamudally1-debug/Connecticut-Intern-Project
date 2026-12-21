from django import template

from archive import services

register = template.Library()


@register.inclusion_tag('archive/_button.html', takes_context=True)
def archive_button(context, kind, record, stay=False):
    """The Archive button of a finished record, or Unarchive when it is already in this person's archive. Nothing is
    shown for a record that is not finished. kind: requests, appointments, jobs, complaints, tickets or invoices.
    stay=True is for a button in a list: the person stays in the list. The button of a job archives its request, when that is finished too."""
    filed = hasattr(record, 'filed_at')             # a row of in_lists() already knows whether it is archived
    archived = filed and record.filed_at is not None
    if kind == services.JOBS and record.service_request_id and record.service_request.status in services.FINISHED:
        kind, record = services.REQUESTS, record.service_request
    request = context['request']
    shown = services.is_finished(kind, record)
    if shown and not filed:
        archived = services.is_archived(kind, record, request.user)
    return {'shown': shown, 'kind': kind, 'record': record, 'reference': services.reference(record), 'stay': stay,
            'next': request.get_full_path(), 'archived': archived, 'csrf_token': context.get('csrf_token')}
