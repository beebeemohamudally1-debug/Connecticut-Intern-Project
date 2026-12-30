"""A new handyman on a job the customer already paid (team decision of 28 Dec 2026): he sets his own price.

    position(quotation)     what the customer paid so far, what counts towards the new price, and the difference
    approve(...)            the customer approves the new price: the money moves to a new invoice
    decline(...)            the customer declines it: an administrator finds another handyman, the money stays safe

The first invoice stays until the customer approves, so nothing is lost while the new price is prepared. On approval, in
one transaction:
  * the materials the first handyman already bought stay paid: they are the customer's (payments/kept.py)
  * the rest counts towards the new price: a completed credit on the old invoice, a confirmed payment on the new one
  * new price higher: the customer pays the difference on the new invoice, before the visit is booked
  * new price lower: the difference is a pending refund that an administrator sends
This module must not import payments.views."""
from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from notifications.services import notify_admins, notify_user

from .kept import Bought, KeptAmount, share
from .models import BANK_TRANSFER, Invoice, InvoicePayment, Quotation, Refund, default_due_date

ZERO = Decimal('0')


def mur(amount):
    return f'MUR {amount:,.2f}'


def earlier_invoices(quotation):
    """The live job and extra-materials invoices of an earlier price on the same request, the job invoice first."""
    if not quotation.is_service:
        return []
    invoices = (Invoice.objects.filter(request_id=quotation.request_id, invoice_type__in=[Invoice.JOB, Invoice.ADDITIONAL])
                .exclude(status=Invoice.CANCELLED).exclude(labour_quotation=quotation).order_by('pk'))
    return sorted(invoices, key=lambda i: i.invoice_type != Invoice.JOB)


@dataclass
class Position:
    invoices: list
    paid: Decimal            # confirmed on the earlier invoices and not refunded
    materials: Decimal       # of that, the materials already bought: they stay paid
    left: dict               # {invoice pk: MUR that counts towards the new price}
    held: dict               # {invoice pk: MUR of materials}
    total: Decimal           # the new price
    waiting: bool            # some receipts are not reviewed yet: a rejected one is refunded later
    unchecked: bool          # a transfer was reported and nobody checked it

    @property
    def credit(self):
        return sum(self.left.values(), ZERO)

    @property
    def to_pay(self):
        return max(self.total - self.credit, ZERO)

    @property
    def refund(self):
        return max(self.credit - self.total, ZERO)

    @property
    def key(self):
        """Sent with the Approve button: the approval stops when the money changed since the page was opened."""
        return f'{self.credit}/{self.materials}/{self.total}'


def position(quotation):
    """The customer's money against a new price, or None when this quotation does not replace an earlier invoice."""
    invoices = earlier_invoices(quotation)
    if not invoices:
        return None
    money = {i.pk: i.refundable for i in invoices}
    bought = Bought(quotation.request, invoices)
    held = share(bought.at_most if bought.waiting else bought.charged, invoices,
                 {i.pk: min(money[i.pk], i.materials_amount) for i in invoices})
    return Position(invoices=invoices, paid=sum(money.values(), ZERO), materials=sum(held.values(), ZERO),
                    left={pk: money[pk] - held[pk] for pk in money}, held=held, total=quotation.total_amount,
                    waiting=bought.waiting, unchecked=any(i.pending_payments.exists() for i in invoices))


def _lock(quotation):
    from bookings.models import ServiceRequest                   # local import avoids a circular import
    sr = ServiceRequest.objects.select_for_update().select_related('customer').get(pk=quotation.request_id)
    list(Invoice.objects.select_for_update().filter(request=sr).values_list('pk', flat=True))
    locked = Quotation.objects.select_for_update().get(pk=quotation.pk)
    locked.request = sr
    if sr.status in (ServiceRequest.STATUS_CANCELLED, ServiceRequest.STATUS_COMPLETED):
        raise ValidationError('This request is closed.')
    return sr, locked


def _confirmed_by(invoices):
    """The administrator who confirmed the money that moves (a payment record needs one)."""
    payment = (InvoicePayment.objects.filter(invoice__in=invoices, status=InvoicePayment.CLEARED, recorded_by__isnull=False)
               .select_related('recorded_by').order_by('-cleared_at', '-pk').first())
    return payment.recorded_by if payment else User.objects.filter(role='admin', is_active=True).order_by('pk').first()


@transaction.atomic
def approve(quotation, customer, seen=None):
    """The customer approves the new price. Returns (the new invoice, the position that was applied)."""
    sr, quotation = _lock(quotation)
    money = position(quotation)
    if money is None:
        raise ValidationError('This quotation does not replace an earlier price.')
    if money.unchecked:
        raise ValidationError('We are still checking a transfer you reported. You can approve as soon as it is checked.')
    if seen is not None and seen != money.key:
        raise ValidationError('The amounts changed while this page was open. Check them again, then approve.')
    quotation.accept(customer)
    by = _confirmed_by(money.invoices)
    old = [i.pk for i in money.invoices]
    Invoice.objects.filter(pk__in=old).update(status=Invoice.CANCELLED)
    new = Invoice.issue_job(None, sr, default_due_date())
    Invoice.objects.filter(pk__in=old).update(replaced_by=new)
    now = timezone.now()                              # after the invoice, so the timeline reads in the right order

    applied, last = share(min(money.credit, money.total), money.invoices, money.left), None
    for invoice in money.invoices:
        if applied[invoice.pk] > 0:
            credit = Refund.objects.create(
                invoice=invoice, kind=Refund.CREDIT, reason=Refund.NEW_PRICE, amount=applied[invoice.pk],
                status=Refund.COMPLETED, completed_at=now, note=f'Moved to {new.number}, the price of the new handyman.')
            last = InvoicePayment.objects.create(
                invoice=new, amount=credit.amount, date_received=timezone.localdate(now), method=BANK_TRANSFER,
                reference=f'Paid on {invoice.number}', status=InvoicePayment.CLEARED, recorded_by=by, cleared_at=now,
                credit_from=credit)
        back = money.left[invoice.pk] - applied[invoice.pk]
        if back > 0:
            Refund.objects.create(invoice=invoice, kind=Refund.REFUND, reason=Refund.NEW_PRICE, amount=back,
                                  note=f'The new price ({new.number}) is lower.')
        if money.held[invoice.pk] > 0 and not money.waiting:
            KeptAmount.objects.create(invoice=invoice, kind=KeptAmount.MATERIALS, amount=money.held[invoice.pk])
    if money.waiting:                                 # settled by itself after the last review (bookings/cancellation.py)
        KeptAmount.objects.create(invoice=money.invoices[0], kind=KeptAmount.MATERIALS, amount=None)
    if last is not None and new.balance == 0:
        new._mark_paid(by, last)
    _tell(sr, quotation, new, money)
    return new, money


def _tell(sr, quotation, new, money):
    url = reverse('payments:invoice_detail', args=[new.pk])
    if money.to_pay > 0:
        text = (f'You already paid {mur(money.credit)}. ' if money.credit else '') + (
            f'Pay {mur(money.to_pay)} by bank transfer by {new.due_date:%d/%m/%Y}. Your visit can be booked after that.')
        notify_user(sr.customer, 'other', 'Invoice ready to pay', f'{sr.reference} \u00b7 {new.number}: {text}', url=url)
        notify_admins('other', 'Invoice issued', f"{sr.reference} \u00b7 {new.number}: the customer approved the new "
                      f'price of {mur(money.total)}. {mur(money.credit)} was already paid, {mur(money.to_pay)} is still to pay.',
                      url=reverse('payments:invoice_list'))
        return
    text = 'What you paid covers the new price, so you pay nothing more.'
    if money.refund > 0:
        text += f' {mur(money.refund)} is being refunded to you.'
        notify_admins('other', f'Refund to send for {sr.reference}',
                      f"{sr.reference}: the new handyman's price is lower. Send {mur(money.refund)} back to "
                      f'{sr.customer.get_full_name() or sr.customer.username}, then complete the refund with the bank reference.',
                      url=reverse('payments:refund_list'))
    notify_user(sr.customer, 'other', 'Your new price is approved', f'{sr.reference} \u00b7 {new.number}: {text}', url=url)
    from .payment_notices import _tell_handyman                  # buy the materials, or propose a date
    _tell_handyman(new, sr)


@transaction.atomic
def decline(quotation, customer):
    """The customer declines the new price: this handyman is free and an administrator finds the next one."""
    sr, quotation = _lock(quotation)
    money = position(quotation)
    if money is None or not (money.paid or money.unchecked):
        raise ValidationError('Nothing was paid for an earlier price.')
    quotation.decline(customer)
    from bookings.cancellation import leave_after_price          # local import avoids a circular import
    leave_after_price(sr, quotation)
