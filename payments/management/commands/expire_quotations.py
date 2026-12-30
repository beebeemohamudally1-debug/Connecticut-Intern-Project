"""Expire Service Quotations the customer did not answer by their validity date. The handyman is released and the
customer can choose another one, the same as after a decline.

Run it every day, like send_overdue_reminders:   python manage.py expire_quotations
Running it again never expires or notifies twice. It also reopens requests left stuck by a quotation that was
declined before declining reopened the request."""
from django.core.management.base import BaseCommand

from payments.quotations import expire_quotations, reopen_stuck_requests


class Command(BaseCommand):
    help = 'Expire unanswered quotations past their validity date and reopen their requests.'

    def handle(self, *args, **options):
        expired = expire_quotations()
        for quotation in expired:
            self.stdout.write(f'Expired {quotation.number} (valid until {quotation.valid_until:%d/%m/%Y}).')
        stuck = reopen_stuck_requests()
        for service_request in stuck:
            self.stdout.write(f'Reopened {service_request.reference} (its quotation was declined earlier).')
        self.stdout.write(self.style.SUCCESS(f'{len(expired)} quotation(s) expired, {len(stuck)} request(s) reopened.'))
