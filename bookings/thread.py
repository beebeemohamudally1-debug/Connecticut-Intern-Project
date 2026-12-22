"""The question-and-reply thread on a service request (spec 1.8).

A handyman who finds a request unclear asks the customer for more information, before or after accepting it. The
customer replies on the same request, and the administrator can read every thread (and cannot write in it).

Rules
    who can write      the customer who owns the request, and a handyman who was sent it and has not declined or
                       withdrawn (assignment status sent or accepted). Everyone else can only read or see nothing.
    each handyman      has a thread of their own with the customer, so one handyman never reads another's questions
    closed requests    cancelled or completed requests keep their thread but take no new messages
    length             1 to MAX_LENGTH characters
    no flooding        MAX_IN_A_ROW messages in a row from the same person need an answer before more are sent
    who is told        the other side, with a link to the request (admins are not notified: they read the thread)
This module must not import bookings.views."""
import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, transaction
from django.urls import reverse
from django.utils import timezone

from notifications.services import notify_user

from .models import RequestMessage, ServiceRequest, ServiceRequestAssignment

logger = logging.getLogger(__name__)

MAX_LENGTH = 1000
MAX_IN_A_ROW = 3
LIVE = (ServiceRequestAssignment.STATUS_SENT, ServiceRequestAssignment.STATUS_ACCEPTED)
CLOSED = (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED)


def live_handymen(service_request):
    """The handymen who can still be asked or answered about this request, oldest offer first."""
    rows = (ServiceRequestAssignment.objects.filter(service_request=service_request, status__in=LIVE)
            .select_related('handyman').order_by('sent_at', 'pk'))
    seen, handymen = set(), []
    for row in rows:
        if row.handyman_id not in seen:
            seen.add(row.handyman_id)
            handymen.append(row.handyman)
    return handymen


def thread_messages(service_request, handyman):
    return list(RequestMessage.objects.filter(service_request=service_request, handyman=handyman)
                .select_related('author'))


def block_reason(user, service_request, handyman):
    """Why this user cannot write in this thread right now, or '' when they can."""
    role = getattr(user, 'role', '')
    if role == 'admin' or getattr(user, 'is_superuser', False):
        return "Administrators can read this conversation but not write in it."
    if service_request.status in CLOSED:
        return "This request is closed, so no more messages can be sent."
    if role == 'customer':
        if service_request.customer_id != user.pk:
            raise PermissionDenied
        if handyman is None or handyman not in live_handymen(service_request):
            return "This handyman is no longer on your request."
    elif role == 'handyman':
        if handyman is None or handyman.pk != user.pk:
            raise PermissionDenied
        if user not in live_handymen(service_request):
            if not ServiceRequestAssignment.objects.filter(service_request=service_request, handyman=user).exists():
                raise PermissionDenied              # never offered this request
            return "You have declined or left this request."
    else:
        raise PermissionDenied
    if _in_a_row(service_request, handyman, user) >= MAX_IN_A_ROW:
        return "Wait for a reply before sending more messages."
    return ''


def _in_a_row(service_request, handyman, user):
    """How many of the latest messages in this thread are from this user, without a reply in between."""
    recent = (RequestMessage.objects.filter(service_request=service_request, handyman=handyman)
              .order_by('-created_at', '-pk').values_list('author_id', flat=True)[:MAX_IN_A_ROW + 1])
    count = 0
    for author in recent:
        if author != user.pk:
            break
        count += 1
    return count


def post_message(user, service_request, body, handyman=None):
    """Save a message and tell the other side. A handyman always writes in their own thread; a customer says which
    handyman they are answering (left out, it is the only handyman on the request, if there is just one)."""
    role = getattr(user, 'role', '')
    if role == 'handyman':
        handyman = user
    elif role == 'customer' and handyman is None:
        live = live_handymen(service_request)
        if len(live) != 1:
            raise ValidationError("Choose which handyman you are replying to.")
        handyman = live[0]
    body = (body or '').strip()
    if not body:
        raise ValidationError("Write your message first.")
    if len(body) > MAX_LENGTH:
        raise ValidationError(f"Keep the message under {MAX_LENGTH} characters ({len(body)} now).")
    with transaction.atomic():
        # Lock the request so two messages sent at the same moment are checked one after the other
        ServiceRequest.objects.select_for_update().filter(pk=service_request.pk).first()
        reason = block_reason(user, service_request, handyman)
        if reason:
            raise ValidationError(reason)
        message = RequestMessage.objects.create(
            service_request=service_request, handyman=handyman, author=user, body=body, created_at=timezone.now())
        # Check again after saving: where the database cannot lock the row (SQLite), the writer lock taken by the
        # save means this count already includes any message that was sent at the same moment.
        if _in_a_row(service_request, handyman, user) > MAX_IN_A_ROW:
            raise ValidationError("Wait for a reply before sending more messages.")   # rolls the message back
    ref = service_request.reference
    try:
        if role == 'handyman':
            notify_user(service_request.customer, 'service_request', f"Question about {ref}",
                        f"{_name(user)} asked: {_short(body)}",
                        url=reverse('customer_portal:request_submitted', args=[service_request.pk])
                        + f'?thread={user.pk}#thread-{service_request.pk}-{user.pk}')
        else:
            notify_user(handyman, 'service_request', f"Reply about {ref}",
                        f"{_name(user)} replied: {_short(body)}",
                        url=reverse('bookings:thread_page', args=[service_request.pk]))
    except OperationalError:                 # saved already: a busy database must not make the sender resend it
        logger.warning('Could not notify about message %s', message.pk)
    return message


def threads_for(user, service_request):
    """What this user sees: a list of {'handyman', 'messages', 'reason', 'can_write'}.
    The customer sees one thread per handyman who was sent the request or wrote on it, the handyman only their own,
    the administrator all of them (read only). Anyone else sees nothing."""
    role = getattr(user, 'role', '')
    if role == 'handyman':
        handymen = [user]
    elif role == 'customer' and service_request.customer_id == user.pk:
        handymen = _conversation_handymen(service_request)
    elif role == 'admin' or getattr(user, 'is_superuser', False):
        handymen = _conversation_handymen(service_request)
    else:
        return []
    threads = []
    for handyman in handymen:
        messages = thread_messages(service_request, handyman)
        try:
            reason = block_reason(user, service_request, handyman)
        except PermissionDenied:
            continue
        if role == 'handyman' and not messages and user not in live_handymen(service_request):
            continue                      # never offered this request (or no longer): nothing to show
        threads.append({'handyman': handyman, 'messages': messages, 'reason': reason, 'can_write': not reason})
    return threads


def _conversation_handymen(service_request):
    people = live_handymen(service_request)
    have = {h.pk for h in people}
    for message in (RequestMessage.objects.filter(service_request=service_request).select_related('handyman')
                    .order_by('created_at', 'pk')):
        if message.handyman_id not in have:
            have.add(message.handyman_id)
            people.append(message.handyman)
    return people


def _name(user):
    return user.get_full_name() or user.username


def _short(body, limit=140):
    body = ' '.join(body.split())
    return body if len(body) <= limit else body[:limit - 1].rstrip() + '…'
