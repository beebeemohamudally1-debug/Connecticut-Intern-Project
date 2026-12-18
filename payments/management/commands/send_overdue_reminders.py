from django.core.management.base import BaseCommand

from payments.overdue import remind_overdue


class Command(BaseCommand):
    help = 'Remind customers of invoices that are past their due date (once per invoice) and tell the admins.'

    def handle(self, *args, **options):
        reminded = remind_overdue()
        for invoice in reminded:
            self.stdout.write(f'Reminded the customer about {invoice.number} (due {invoice.due_date:%d/%m/%Y}).')
        self.stdout.write(self.style.SUCCESS(f'{len(reminded)} overdue invoice(s) reminded.'))
