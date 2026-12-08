# Several bank transfers per invoice, with one receipt for each confirmed transfer.
#
# Existing data: every invoice that was paid before this change was paid in ONE transfer, so its single
# InvoicePayment stays as it is (including a method of 'cash' on old rows) and its single Receipt now
# records that amount with nothing left to pay. The older per-quotation Payment rows are not touched,
# so the same historical transfer is still counted only once.

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def fill_receipt_amounts(apps, schema_editor):
    Receipt = apps.get_model('payments', 'Receipt')
    for receipt in Receipt.objects.select_related('payment'):
        receipt.amount = receipt.payment.amount
        receipt.balance_after = 0
        receipt.save(update_fields=['amount', 'balance_after'])


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0007_penalty"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="invoicepayment",
            name="proof",
            field=models.FileField(
                blank=True,
                upload_to="transfers/",
                validators=[
                    django.core.validators.FileExtensionValidator(
                        ["jpg", "jpeg", "png", "pdf"]
                    )
                ],
            ),
        ),
        migrations.AddField(
            model_name="invoicepayment",
            name="submitted_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="invoicepayment",
            name="token",
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="receipt",
            name="amount",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=10),
        ),
        migrations.AddField(
            model_name="receipt",
            name="balance_after",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=10),
        ),
        migrations.AlterField(
            model_name="invoicepayment",
            name="invoice",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="payments",
                to="payments.invoice",
            ),
        ),
        migrations.AlterField(
            model_name="invoicepayment",
            name="method",
            field=models.CharField(
                choices=[("cash", "Cash"), ("bank_transfer", "Bank transfer")],
                default="bank_transfer",
                max_length=15,
            ),
        ),
        migrations.AlterField(
            model_name="invoicepayment",
            name="recorded_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="invoice_payments_recorded",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="invoicepayment",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Awaiting verification"),
                    ("cleared", "Confirmed"),
                    ("closed", "Closed"),
                ],
                default="pending",
                max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name="receipt",
            name="invoice",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="receipts",
                to="payments.invoice",
            ),
        ),
        migrations.AddConstraint(
            model_name="invoicepayment",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("status", "cleared"), models.Q(("reference", ""), _negated=True)
                ),
                fields=("invoice", "reference"),
                name="one_confirmed_payment_per_bank_reference",
            ),
        ),
        migrations.RunPython(fill_receipt_amounts, migrations.RunPython.noop),
    ]