"""Cash is no longer a payment method (spec contract C4): older cash rows become bank transfers.

Needs 0016_completion_and_payouts (the schema migration of this change, made with
`python manage.py makemigrations payments -n completion_and_payouts`)."""
from django.db import migrations


def cash_to_bank_transfer(apps, schema_editor):
    for model_name in ('Payment', 'InvoicePayment', 'HandymanPayout'):
        apps.get_model('payments', model_name).objects.filter(method='cash').update(method='bank_transfer')


class Migration(migrations.Migration):

    dependencies = [('payments', '0016_completion_and_payouts')]

    operations = [
        migrations.RunPython(cash_to_bank_transfer, migrations.RunPython.noop),
    ]
