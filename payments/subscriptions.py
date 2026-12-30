"""Handyman subscriptions: a fee for a plan of one or more months, paid offline, invoiced automatically.

How it fits together
  * A subscription is paid through the normal Invoice -> InvoicePayment -> Receipt flow (invoice type
    'subscription', numbers SUB-2026-0001). Clearing the payment extends `expires_on`.
  * `expires_on` is the LAST day that is paid for. Two different questions follow from it:
      - is today paid for?            is_paid_on(day)     Decides where the next paid period starts.
      - may they be listed and work?  has_access_on(day)  Paid, or in the grace period after it.
  * Grace period: SUBSCRIPTION_GRACE_DAYS (7) days after expires_on, read only through grace_days(). Paying during it
    continues from the old end date, so it is not free time. Nobody who cancelled or never paid gets it.
  * After it only NEW requests are blocked. Jobs already accepted, Earnings and Billing stay open.
  * Cancelling is allowed at any time. There is no refund; access continues until expires_on.
  * Only an approved handyman whose account is active and not suspended gets an invoice: see why_not_invoiced().
  * `run_daily()` (management command `run_subscriptions`) issues the next invoice before expiry and
    sends the reminders. Run it once a day. Running it again, or twice at the same time, repeats nothing.
  * Other code asks: has_active_subscription(user), subscribed_handymen(), @subscription_required.
The plans (name, price, length) are in the database: see plans.py. An administrator edits them.
"""
import calendar
import logging
import time
from datetime import date, timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, OperationalError, models, transaction
from django.db.models import Q
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone

from .plans import MONTHLY, default_plan, get_plan, plan_options, plan_price  # noqa: F401  (others import them from here)

logger = logging.getLogger(__name__)

ACTIVE, CANCELLING, AWAITING, LAPSED, CANCELLED, NEW = 'active', 'cancelling', 'awaiting', 'lapsed', 'cancelled', 'new'
GRACE = 'grace'
CAN_WORK = (ACTIVE, CANCELLING, GRACE)        # the states in which a handyman is listed and may take new requests
STATE_LABELS = {
    ACTIVE: 'Active', CANCELLING: 'Active, ends at expiry', AWAITING: 'Awaiting payment',
    LAPSED: 'Lapsed', CANCELLED: 'Cancelled', NEW: 'Not subscribed', GRACE: 'In grace period',
}
# CSS class for the status pill (dashboard: approved = green, pending = amber, rejected = red, declined = grey)
STATE_TONES = {ACTIVE: 'approved', CANCELLING: 'pending', AWAITING: 'pending', LAPSED: 'rejected',
               CANCELLED: 'declined', NEW: 'declined', GRACE: 'pending'}

REMINDER_DAYS = (7, 3, 1, 0)          # days before expiry when a reminder is sent


# ------------------------------------------------------------------ settings
def grace_days():
    """Days a handyman can go on working after the paid period ends. The only place that reads the setting."""
    return max(0, int(getattr(settings, 'SUBSCRIPTION_GRACE_DAYS', 7)))


def invoice_days_before():
    """The renewal invoice is issued this many days before the paid period ends."""
    return int(getattr(settings, 'SUBSCRIPTION_INVOICE_DAYS_BEFORE', 7))


def first_due_days():
    """Days to pay the first invoice (and any invoice after a lapse). Nothing is listed until it is paid."""
    return int(getattr(settings, 'SUBSCRIPTION_FIRST_DUE_DAYS', 3))


def _months_of(code, default):
    """The months of a plan, or default for an older invoice whose plan code is empty or no longer exists."""
    try:
        return get_plan(code).months
    except ValidationError:
        return default


def add_months(d, months):
    """The same day `months` later; the day is clamped for short months (31 Jan + 1 month = 28 Feb)."""
    index = d.month - 1 + months
    year, month = d.year + index // 12, index % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def money(amount):
    return f"MUR {amount:,.2f}"


def why_not_invoiced(user):
    """Why this handyman may not get a subscription invoice, or '' when they may. The only place for this rule."""
    from accounts.models import HandymanProfile
    if not user.is_active:
        return 'the account is deactivated'
    if user.is_suspended:
        return 'the account is suspended'
    profile = getattr(user, 'handyman_profile', None)
    if profile is None:
        return 'there is no handyman profile'
    return {HandymanProfile.STATUS_ACTIVE: '',
            HandymanProfile.STATUS_REJECTED: 'the registration was rejected'}.get(
                profile.status, 'the registration is still waiting for approval')


# ------------------------------------------------------------------ models
def _tell_waiting_customers():
    """This handyman can take requests again (bookings/waiting.py)."""
    from bookings.waiting import somebody_may_be_free           # local import avoids a circular import
    somebody_may_be_free()


class HandymanSubscription(models.Model):
    """One per handyman. History is kept by the invoices and receipts."""

    handyman = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='subscription',
                                    limit_choices_to={'role': 'handyman'})
    plan = models.CharField(max_length=30, default=MONTHLY, help_text='The code of a SubscriptionPlan.')
    expires_on = models.DateField(null=True, blank=True, help_text='Last day that is paid for. Empty = never paid.')
    auto_renew = models.BooleanField(default=True, help_text='Off once the handyman cancels.')
    cancelled_at = models.DateTimeField(null=True, blank=True)      # kept when they subscribe again after the end,
                                                                    # until they pay: no grace period before that
    admin_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    emails_failed = 0           # not saved: lets the daily job report emails that could not be sent

    def __str__(self):
        return f"{self.handyman} - {self.plan_name} - {self.state_label}"

    # ---- plan
    @property
    def plan_now(self):
        """The plan as it is today, read once per object. A list page sets it itself: sub.plan_now = plans[sub.plan]."""
        if getattr(self, '_plan_now', None) is None or self._plan_now.code != self.plan:
            self._plan_now = get_plan(self.plan)
        return self._plan_now

    @plan_now.setter
    def plan_now(self, plan):
        self._plan_now = plan

    @property
    def plan_name(self):
        return self.plan_now.name

    @property
    def price(self):
        """What the next invoice will be."""
        return self.plan_now.price

    def next_plan(self):
        """The plan of the next invoice: their own, or the first one on offer when theirs was switched off before
        they ever paid for it. Read now, because the price may have changed since the page was opened."""
        plan = get_plan(self.plan)
        return plan if self._keeps_plan(plan) else default_plan()

    def _paid_list(self):
        """The paid invoices with a period, the last period first."""
        from .models import Invoice
        paid = getattr(self, '_paid_invoices', None)          # set by with_paid_invoices() for a list page
        if paid is None:
            paid = list(self.invoices.filter(status=Invoice.PAID, period_end__isnull=False).order_by('-period_end', '-pk'))
        return paid

    def paid_invoice(self, day=None):
        """The paid invoice of the period that runs on that day (default today). In the grace period: the last one.
        None when nothing was paid, or the day is covered by a free extension. Never a period that has not started."""
        day = day or timezone.localdate()
        begun = [i for i in self._paid_list() if i.period_start is None or i.period_start <= day]
        return (next((i for i in begun if i.period_start and day <= i.period_end), None)
                or next((i for i in begun if self.expires_on and i.period_end == self.expires_on), None))

    def prepaid_invoice(self, day=None):
        """The next period that is already paid for but has not started on that day (default today), or None."""
        day = day or timezone.localdate()
        return next((i for i in reversed(self._paid_list()) if i.period_start and i.period_start > day), None)

    @property
    def paid_plan(self):
        """What the handyman paid for, for the period that runs now: {code, name, price, length}, from the invoice,
        so a plan changed or chosen since does not change it. `until`: its last day, free extensions included: the day
        before the next prepaid period starts, else the last paid day. None when nothing was paid."""
        if getattr(self, '_paid_plan', 0) == 0:
            invoice, prepaid = self.paid_invoice(), self.prepaid_invoice()
            until = prepaid.period_start - timedelta(days=1) if prepaid is not None else self.expires_on
            if invoice is None and self.expires_on is not None:
                invoice = self._last_paid_invoice()             # extended for free: still the plan last paid for
            if invoice is not None:
                months = invoice.plan_months or _months_of(invoice.subscription_plan, self.plan_now.months)
                self._paid_plan = {'code': invoice.subscription_plan or self.plan, 'name': invoice.plan_label,
                                   'price': invoice.total_amount, 'length': type(self.plan_now)(months=months).length,
                                   'until': until}
            elif prepaid is not None:                          # free days from an administrator, before the first paid period
                self._paid_plan = {'code': '', 'name': 'Free period', 'price': None, 'length': '', 'until': until}
            elif self.expires_on is not None:                  # a free period only, never paid: their plan of today
                self._paid_plan = {'code': self.plan, 'name': self.plan_name, 'price': self.price,
                                   'length': self.plan_now.length, 'until': self.expires_on}
            else:
                self._paid_plan = None
        return self._paid_plan

    def _last_paid_invoice(self):
        """The last paid period that has started. A prepaid one says nothing about the plan of today."""
        today = timezone.localdate()
        return next((i for i in self._paid_list() if i.period_start is None or i.period_start <= today), None)

    @property
    def comes_next(self):
        """What follows the period that runs now, when it is another plan or already paid for: {code, name, price,
        length, starts, ends, paid}. A prepaid period comes first; else the plan chosen for the next renewal."""
        prepaid = self.prepaid_invoice()
        if prepaid is not None:
            months = prepaid.plan_months or _months_of(prepaid.subscription_plan, self.plan_now.months)
            return {'code': prepaid.subscription_plan, 'name': prepaid.plan_label, 'price': prepaid.total_amount,
                    'length': type(self.plan_now)(months=months).length, 'starts': prepaid.period_start,
                    'ends': prepaid.period_end, 'paid': True}
        if self.changes_at_renewal:
            return {'code': self.plan, 'name': self.plan_name, 'price': self.price, 'length': self.plan_now.length,
                    'starts': self.expires_on + timedelta(days=1), 'ends': None, 'paid': False}
        return None

    @property
    def changes_at_renewal(self):
        """True when the next invoice is for another plan than the one paid for now (the handyman switched)."""
        paid = self.paid_plan
        return bool(paid and self.auto_renew and paid['code'] != self.plan)

    def refresh_from_db(self, *args, **kwargs):
        self.__dict__.pop('_paid_plan', None)               # worked out again from the invoices
        self.__dict__.pop('_paid_invoices', None)
        return super().refresh_from_db(*args, **kwargs)

    def save(self, *args, **kwargs):
        self.__dict__.pop('_paid_plan', None)
        return super().save(*args, **kwargs)

    def _keeps_plan(self, plan):
        """A plan that is switched off stays with the handymen who already pay for it."""
        return plan.is_active or (plan.code == self.plan and self.expires_on is not None and self.auto_renew)

    # ---- state
    def state_with(self, has_open_invoice, today=None):
        """The state, for a list page that already knows whether there is an unpaid invoice."""
        today = today or timezone.localdate()
        if self.is_paid_on(today):
            return ACTIVE if self.auto_renew else CANCELLING
        if self.has_access_on(today):
            return GRACE
        if not self.auto_renew:
            return CANCELLED
        if has_open_invoice:
            return AWAITING
        return LAPSED if self.expires_on else NEW

    def is_paid_on(self, day):
        return self.expires_on is not None and self.expires_on >= day

    @property
    def access_ends_on(self):
        """The last day they are listed and may take new requests. None when they never paid."""
        if self.expires_on is None:
            return None
        has_grace = self.auto_renew and self.cancelled_at is None
        return self.expires_on + timedelta(days=grace_days()) if has_grace else self.expires_on

    def has_access_on(self, day):
        return self.expires_on is not None and self.access_ends_on >= day

    @staticmethod
    def access_filter(day, prefix=''):
        """has_access_on() as a database filter. Keep the two the same."""
        paid = Q(**{f'{prefix}expires_on__gte': day})
        in_grace = Q(**{f'{prefix}expires_on__gte': day - timedelta(days=grace_days()),
                        f'{prefix}auto_renew': True, f'{prefix}cancelled_at__isnull': True})
        return paid | in_grace

    @property
    def is_active(self):
        """Listed and may take new requests today: paid, or in the grace period."""
        return self.has_access_on(timezone.localdate())

    @property
    def is_paid(self):
        return self.is_paid_on(timezone.localdate())

    @property
    def in_grace(self):
        return self.is_active and not self.is_paid

    @property
    def days_left(self):
        """Days until the last paid day (0 = last day is today). None when today is not paid for."""
        return (self.expires_on - timezone.localdate()).days if self.is_paid else None

    @property
    def grace_days_left(self):
        """Days until the last day of the grace period (0 = today). None outside it."""
        return (self.access_ends_on - timezone.localdate()).days if self.in_grace else None

    @property
    def open_invoice(self):
        return self.invoices.filter(status='issued').first()

    @property
    def state(self):
        return self.state_with(self.open_invoice is not None)

    @property
    def state_label(self):
        return STATE_LABELS[self.state]

    @property
    def state_tone(self):
        return STATE_TONES[self.state]

    # ---- who may act
    def _check_actor(self, by):
        """by=None is the system (the daily job). Otherwise an administrator or the handyman themselves."""
        if by is None or getattr(by, 'role', None) == 'admin' or by.pk == self.handyman_id:
            return
        raise ValidationError("You cannot manage this subscription.")

    @classmethod
    def for_handyman(cls, user):
        if getattr(user, 'role', None) != 'handyman':
            raise ValidationError("Only handymen can subscribe.")
        subscription = cls.objects.filter(handyman=user).first()
        if subscription is None:
            subscription, _ = cls.objects.get_or_create(handyman=user, defaults={'plan': default_plan().code})
        return subscription

    # ---- invoices
    def issue_invoice(self, by=None, due_date=None):
        """Issue the invoice for the next paid period (the current plan)."""
        from .models import DocumentCounter, Invoice, default_payment_instructions
        self._check_actor(by)
        blocked = why_not_invoiced(self.handyman)
        if blocked:
            raise ValidationError(f"No subscription invoice can be issued: {blocked}.")
        if not self.auto_renew:
            raise ValidationError("This subscription is cancelled. Subscribe again to continue.")
        if self.open_invoice is not None:
            raise ValidationError("An invoice for this subscription is already awaiting payment.")
        if due_date is None:
            due_date = self.due_date_on(timezone.localdate())
        with transaction.atomic():
            plan = self.next_plan()
            if plan.code != self.plan:
                self.plan = plan.code
                self.save(update_fields=['plan', 'updated_at'])
            invoice = Invoice(
                invoice_type=Invoice.SUBSCRIPTION, subscription=self, subscription_plan=plan.code,
                plan_name=plan.name, plan_months=plan.months,
                total_amount=plan.price, reason=f"{plan.name} subscription",
                payment_instructions=default_payment_instructions(), due_date=due_date, issued_by=by,
            )
            invoice.number = DocumentCounter.next_number(Invoice.PREFIXES[Invoice.SUBSCRIPTION])
            invoice.save()
        _notify(self, f"invoice:{invoice.number}",
                f"Subscription invoice {invoice.number}",
                f"Your HandyConnect subscription invoice {invoice.number} ({plan.name} plan) for "
                f"{money(invoice.total_amount)} is ready. Pay by {invoice.due_date:%d/%m/%Y}.\n\n"
                f"{invoice.payment_instructions}")
        return invoice

    def due_date_on(self, today):
        """The deadline of an invoice issued on that day: the last day before they would lose access."""
        if self.is_paid_on(today):
            return self.expires_on
        return self.access_ends_on if self.has_access_on(today) else today + timedelta(days=first_due_days())

    def subscribe(self, plan, by=None):
        """Choose a plan. Returns the invoice to pay, or None if the new plan simply starts at the next renewal."""
        self._check_actor(by)
        chosen = get_plan(plan)                             # rejects an unknown plan
        if not self._keeps_plan(chosen):
            raise ValidationError(f"The {chosen.name} plan is no longer offered. Choose another plan.")
        with transaction.atomic():
            if not self.auto_renew:                         # subscribing again after a cancellation
                self.auto_renew = True
                if self.is_paid:                            # after the end it stays: no grace period until they pay
                    self.cancelled_at = None
            invoice = self.open_invoice
            if invoice is not None and invoice.subscription_plan != plan:
                if invoice.payments.exists():
                    raise ValidationError("A payment is already being processed for the open invoice. "
                                          "Ask the administrator to cancel it first.")
                invoice.status = invoice.CANCELLED          # replaced by an invoice for the new plan
                invoice.save(update_fields=['status'])
                invoice = None
            self.plan = plan
            self.save()
            if invoice is not None:
                return invoice
            if self.is_paid and self.days_left > invoice_days_before():
                return None                                 # already covered; the plan applies from the next renewal
            return self.issue_invoice(by=by)

    def cancel(self, by=None):
        """Stop renewing. No refund; access continues until expires_on. Cancelling in the grace period ends it."""
        self._check_actor(by)
        if not self.auto_renew:
            raise ValidationError("This subscription is already cancelled.")
        invoice = self.open_invoice
        if invoice is not None and invoice.pending_payments.exists():
            # Cancelling would cancel the invoice and leave the reported transfer unanswered
            raise ValidationError(f"You reported a transfer for invoice {invoice.number}. Wait until the administrator "
                                  "confirms it, then cancel.")
        with transaction.atomic():
            self.auto_renew, self.cancelled_at = False, timezone.now()
            self.save()
            invoice = self.open_invoice
            if invoice is not None:
                invoice.status = invoice.CANCELLED
                invoice.save(update_fields=['status'])

    def activate_after_payment(self, plan=None, months=None):
        """Called when a subscription invoice is cleared. Returns (first day, last day) now covered.
        months: the length the handyman paid for, copied on the invoice. The plan itself may be different by now."""
        today = timezone.localdate()
        plan = plan or self.plan
        months = months or get_plan(plan).months
        # In the grace period too the new period starts right after the old one, so the extra days are not free
        start = self.expires_on + timedelta(days=1) if self.has_access_on(today) else today
        end = add_months(start, months) - timedelta(days=1)
        self.expires_on, self.plan = end, plan
        if self.auto_renew:
            self.cancelled_at = None
        self.save()
        _tell_waiting_customers()
        _notify(self, f"paid:{end}", "Your subscription is active",
                f"Your payment was cleared. You are listed in search and can take new requests until {end:%d/%m/%Y}.")
        return start, end

    def admin_extend(self, by, days):
        """Free extension by an administrator, for example as a goodwill gesture."""
        if getattr(by, 'role', None) != 'admin':
            raise ValidationError("Only an administrator can extend a subscription.")
        if not 1 <= days <= 366:
            raise ValidationError("Extend by between 1 and 366 days.")
        today = timezone.localdate()
        base = self.expires_on if self.is_paid_on(today) else today - timedelta(days=1)
        self.expires_on = base + timedelta(days=days)
        stamp = f"{today:%d/%m/%Y}: extended by {days} days by {by.get_username()} (now valid until {self.expires_on:%d/%m/%Y})."
        self.admin_note = f"{self.admin_note}\n{stamp}".strip()
        self.save()
        _tell_waiting_customers()


class SubscriptionReminder(models.Model):
    """A message sent to a handyman. `kind` makes each one go out only once."""

    subscription = models.ForeignKey(HandymanSubscription, on_delete=models.CASCADE, related_name='reminders')
    kind = models.CharField(max_length=80)
    subject = models.CharField(max_length=160)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['subscription', 'kind'], name='one_reminder_per_kind')]

    def __str__(self):
        return f"{self.subscription.handyman}: {self.subject}"


def _bell(user, title, message, url=''):
    """Show a message in the user's bell menu (the notifications app). Long messages are shortened to the
    first paragraph; the full text, with the payment instructions, stays on the Billing page."""
    from notifications.services import notify_user
    return notify_user(user, 'other', title[:150], message.split('\n\n')[0],
                       url=url or reverse('payments:my_subscription'))


def _notify(subscription, kind, subject, message):
    """Send a message once per kind: save it (shown on Billing), show it in the handyman's bell and
    email it."""
    reminder, created = SubscriptionReminder.objects.get_or_create(
        subscription=subscription, kind=kind, defaults={'subject': subject, 'message': message})
    if created:
        _bell(subscription.handyman, subject, message)
        if subscription.handyman.email:     # only after the surrounding database transaction has really been saved
            transaction.on_commit(lambda: _email(subscription, subject, message))
    return created


def _email(subscription, subject, message):
    """Email a message that is already saved. A mail problem is logged and never undoes the invoice."""
    try:
        send_mail(subject, message, None, [subscription.handyman.email])
    except Exception:
        subscription.emails_failed += 1
        logger.exception('Could not email "%s" to handyman %s', subject, subscription.handyman_id)


# ------------------------------------------------------------------ the daily job
def run_daily(today=None, dry_run=False):
    """Issue the invoices and send the reminders that are due. Returns a summary: counts, and 'lines' to print.

    Each handyman has their own transaction, so a problem with one is logged and the others go on.
    dry_run: only report what would happen. Nothing is written or sent."""
    today = today or timezone.localdate()
    summary = {'subscriptions_created': 0, 'invoices_issued': 0, 'messages_sent': 0, 'emails_failed': 0,
               'not_eligible': 0, 'failed': 0, 'lines': []}
    handymen = get_user_model().objects.filter(role='handyman').order_by('pk').values_list('pk', 'username')
    for pk, username in list(handymen):
        try:
            result = _preview(pk, today) if dry_run else _run_one_safely(pk, today)
        except Exception as error:
            logger.exception('The daily subscription job failed for handyman %s (%s)', pk, username)
            summary['failed'] += 1
            summary['lines'].append(f'{username}: FAILED ({type(error).__name__}). Nothing was saved for this handyman.')
            continue
        for key in ('subscriptions_created', 'invoices_issued', 'messages_sent', 'emails_failed', 'not_eligible'):
            summary[key] += result[key]
        summary['lines'] += [f'{username}: {line}' for line in result['lines']]
    return summary


def _run_one_safely(pk, today):
    """A second run at the same moment can win the race: the database then refuses our copy (one open invoice per
    subscription) or is busy. Our changes are undone, and the next try finds the work already done."""
    for wait in (0.1, 0.3, 1):
        try:
            return _run_one(pk, today)
        except (IntegrityError, OperationalError):
            time.sleep(wait)
    return _run_one(pk, today)                              # a real problem: let run_daily report it


def _result(**values):
    return {'subscriptions_created': 0, 'invoices_issued': 0, 'messages_sent': 0, 'emails_failed': 0,
            'not_eligible': 0, 'lines': [], **values}


def _run_one(pk, today):
    """Everything that is due today for one handyman: all of it is saved, or none of it."""
    with transaction.atomic():
        # Read again inside the transaction: the account may have changed since the list was made
        user = get_user_model().objects.select_related('handyman_profile').get(pk=pk)
        if why_not_invoiced(user):
            return _result(not_eligible=1)
        created = not HandymanSubscription.objects.filter(handyman=user).exists()
        HandymanSubscription.for_handyman(user)
        subscription = HandymanSubscription.objects.select_for_update().get(handyman=user)
        subscription.handyman = user
        done = _result(subscriptions_created=int(created))
        messages_before = subscription.reminders.count()
        due_date = _invoice_due(subscription, today, subscription.open_invoice)
        if due_date:
            invoice = subscription.issue_invoice(by=None, due_date=due_date)
            done['invoices_issued'] = 1
            done['lines'].append(f'invoice {invoice.number} issued, {money(invoice.total_amount)}, due {due_date:%d/%m/%Y}')
        reminder = _reminder_due(subscription, today)
        invoice = subscription.open_invoice
        if reminder and invoice is not None:
            kind, subject, text = reminder
            if _notify(subscription, kind, subject,
                       f'{text}\n\nInvoice {invoice.number}: {money(invoice.total_amount)}, due '
                       f'{invoice.due_date:%d/%m/%Y}. {invoice.payment_instructions}'):
                done['lines'].append(f'reminder sent, "{subject}"')
        done['messages_sent'] = subscription.reminders.count() - messages_before
    # The emails go out when the block above is saved
    done['emails_failed'] = subscription.emails_failed
    if subscription.emails_failed:
        done['lines'].append(f'{subscription.emails_failed} email(s) could not be sent. The message is still in the '
                             "handyman's notifications")
    return done


def _preview(pk, today):
    """What _run_one would do. It only reads."""
    user = get_user_model().objects.select_related('handyman_profile').get(pk=pk)
    subscription = HandymanSubscription.objects.filter(handyman=user).first()
    invoice = subscription.open_invoice if subscription else None
    blocked = why_not_invoiced(user)
    if blocked:
        lines = [f'skipped, {blocked}']
        if invoice is not None:         # sent before this rule existed, or before the account was blocked
            lines.append(f'has unpaid invoice {invoice.number} ({money(invoice.total_amount)}) from before. It is left '
                         'as it is: an administrator can decide what to do with it')
        return _result(not_eligible=1, lines=lines)
    would = _result(subscriptions_created=int(subscription is None))
    subscription = subscription or HandymanSubscription(handyman=user, plan=default_plan().code)
    due_date = _invoice_due(subscription, today, invoice)
    if due_date:
        would.update(invoices_issued=1, messages_sent=1)
        would['lines'].append(f'would get an invoice of {money(subscription.next_plan().price)}, due {due_date:%d/%m/%Y}')
    reminder = _reminder_due(subscription, today)
    if reminder and (invoice is not None or due_date) and not subscription.reminders.filter(kind=reminder[0]).exists():
        would['messages_sent'] += 1
        would['lines'].append(f'would get the reminder "{reminder[1]}"')
    return would


def _invoice_due(subscription, today, open_invoice):
    """The date to pay by when a new invoice is needed today, else None."""
    if not subscription.auto_renew:
        return None                                         # cancelled: no more invoices
    if open_invoice is not None:
        return None                                         # one is already waiting to be paid
    if subscription.is_paid_on(today) and (subscription.expires_on - today).days > invoice_days_before():
        return None                                         # too early
    return subscription.due_date_on(today)


def _reminder_due(subscription, today):
    """(kind, subject, text) of the reminder that fits today, else None. `kind` makes it go out only once.

    The stages are REMINDER_DAYS. When the job missed a day, the stage that was passed last is still due: with
    2 days left that is the 3-day reminder, and its text says 2 days."""
    if not subscription.auto_renew or subscription.expires_on is None:
        return None
    ends = subscription.expires_on
    if not subscription.has_access_on(today):
        return (f'lapsed:{ends}', 'Your HandyConnect subscription has lapsed',
                f'Your subscription ended on {ends:%d/%m/%Y}. You are hidden from search and cannot take new requests '
                'until you pay. You can still finish the jobs you already have.')
    last = subscription.access_ends_on
    if not subscription.is_paid_on(today):
        if last == today:
            return (f'grace-last:{ends}', 'Last day to renew your HandyConnect subscription',
                    'Today is the last day of your grace period. From tomorrow you are hidden from search and cannot '
                    'take new requests until you pay.')
        return (f'grace:{ends}', 'Your HandyConnect subscription needs a payment',
                f'Your subscription ended on {ends:%d/%m/%Y}. You can go on working as usual until {last:%d/%m/%Y}. '
                'Pay before then to stay listed. The new period starts right after the old one.')
    days_left = (ends - today).days
    stages = [days for days in REMINDER_DAYS if days >= days_left]
    if not stages:
        return None
    when = 'today' if days_left == 0 else f"in {days_left} day{'s' if days_left != 1 else ''}"
    after = (f'If it is not paid by then, you have until {last:%d/%m/%Y} before you are hidden from search and cannot '
             'take new requests.' if last > ends else
             'After that you are hidden from search and cannot take new requests.')
    return (f'expiring:{min(stages)}:{ends}', f'Your HandyConnect subscription ends {when}',
            f'Your subscription ends {when}. Please renew. {after}')


# ------------------------------------------------------------------ helpers for the rest of the site
def has_active_subscription(user):
    """True for a handyman who may take new requests today: paid, or in the grace period."""
    if getattr(user, 'role', None) != 'handyman' or not user.is_authenticated:
        return False
    return HandymanSubscription.objects.filter(HandymanSubscription.access_filter(timezone.localdate()), handyman=user).exists()


def subscribed_handymen():
    """Handymen who may be listed in search and offered new requests."""
    return get_user_model().objects.filter(
        HandymanSubscription.access_filter(timezone.localdate(), prefix='subscription__'), role='handyman', is_active=True)


def with_paid_invoices(subscriptions):
    """The subscriptions, each with its paid invoices loaded, all in one query (for paid_plan on a list page)."""
    from .models import Invoice
    subscriptions = list(subscriptions)
    paid = {sub.pk: [] for sub in subscriptions}
    for invoice in (Invoice.objects.filter(subscription__in=subscriptions, status=Invoice.PAID, period_end__isnull=False)
                    .order_by('-period_end', '-pk')):
        paid[invoice.subscription_id].append(invoice)
    for sub in subscriptions:
        sub._paid_invoices = paid[sub.pk]
    return subscriptions


def subscribers_per_plan():
    """{plan code: handymen who can work today and whose period runs on this plan}. A handyman who chose another plan
    for the next renewal counts for the plan paid for now: renewals_per_plan() counts the switch."""
    counts = {}
    for sub in with_paid_invoices(HandymanSubscription.objects.filter(handyman__in=subscribed_handymen())):
        code = (sub.paid_plan or {'code': sub.plan})['code']
        counts[code] = counts.get(code, 0) + 1
    return counts


def renewals_per_plan():
    """{plan code: handymen who renew on it next time, coming from another plan}."""
    counts = {}
    for sub in with_paid_invoices(HandymanSubscription.objects.filter(handyman__in=subscribed_handymen(), auto_renew=True)):
        if sub.changes_at_renewal:
            counts[sub.plan] = counts.get(sub.plan, 0) + 1
    return counts


def subscription_required(view):
    """For views where a handyman takes on NEW work (accepting a request). Work already accepted is not affected."""
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if getattr(request.user, 'role', None) == 'handyman' and not has_active_subscription(request.user):
            messages.error(request, 'Your subscription is not active. Subscribe to take new requests.')
            return redirect('payments:my_subscription')
        return view(request, *args, **kwargs)
    return wrapper
