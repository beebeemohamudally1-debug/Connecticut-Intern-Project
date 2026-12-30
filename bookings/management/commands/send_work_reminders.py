from django.core.management.base import BaseCommand

from bookings.reminders import days_before, send_work_reminders


class Command(BaseCommand):
    help = ('Remind the customer and the handyman before the work date (once per request and date). '
            'How early: settings.WORK_REMINDER_DAYS_BEFORE (default 1).')

    def handle(self, *args, **options):
        sent = send_work_reminders()
        for sr, day in sent:
            self.stdout.write(f'Reminded about {sr.reference} (work on {day:%d/%m/%Y}).')
        self.stdout.write(self.style.SUCCESS(f'{len(sent)} work reminder(s) sent ({days_before()} day(s) ahead).'))
