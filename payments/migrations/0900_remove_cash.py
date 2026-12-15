"""Cash is no longer a payment method (spec contract C4): older cash rows become bank transfers.

The dependency is the newest payments migration that comes before this one, so the file works whatever
the earlier migrations are called. Run `python manage.py makemigrations` afterwards for the field choices."""
import os
import re

from django.db import migrations, models


def _previous_migration():
    here = os.path.dirname(os.path.abspath(__file__))
    mine = os.path.splitext(os.path.basename(__file__))[0]
    names = sorted(name[:-3] for name in os.listdir(here) if re.match(r'^\d{4}_.*\.py$', name))
    return [name for name in names if name < mine][-1]


def cash_to_bank_transfer(apps, schema_editor):
    for model_name in ('Payment', 'InvoicePayment', 'HandymanPayout'):
        apps.get_model('payments', model_name).objects.filter(method='cash').update(method='bank_transfer')


class Migration(migrations.Migration):

    dependencies = [('payments', _previous_migration())]

    operations = [
        migrations.RunPython(cash_to_bank_transfer, migrations.RunPython.noop),
    ]
