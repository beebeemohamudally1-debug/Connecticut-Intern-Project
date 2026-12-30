from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.urls import reverse
from jobs.models import Job
from jobs.permissions import get_role
from notifications.services import notify_admins, notify_user
from .models import Ticket, TicketMessage
from datetime import timedelta
from django.conf import settings

def validate_message(body):
    """Validate and normalise a ticket message."""

    body = (body or '').strip()

    if not body:
        raise ValidationError('Please enter a message.')

    if len(body) > 5000:
        raise ValidationError(
            'Messages cannot exceed 5000 characters.'
        )

    return body


def check_ticket_access(ticket, user):
    """Only the ticket owner and authorised admins may access it."""

    role = get_role(user)

    if role == 'admin':
        return

    if (
        role not in ('customer', 'handyman')
        or ticket.opened_by_id != user.pk
    ):
        raise PermissionDenied


def jobs_for_user(user):
    """Return only jobs belonging to the current user."""

    role = get_role(user)

    if role == 'customer':
        return Job.objects.filter(customer=user)

    if role == 'handyman':
        return Job.objects.filter(handyman=user)

    return Job.objects.none()


@transaction.atomic
def create_ticket(*, user, category, subject, body, job=None):
    """Create a ticket and its initial message together."""

    role = get_role(user)

    if role not in ('customer', 'handyman'):
        raise PermissionDenied

    if category not in Ticket.CATEGORIES_BY_ROLE.get(role, []):
        raise ValidationError('Invalid ticket category.')

    subject = (subject or '').strip()

    if not subject:
        raise ValidationError('Please enter a subject.')

    if len(subject) > 120:
        raise ValidationError(
            'The subject cannot exceed 120 characters.'
        )

    body = validate_message(body)

    if job is not None:
        if not jobs_for_user(user).filter(pk=job.pk).exists():
            raise PermissionDenied

    if category == 'report_customer':
        if role != 'handyman':
            raise PermissionDenied

        if job is None:
            raise ValidationError(
                'Please select the job associated with the customer you want to report.'
            )

    ticket = Ticket.objects.create(
        opened_by=user,
        category=category,
        subject=subject,
        job=job,
        status=Ticket.OPEN,
    )

    TicketMessage.objects.create(
        ticket=ticket,
        author=user,
        from_admin=False,
        body=body,
    )
    notify_admins(
        notification_type='ticket',
        title='New Help Centre Ticket',
        message=f'Ticket {ticket.reference} has been submitted.',
        url=reverse(
            'helpdesk:detail',
            kwargs={'pk': ticket.pk},
        ),
    )
    return ticket

@transaction.atomic
def reply_to_ticket(*, ticket, user, body):
    """Add a reply and update the conversation status."""

    ticket = Ticket.objects.select_for_update().get(
        pk=ticket.pk
    )

    check_ticket_access(ticket, user)

    if ticket.is_closed or ticket.archived_at:
        raise ValidationError(
            'This ticket is closed and cannot receive replies.'
        )

    body = validate_message(body)
    is_admin = get_role(user) == 'admin'

    message = TicketMessage.objects.create(
        ticket=ticket,
        author=user,
        from_admin=is_admin,
        body=body,
    )

    if is_admin:
        ticket.status = Ticket.ANSWERED

    elif ticket.status != Ticket.OPEN:
        ticket.status = Ticket.WAITING_ADMIN

    ticket.save(update_fields=['status', 'updated_at'])

    ticket_url = reverse(
        'helpdesk:detail',
        kwargs={'pk': ticket.pk},
    )

    if is_admin:
        notify_user(
            recipient=ticket.opened_by,
            notification_type='ticket',
            title='Help Centre Ticket Answered',
            message=f'Admin has replied to ticket {ticket.reference}.',
            url=ticket_url,
        )

    else:
        notify_admins(
            notification_type='ticket',
            title='New Help Centre Ticket Reply',
            message=f'A new reply was added to ticket {ticket.reference}.',
            url=ticket_url,
        )

    return message


@transaction.atomic
def close_ticket(*, ticket, user, outcome=''):
    """Close a ticket permanently and notify the other party."""

    ticket = Ticket.objects.select_for_update().get(
        pk=ticket.pk
    )

    check_ticket_access(ticket, user)

    if ticket.is_closed or ticket.archived_at:
        raise ValidationError('This ticket is already closed.')

    is_admin = get_role(user) == 'admin'

    if outcome:
        if not is_admin:
            raise PermissionDenied

        if outcome not in (Ticket.RESOLVED, Ticket.DENIED):
            raise ValidationError('Invalid ticket outcome.')

    ticket.status = Ticket.CLOSED
    ticket.outcome = outcome
    ticket.closed_by = user
    ticket.closed_at = timezone.now()

    ticket.save(update_fields=[
        'status',
        'outcome',
        'closed_by',
        'closed_at',
        'updated_at',
    ])

    ticket_url = reverse(
        'helpdesk:detail',
        kwargs={'pk': ticket.pk},
    )

    if is_admin:
        message = (
            f'Admin has closed ticket {ticket.reference}.'
        )

        if outcome:
            message += (
                f' Outcome: {ticket.get_outcome_display()}.'
            )

        notify_user(
            recipient=ticket.opened_by,
            notification_type='ticket',
            title='Help Centre Ticket Closed',
            message=message,
            url=ticket_url,
        )

    else:
        notify_admins(
            notification_type='ticket',
            title='Help Centre Ticket Closed',
            message=(
                f'The ticket owner has closed '
                f'ticket {ticket.reference}.'
            ),
            url=ticket_url,
        )

    return ticket

@transaction.atomic
def archive_closed_tickets(*, retention_days=None):
    """Archive eligible closed tickets without deleting their history."""

    if retention_days is None:
        retention_days = getattr(
            settings,
            'HELPDESK_ARCHIVE_RETENTION_DAYS',
            30,
        )

    if (
        not isinstance(retention_days, int)
        or isinstance(retention_days, bool)
        or retention_days < 1
    ):
        raise ValidationError(
            'Archive retention must be a positive number of days.'
        )

    now = timezone.now()
    cutoff = now - timedelta(days=retention_days)

    return Ticket.objects.filter(
        status=Ticket.CLOSED,
        closed_at__isnull=False,
        closed_at__lt=cutoff,
        archived_at__isnull=True,
    ).update(archived_at=now)