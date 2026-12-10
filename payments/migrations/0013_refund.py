import decimal

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0012_merge_20261208_1213"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Refund",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("kind", models.CharField(choices=[("refund", "Refund"), ("credit", "Credit")], default="refund", max_length=10)),
                ("reason", models.CharField(
                    choices=[("cancelled_job", "Cancelled paid job"), ("dispute", "Dispute outcome"),
                             ("unused_materials", "Unused materials"), ("overpayment", "Overpayment"),
                             ("other", "Other")], max_length=20)),
                ("amount", models.DecimalField(
                    decimal_places=2, max_digits=10,
                    validators=[django.core.validators.MinValueValidator(decimal.Decimal("0.01"))])),
                ("status", models.CharField(
                    choices=[("pending", "Being processed"), ("completed", "Completed"), ("cancelled", "Cancelled")],
                    default="pending", max_length=10)),
                ("note", models.TextField(blank=True)),
                ("reference", models.CharField(blank=True, max_length=60)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("completed_by", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+",
                    to=settings.AUTH_USER_MODEL)),
                ("created_by", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="refunds_recorded",
                    to=settings.AUTH_USER_MODEL)),
                ("invoice", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="refunds", to="payments.invoice")),
                ("payment", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="refunds",
                    to="payments.invoicepayment")),
            ],
            options={"ordering": ["-created_at", "-pk"]},
        ),
    ]