from django.core.management.base import BaseCommand

from bookings.unanswered import reminder_hours, response_hours, send_unanswered_reminders


class Command(BaseCommand):
    help = ('Remind handymen of requests they have not answered, then tell the customer to choose another. '
            'Hours: settings.UNANSWERED_REMINDER_HOURS (default 12) and settings.HANDYMAN_RESPONSE_HOURS (24).')

    def handle(self, *args, **options):
        reminded, returned = send_unanswered_reminders()
        for sr in reminded:
            self.stdout.write(f'Reminded the handyman about {sr.reference}.')
        for sr in returned:
            self.stdout.write(f'{sr.reference} was not answered; the customer was told.')
        self.stdout.write(self.style.SUCCESS(
            f'{len(reminded)} reminder(s) after {reminder_hours()}h, {len(returned)} request(s) returned after {response_hours()}h.'))
