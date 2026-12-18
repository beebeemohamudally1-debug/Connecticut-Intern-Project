"""Local testing only: fill the lists of one demo customer so that each one has more than one page.

Run:     python manage.py seed_pages        (after seed_demo; it adds nothing the second time)
Remove:  python manage.py seed_demo --reset (deletes all demo data, these records included)
"""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from bookings.models import Appointment, ServiceRequest
from complaints.models import Complaint
from jobs.models import Job
from notifications.models import Notification
from payments.models import HandymanSubscription, Invoice, InvoicePayment, Penalty, Quotation, Receipt
from reviews.models import Review

MARK = 'Page test'
KINDS = [('appointment', 'Appointment confirmed'), ('complaint', 'Complaint update'), ('ticket', 'Help Centre reply'),
         ('quotation', 'Quotation ready'), ('job', 'Job update'), ('other', 'Payment confirmed')]


class Command(BaseCommand):
    help = 'Give demo_aisha 12 more of everything, to test the page links (local testing only).'

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError('This command is for local testing only (DEBUG must be on).')
        users = {u.username: u for u in get_user_model().objects.filter(
            username__in=['demo_aisha', 'demo_marcus', 'demo_admin'])}
        if len(users) < 3:
            raise CommandError('Run "python manage.py seed_demo" first.')
        if ServiceRequest.objects.filter(customer=users['demo_aisha'], problem_description__startswith=MARK).exists():
            self.stdout.write('The page test data is already there.')
            return
        with transaction.atomic():
            self.create(users['demo_aisha'], users['demo_marcus'], users['demo_admin'])
        self.stdout.write(self.style.SUCCESS('Done. Sign in as demo_aisha: her lists now have several pages. '
                                             'demo_marcus has more receipts under My Subscription.'))

    def create(self, customer, handyman, admin):
        now, today = timezone.now(), timezone.localdate()
        booked = set(Appointment.objects.filter(handyman=handyman).values_list('appointment_date', flat=True))
        for i in range(12):
            made = now - timedelta(days=2 * i + 1)
            service = ['Plumbing', 'Painting', 'Carpentry'][i % 3]
            title = f'{MARK} {i + 1}: {service.lower()} work'
            done = i >= 6
            request = ServiceRequest.objects.create(
                customer=customer, chosen_handyman=handyman, service_category=service, problem_description=title,
                service_address='12 Royal Road, Moka', contact_name='Aisha Khan', status='completed' if done else 'booked',
                materials_provider='customer')
            ServiceRequest.objects.filter(pk=request.pk).update(created_at=made)

            # Six visits to come and six past ones. A handyman has one visit per slot, so take a free day.
            day = today + timedelta(days=(-20 - i) if done else (20 + i))
            while day in booked:
                day += timedelta(days=-1 if done else 1)
            booked.add(day)
            Appointment.objects.create(service_request=request, handyman=handyman, appointment_date=day,
                                       time_slot='morning', status='completed' if done else 'confirmed',
                                       customer_response='accepted')

            quotation = Quotation.objects.create(request=request, created_by=admin, status=Quotation.SENT,
                                                 total_amount=Decimal(1000 + 100 * i), sent_at=made)
            Quotation.objects.filter(pk=quotation.pk).update(created_at=made)
            invoice = Invoice.objects.create(number=f'PAGE-{request.pk}', request=request, issued_by=admin,
                                             total_amount=Decimal(1000 + 100 * i), due_date=today + timedelta(days=10))
            InvoicePayment.objects.create(invoice=invoice, amount=Decimal(500), date_received=made.date(),
                                          status=InvoicePayment.PENDING, submitted_by=customer, reference=f'{MARK} {i + 1}')
            Penalty.objects.create(user=customer, request=request, reason=Penalty.MISSED_APPOINTMENT, amount=Decimal(500),
                                   status=Penalty.PAID, paid_at=made, issued_by=admin, issued_at=made)

            job = Job.objects.create(service_request=request, customer=customer, handyman=handyman, service_name=title,
                                     description=title, address='12 Royal Road, Moka',
                                     status=Job.COMPLETED, completed_at=made)
            Job.objects.filter(pk=job.pk).update(created_at=made)
            complaint = Complaint.objects.create(job=job, submitted_by=customer, against=handyman,
                                                 subject=f'{MARK} {i + 1}', description=title)
            Complaint.objects.filter(pk=complaint.pk).update(created_at=made)
            if i % 2 == 0:                          # the other jobs still offer "Share feedback"
                review = Review.objects.create(job=job, customer=customer, rating=4, comment=title)
                Review.objects.filter(pk=review.pk).update(created_at=made)
            self.receipt(handyman, admin, i, today)

        Notification.objects.bulk_create([
            Notification(recipient=customer, notification_type=kind, title=title, message=f'{MARK} {n + 1}', is_read=n % 3 > 0)
            for n in range(120) for kind, title in [KINDS[n % len(KINDS)]]])

    def receipt(self, handyman, admin, i, today):
        """One paid month of the handyman's subscription, for the Receipts list of My Subscription."""
        sub = HandymanSubscription.for_handyman(handyman)
        start = today - timedelta(days=30 * (i + 2))
        invoice = Invoice.objects.create(
            number=f'PAGE-S{i + 1}-{handyman.pk}', invoice_type=Invoice.SUBSCRIPTION, subscription=sub, status=Invoice.PAID,
            subscription_plan='monthly', plan_name='Monthly', plan_months=1, period_start=start, period_end=start + timedelta(days=30),
            total_amount=Decimal(1500), issued_by=admin, due_date=start)
        payment = InvoicePayment.objects.create(invoice=invoice, amount=Decimal(1500), date_received=start,
                                                status=InvoicePayment.CLEARED, cleared_at=timezone.now(), reference=MARK)
        Receipt.objects.get_or_create(payment=payment, defaults={
            'invoice': invoice, 'number': f'PAGE-R{i + 1}-{handyman.pk}', 'amount': payment.amount})
