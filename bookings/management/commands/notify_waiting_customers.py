from django.core.management.base import BaseCommand

from bookings.waiting import notify_waiting_customers


class Command(BaseCommand):
    help = 'Tell customers who asked for it that a handyman can take their request now. Each one is told once.'

    def handle(self, *args, **options):
        told = notify_waiting_customers()
        for sr in told:
            self.stdout.write(f'{sr.reference}: the customer was told that a handyman is available.')
        self.stdout.write(self.style.SUCCESS(f'{len(told)} customer(s) told.'))
