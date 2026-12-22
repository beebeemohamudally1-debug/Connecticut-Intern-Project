"""Make one new demo request at a chosen stage, to try cancelling, withdrawing, reassigning and the performance
pages without clicking through the whole job each time. Local testing only: it works with the demo accounts.

    python manage.py demo_job paid
    python manage.py demo_job booked --handyman demo_alex

Stages: accepted (no quotation yet), invoiced (quotation accepted, nothing paid), reported (the customer reported a
transfer), paid (in full), booked (a visit in 2 days), started (clocked in), done (completed today)."""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import User
from bookings import services
from bookings.models import ServiceRequest
from jobs.models import Job, TimeLog
from payments import auto_invoice
from payments.models import InvoicePayment, Quotation
from payments.quotations import submit_service_quotation

STAGES = ['accepted', 'invoiced', 'reported', 'paid', 'booked', 'started', 'done']


class Command(BaseCommand):
    help = 'Create one demo request at a chosen stage (local testing only).'

    def add_arguments(self, parser):
        parser.add_argument('stage', choices=STAGES)
        parser.add_argument('--customer', default='demo_aisha')
        parser.add_argument('--handyman', default='demo_marcus')

    def user(self, username, role):
        user = User.objects.filter(username=username, role=role).first()
        if user is None or not username.startswith('demo_'):
            raise CommandError(f'{username} is not a demo {role}. Run "python manage.py seed_demo" first.')
        return user

    @transaction.atomic
    def handle(self, *args, stage, customer, handyman, **options):
        if not settings.DEBUG:
            raise CommandError('This command is for local testing only (DEBUG must be on).')
        customer, handyman = self.user(customer, 'customer'), self.user(handyman, 'handyman')
        admin = User.objects.filter(role='admin', is_staff=True, is_active=True).order_by('pk').first()
        today, upto = timezone.localdate(), STAGES.index(stage)
        if admin is None:
            raise CommandError('There is no administrator.')
        sr = ServiceRequest.objects.create(
            customer=customer, chosen_handyman=handyman, service_category='Kitchen tap repair',     # not a catalogue name, so every demo handyman can take it over
            problem_description='Leaking kitchen tap\n\nThe tap drips all day and the cupboard below is wet.',
            service_address='25 Royal Road, Rose Hill', contact_name=customer.get_full_name(), contact_phone='5712 3344',
            preferred_date=today + timedelta(days=3), preferred_slot='morning', materials_provider='handyman',
            status=ServiceRequest.STATUS_SUBMITTED)
        offer = services.send_request(sr)
        services.respond_to_assignment(offer, handyman, True)
        sr.refresh_from_db()
        if upto >= STAGES.index('invoiced'):
            quotation = submit_service_quotation(
                handyman, sr, work_to_do='Remove the old kitchen tap, fit the new mixer tap and test for leaks',
                parts_or_areas='Kitchen sink', labour_amount='1200',
                materials=[{'description': 'Mixer tap', 'quantity': 1, 'unit_price': '850'},
                           {'description': 'Flexible hose', 'quantity': 2, 'unit_price': '120'}])
            if quotation.status == Quotation.HELD:          # a quotation check stopped it
                quotation.send()
            quotation.accept(customer)
            invoice = auto_invoice.issue_if_ready(sr)
        if stage == 'reported':
            InvoicePayment.objects.create(invoice=invoice, amount=invoice.total_amount, date_received=today,
                                          reference=f'DEMO-{invoice.number}', status=InvoicePayment.PENDING, submitted_by=customer)
        if upto >= STAGES.index('paid'):
            invoice.confirm_payment(admin, amount=invoice.total_amount, date_received=today, reference=f'DEMO-{invoice.number}')
        if upto >= STAGES.index('booked'):
            visit = self.book(sr, handyman, admin, customer)
            job = Job.objects.get(service_request=sr, status=Job.ASSIGNED)
        if upto >= STAGES.index('started'):
            self.work(sr, job, visit, done=stage == 'done')
        self.stdout.write(self.style.SUCCESS(
            f'{sr.reference} is {stage}: {customer.get_full_name()} asked, {handyman.get_full_name()} accepted.'))

    def book(self, sr, handyman, admin, customer):
        """The first free slot from the day after tomorrow."""
        for days in range(2, 60):
            day = timezone.localdate() + timedelta(days=days)
            for slot in ('morning', 'afternoon'):
                if not handyman.appointments.filter(appointment_date=day, time_slot=slot, status='confirmed').exists():
                    visit = services.create_appointment_proposal(
                        service_request=sr, handyman=handyman, appointment_type='service', day=day, slot=slot, notes='', actor=admin)
                    services.respond_to_appointment(visit, customer, True)
                    visit.refresh_from_db()
                    if visit.status == 'pending':
                        services.confirm_appointment(visit, admin)
                    return visit
        raise CommandError('This handyman has no free slot in the next 60 days.')

    def work(self, sr, job, visit, done):
        """He arrived an hour and a half ago, five minutes early."""
        from payments.completion import JobCompletion
        arrived = timezone.now() - timedelta(minutes=90)
        job.status, job.scheduled_start = Job.IN_PROGRESS, arrived + timedelta(minutes=5)
        TimeLog.objects.create(job=job, arrived_at=arrived, clocked_out_at=timezone.now() if done else None)
        if done:
            job.status, job.completed_at, job.completion_notes = Job.COMPLETED, timezone.now(), 'New tap fitted and tested.'
            sr.status, visit.status = ServiceRequest.STATUS_COMPLETED, 'completed'
            sr.save(update_fields=['status', 'updated_at'])
            visit.save(update_fields=['status', 'updated_at'])
        job.save()
        if done:
            JobCompletion.start(job)
