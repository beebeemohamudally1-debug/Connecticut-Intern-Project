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
    # Empty: the handyman's receipts are not all reviewed yet. The last review fills it and creates the refund.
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
        return self.amount is None


def kept_on(invoice):
    """MUR kept on an invoice so far (reads the prefetch when there is one)."""
    return sum((k.amount for k in invoice.kept_amounts.all() if k.amount is not None), Decimal('0'))
