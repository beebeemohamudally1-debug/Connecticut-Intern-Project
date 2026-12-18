"""Expire sent quotations the customer did not answer by their validity date (spec 2.10).

Run it every day:   python manage.py expire_quotations
Running it again never expires the same quotation twice."""
from django.core.management.base import BaseCommand

from payments.expiry import expire_quotations


class Command(BaseCommand):
    help = "Expire sent quotations whose validity date has passed."

    def handle(self, *args, **options):
        expired = expire_quotations()
        self.stdout.write(f"{len(expired)} quotation(s) expired.")
