from decimal import Decimal

from django.conf import settings
from django.db import migrations

FIRST_PLANS = [
    # code, name, months, setting that may hold today's price, its default, description
    ("monthly", "Monthly", 1, "SUBSCRIPTION_MONTHLY_FEE", "1500.00", "Pay month by month."),
    ("yearly", "Yearly", 12, "SUBSCRIPTION_YEARLY_FEE", "15300.00", "One payment for the whole year."),
]


def create_plans_and_fill_invoices(apps, schema_editor):
    """The two plans that were fixed in the code become rows, at today's prices. Every subscription invoice that
    exists gets its own copy of the plan's name and length."""
    Plan = apps.get_model("payments", "SubscriptionPlan")
    Invoice = apps.get_model("payments", "Invoice")
    for order, (code, name, months, setting, default, description) in enumerate(FIRST_PLANS, start=1):
        price = Decimal(str(getattr(settings, setting, default)))
        Plan.objects.get_or_create(code=code, defaults={
            "name": name, "months": months, "price": price, "description": description, "sort_order": order})
        Invoice.objects.filter(invoice_type="subscription", subscription_plan=code, plan_name="").update(
            plan_name=name, plan_months=months)


class Migration(migrations.Migration):

    dependencies = [("payments", "0021_subscription_plans")]

    operations = [migrations.RunPython(create_plans_and_fill_invoices, migrations.RunPython.noop)]
