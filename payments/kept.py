"""Money of a cancelled request that is not refunded, and why. The rules are in bookings/cancellation.py.

A Refund says what goes back to the customer. A KeptAmount says what does not, so every rupee on the invoice has a
reason and nobody has to guess later."""
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q


class KeptAmount(models.Model):
    FEE, MATERIALS, DECISION = 'fee', 'materials', 'decision'
    KIND_CHOICES = [(FEE, 'Processing fee'), (MATERIALS, 'Materials already bought'),
                    (DECISION, 'Decided by an administrator')]

    invoice = models.ForeignKey('payments.Invoice', on_delete=models.CASCADE, related_name='kept_amounts')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    # Empty = not known yet. Materials: the receipts are not all reviewed; the last review fills it and creates the refund.
    # Fee: the visit passed and nobody clocked in; an administrator refunds or keeps it (bookings/cancellation.py).
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')              # empty = the system, from the rules
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']
        constraints = [models.UniqueConstraint(fields=['invoice', 'kind'], condition=~Q(kind='decision'),
                                               name='one_kept_amount_per_invoice_and_rule')]

    def __str__(self):
        return f'{self.invoice.number}: {self.get_kind_display()} {self.amount}'

    @property
    def waits_for_receipts(self):
        return self.amount is None and self.kind == self.MATERIALS


def kept_on(invoice):
    """MUR kept on an invoice so far (reads the prefetch when there is one)."""
    return sum((k.amount for k in invoice.kept_amounts.all() if k.amount is not None), Decimal('0'))


class Bought:
    """The materials bought for some job invoices: what the customer pays of them, and whether a review is missing."""

    def __init__(self, sr, invoices):
        from .models import MaterialReceipt                    # local import: models.py loads this file
        quotations = {pk for i in invoices for pk in (i.labour_quotation_id, i.material_quotation_id) if pk}
        self.receipts = list(MaterialReceipt.objects.filter(
            purchase_request__request=sr, purchase_request__quotation__in=quotations).order_by('pk'))
        total = lambda *states: sum((r.amount_spent for r in self.receipts if r.status in states), Decimal('0'))
        self.waiting = any(r.status == MaterialReceipt.SUBMITTED for r in self.receipts)
        self.spent = total(MaterialReceipt.SUBMITTED, MaterialReceipt.APPROVED)
        self.accepted = sum((i.materials_amount for i in invoices), Decimal('0'))     # what the customer agreed to
        self.charged = min(total(MaterialReceipt.APPROVED), self.accepted)            # never more than that
        self.at_most = min(self.spent, self.accepted)


def open_fee(invoice):
    """The processing fee an administrator still has to decide on: a review of receipts never refunds it."""
    if any(k.kind == KeptAmount.FEE and k.amount is None for k in invoice.kept_amounts.all()):
        return min(invoice.processing_fee, invoice.refundable)
    return Decimal('0')


def share(amount, invoices, limits):
    """Split an amount over the invoices, first to last, never more than each one's limit: {invoice pk: MUR}."""
    parts = {}
    for invoice in invoices:
        parts[invoice.pk] = min(amount, limits[invoice.pk])
        amount -= parts[invoice.pk]
    return parts
