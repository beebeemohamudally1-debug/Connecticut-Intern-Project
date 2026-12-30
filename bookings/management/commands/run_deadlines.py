from django.core.management.base import BaseCommand, CommandError

from bookings.deadlines import run_deadlines


class Command(BaseCommand):
    help = ('Remind handymen who accepted a request and sent no quotation, then give the request to somebody else. '
            'The days are on the Settings page, tab "Time limits".')

    def handle(self, *args, **options):
        done = run_deadlines()
        for step, text in (('reminded', 'the handyman was reminded'), ('released', 'no quotation in time, handyman released'),
                           ('admin', 'inspection visit not marked, administrators told')):
            for reference in done[step]:
                self.stdout.write(f'{reference}: {text}.')
        self.stdout.write(self.style.SUCCESS(
            f"{len(done['reminded'])} reminder(s), {len(done['released'])} release(s), {len(done['admin'])} for the administrators."))
        if done['failed']:
            raise CommandError('Not done: ' + '; '.join(done['failed']))
