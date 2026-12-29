"""Overdue invoices (spec 3.8): once the due date has passed the invoice shows as Overdue (Invoice.is_overdue),
the customer is reminded, and the administrator is told so they can cancel it and issue a new one.

The reminder timing is only "Proposed" in the spec, so this sends ONE reminder per overdue invoice. Run it
every day with:  python manage.py send_overdue_reminders
Running it again the same day (or later) never repeats a reminder for the same invoice."""
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequest
from notifications.models import Notification
from notifications.services import notify_admins, notify_user

from .models import Invoice, Refund

CUSTOMER_TITLE = 'Invoice overdue'
ADMIN_TITLE = 'Invoice overdue: customer reminded'


def remind_overdue(today=None):
    """Remind the customer of every job, extra-materials or inspection invoice that is past its due date and
    not paid or cancelled. Returns the list of invoices reminded now (not the ones reminded before)."""
    today = today or timezone.localdate()
    overdue = (Invoice.objects.filter(status=Invoice.ISSUED, due_date__lt=today, request__isnull=False)
               .exclude(invoice_type=Invoice.SUBSCRIPTION)          # subscriptions have their own reminders
               .exclude(request__status=ServiceRequest.STATUS_CANCELLED)    # nothing is owed on a cancelled request
               # nor once a refund is recorded on it (Invoice.closed_by_refund); a cancelled refund brings it back
               .exclude(pk__in=Refund.objects.exclude(status=Refund.CANCELLED).values('invoice'))
               .select_related('request', 'request__customer').order_by('due_date', 'pk'))
    reminded = []
    for invoice in overdue:
        if invoice.on_pause:                                        # the handyman left: a new price replaces it
            continue
        customer = invoice.request.customer
        if Notification.objects.filter(recipient=customer, title=CUSTOMER_TITLE,
                                       message__contains=invoice.number).exists():
            continue                                                # already reminded
        with transaction.atomic():
            notify_user(
                customer, 'other', CUSTOMER_TITLE,
                f'{invoice.request.reference} · {invoice.number}: MUR {invoice.balance:,.2f} is still to pay. '
                f'It was due on {invoice.due_date:%d/%m/%Y}. Please pay by bank transfer, quoting the invoice '
                'number, and report your transfer on the invoice page.',
                url=reverse('payments:invoice_detail', args=[invoice.pk]))
            notify_admins(
                'other', ADMIN_TITLE,
                f'{invoice.request.reference} · {invoice.number} (MUR {invoice.balance:,.2f} left) was due on '
                f'{invoice.due_date:%d/%m/%Y}. The customer was reminded. You can cancel it and issue a new one '
                'from Invoices.',
                url=reverse('payments:invoice_list'))
        reminded.append(invoice)
    return reminded
