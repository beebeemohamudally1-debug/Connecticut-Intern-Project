from django import template

from archive import services
from jobs.permissions import get_role

register = template.Library()


# What "finished" means for each kind, in words (the rule is services.is_finished)
WHEN = {services.REQUESTS: 'the request is completed or cancelled',
        services.APPOINTMENTS: 'the appointment is done or cancelled',
        services.JOBS: 'the job is completed or cancelled',
        services.COMPLAINTS: 'the complaint is resolved', services.TICKETS: 'the ticket is closed',
        services.INVOICES: 'the invoice is paid',
        services.QUOTATIONS: 'the quotation is declined or cancelled, or its request is finished'}


def _blocked_button(kind, record, user, finished):
    """The greyed out Archive button of a list row, or None when the record can be archived now."""
    if finished:
        why = services.blocker(kind, record, user, get_role(user))
        if not why:
            return None
        text = f'{services.reference(record)} cannot be archived yet: {why}.'
    else:
        text = f'It cannot be archived yet. You can archive it once {WHEN.get(kind, "it is finished")}.'
    return {'label': 'Archive', 'title': f'Archive {services.reference(record)}?', 'blocked': text}


@register.inclusion_tag('archive/_button.html', takes_context=True)
def archive_button(context, kind, record, stay=False, explain=False, others=()):
    """The Archive button of a finished record, or Unarchive when it is already in this person's archive. Nothing is
    shown for a record that is not finished. kind: requests, appointments, jobs, complaints, tickets or invoices.
    stay=True is for a button in a list: the person stays in the list. The button of a job archives its request, when that is finished too.
    explain=True (the admin lists with templates/accounts/_row_actions.html): a record that cannot be archived yet
    shows a greyed out Archive button, and its pop-up says why. others: the other actions of the row. With two or more
    (a decision to make first, e.g. Approve and Return) the greyed out button is left out, so a row has at most three."""
    filed = hasattr(record, 'filed_at')             # a row of in_lists() already knows whether it is archived
    archived = filed and record.filed_at is not None
    if kind == services.JOBS and record.service_request_id and record.service_request.status in services.FINISHED:
        kind, record = services.REQUESTS, record.service_request
    request = context['request']
    shown = services.is_finished(kind, record)
    if shown and not filed:
        archived = services.is_archived(kind, record, request.user)
    blocked = None
    if explain and not archived and len(others or ()) < 2:
        blocked = _blocked_button(kind, record, request.user, shown)
    return {'blocked': blocked, 'shown': shown, 'kind': kind, 'record': record, 'reference': services.reference(record), 'stay': stay,
            'next': request.get_full_path(), 'archived': archived, 'csrf_token': context.get('csrf_token')}
