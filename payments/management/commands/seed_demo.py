"""Fill the local database with demo data for the admin pages (Service Quotations, payments,
materials, Private Feedback, Job Summary, Complaints, Work Progress, Manage Users and Appointments).

Run:      python manage.py seed_demo
Start over: python manage.py seed_demo --reset

Only for local testing. Every demo user starts with "demo_", so the data is easy to find
and remove. It prints the links to open at the end.
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from django.core.management.base import CommandError
from django.db.models import QuerySet
from helpdesk.models import Ticket, TicketMessage
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction
from django.core.files.base import ContentFile
from django.utils import timezone

from bookings.models import Appointment, HandymanProfileRequest, ServiceRequest, ServiceRequestAssignment
from bookings.services import request_inspection
from complaints.models import Complaint, ComplaintEvidence, ComplaintLog, ComplaintMessage
from jobs.models import Job, ProgressReport, TimeLog, WorkEvidence
from reviews.models import Review
from payments.models import (AdditionalMaterialEvidence, Invoice, InvoicePayment, LabourEstimate,
                             MaterialPurchaseRequest, MaterialReceipt, Payment, Penalty, Quotation, Receipt, Refund)
from payments.auto_invoice import issue_if_ready
from payments.quotations import (answer_higher_cost, decline_service_quotation, expire_quotation, return_held,
                                 revise_service_quotation, send_final_if_ready, send_higher_cost,
                                 submit_service_quotation)
from services.models import Service

User = get_user_model()
BASE = 'http://127.0.0.1:8000'


# Demo skills for Manage Skills: name, category (a trade), active. Skills are what a handyman can do;
# the bookable tasks are the services of the services app, so the names differ from those.
DEMO_SKILLS = [
    ('Pipe fitting', 'Plumbing', True), ('Water heater maintenance', 'Plumbing', True),
    ('Leak detection', 'Plumbing', True), ('Drain inspection', 'Plumbing', True),
    ('Circuit testing', 'Electrical', True), ('House wiring', 'Electrical', True),
    ('Fault finding', 'Electrical', True), ('Lock fitting', 'Carpentry', True),
    ('Wood joinery', 'Carpentry', True), ('Spray painting', 'Painting', True),
    ('Wall preparation', 'Painting', False), ('Plant care', 'Gardening', True),
    ('Refrigerant handling', 'Air conditioning', True),
    ('Appliance diagnostics', 'Appliance repair', False), ('Roof waterproofing', None, False),
]
# Names used by an older version of this command, deleted by --reset
OLD_DEMO_SKILLS = ['Pipe installation', 'Water heater repair', 'Bathroom plumbing', 'Drain cleaning',
                   'Electrical repair', 'Electrical wiring', 'Light fitting', 'Door fitting',
                   'Furniture assembly', 'Painting', 'Wall plastering', 'Lawn care',
                   'Air conditioner servicing', 'Washing machine repair', 'Roof repair']

class Command(BaseCommand):
    help = 'Create demo data for the admin pages (local testing only).'

    def add_arguments(self, parser):
        parser.add_argument('--reset', action='store_true', help='Delete the demo data first.')

    def handle(self, *args, **options):
        if options['reset']:
            self.reset()
        if ServiceRequest.objects.filter(customer__username__startswith='demo_').exists():
            self.stdout.write('Demo data already exists. Use --reset to create it again.\n')
            self.print_links()
            return
        with transaction.atomic():
            self.create()
        self.stdout.write(self.style.SUCCESS('Demo data created.\n'))
        self.print_links()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def hours(labour):
        """Demo estimated hours: about MUR 600 of labour an hour, to the nearest half hour."""
        return max(Decimal(round(Decimal(labour) / 300)) / 2, Decimal('0.5'))

    def user(self, username, role, first, last, phone='', active=True):
        # The admin portal pages also need is_staff (dashboard.permissions.role_required)
        u, made = User.objects.get_or_create(
            username=username, defaults={'role': role, 'first_name': first, 'last_name': last,
                                         'email': f'{username}@example.com', 'is_staff': role == 'admin',
                                         'phone': phone, 'is_active': active})
        if made:
            u.set_password('demo12345')
            u.save()
        return u

    @transaction.atomic
    def reset(self):
        demo = {'request__customer__username__startswith': 'demo_'}

        # Help Centre: remove demo-owned ticket history only during
        # an explicit demo reset. Normal deletion remains prohibited.
        demo_tickets = Ticket.objects.filter(
            opened_by__username__startswith='demo_'
        )

        # Protect genuine ticket history if a demo administrator
        # has participated in a non-demo user's conversation.
        if TicketMessage.objects.filter(
            author__username__startswith='demo_'
        ).exclude(ticket__in=demo_tickets).exists():
            raise CommandError(
                'Cannot reset demo users because a demo account '
                'has messages in a non-demo Help Centre ticket.'
            )

        demo_messages = TicketMessage.objects.filter(
            ticket__in=demo_tickets
        )

        # Explicitly bypass the protected QuerySet.delete overrides
        # for this narrowly scoped demo cleanup.
        QuerySet.delete(demo_messages)
        QuerySet.delete(demo_tickets)
        
        # Registration documents: the files go too, but only once the whole reset is saved
        from accounts.models import ProviderDocument
        for document in ProviderDocument.objects.filter(profile__user__username__startswith='demo_'):
            transaction.on_commit(lambda file=document.file: file.storage.delete(file.name))
            document.delete()
        # Handyman subscriptions (payments team): their invoices have no service request
        from payments.subscriptions import HandymanSubscription, SubscriptionReminder
        subs = HandymanSubscription.objects.filter(handyman__username__startswith='demo_')
        Receipt.objects.filter(invoice__subscription__in=subs).delete()
        InvoicePayment.objects.filter(invoice__subscription__in=subs).delete()
        Invoice.objects.filter(subscription__in=subs).delete()
        SubscriptionReminder.objects.filter(subscription__in=subs).delete()
        subs.delete()
        # Invoices (payments team) point to the quotations, so they go first: receipt, payment, invoice
        Refund.objects.filter(invoice__request__customer__username__startswith='demo_').delete()
        Receipt.objects.filter(invoice__request__customer__username__startswith='demo_').delete()
        InvoicePayment.objects.filter(invoice__request__customer__username__startswith='demo_').delete()
        Invoice.objects.filter(**demo).delete()
        Payment.objects.filter(quotation__request__customer__username__startswith='demo_').delete()
        MaterialReceipt.objects.filter(purchase_request__request__customer__username__startswith='demo_').delete()
        MaterialPurchaseRequest.objects.filter(**demo).delete()
        AdditionalMaterialEvidence.objects.filter(quotation__request__customer__username__startswith='demo_').delete()
        Quotation.objects.filter(**demo).update(previous=None, based_on=None, extra_for=None)   # versions, finals and higher costs point to each other
        Quotation.objects.filter(**demo).delete()
        LabourEstimate.objects.filter(**demo).delete()
        demo_complaints = Complaint.objects.filter(submitted_by__username__startswith='demo_')
        ComplaintLog.objects.filter(complaint__in=demo_complaints).delete()
        ComplaintEvidence.objects.filter(complaint__in=demo_complaints).delete()
        ComplaintMessage.objects.filter(complaint__in=demo_complaints).delete()
        demo_complaints.delete()
        Review.objects.filter(customer__username__startswith='demo_').delete()
        Job.objects.filter(customer__username__startswith='demo_').delete()
        Appointment.objects.filter(service_request__customer__username__startswith='demo_').delete()
        ServiceRequestAssignment.objects.filter(service_request__customer__username__startswith='demo_').delete()
        HandymanProfileRequest.objects.filter(handyman__username__startswith='demo_').delete()
        ServiceRequest.objects.filter(customer__username__startswith='demo_').delete()
        Penalty.objects.filter(user__username__startswith='demo_').delete()
        User.objects.filter(username__startswith='demo_').delete()
        try:   # demo skills (Manage Skills), including the names used by older versions of this command
            from services.models import Skill
            Skill.objects.filter(name__in=[n for n, _, _ in DEMO_SKILLS] + OLD_DEMO_SKILLS).delete()
        except ImportError:
            pass
        self.stdout.write('Old demo data deleted.')

    # ------------------------------------------------------------------- create
    def create(self):
        admin = self.user('demo_admin', 'admin', 'Demo', 'Admin')
        customers = [self.user('demo_aisha', 'customer', 'Aisha', 'Khan', '5 712 3344'),
                     self.user('demo_priya', 'customer', 'Priya', 'Nair', '5 845 1209'),
                     self.user('demo_david', 'customer', 'David', 'Park', '5 903 6672'),
                     self.user('demo_sarah', 'customer', 'Sarah', 'Thompson', '5 987 6543')]
        handymen = [self.user('demo_marcus', 'handyman', 'Marcus', 'Reed', '5 731 1145'),
                    self.user('demo_alex', 'handyman', 'Alex', 'Smith', '5 644 2091')]
        # Manage Users: suspended accounts (is_active = False) and approved skills / services
        self.user('demo_daniel', 'customer', 'Daniel', 'Brooks', '5 412 7788', active=False)
        self.user('demo_jean', 'handyman', 'Jean', 'Laval', '5 220 4810', active=False)
        self.profile_requests(admin, handymen)
        self.skills(handymen)
        self.registration_documents()
        self.subscriptions(admin, handymen)

        # Service Quotations: the handyman prices each job in one quotation (labour, materials at cost, and the
        # processing fee on labour) and it goes straight to the customer.
        # (key, service, customer, handyman, labour, work to be done, parts or areas, materials, stage)
        # materials: (item, quantity, unit price). Stages: waiting (no quotation yet), sent, changes (the customer
        # asked for changes), revised (changes asked, then version 2 sent), accepted, paid, declined, cancelled.
        rows = [
            ('needs_review', 'Bathroom tap replacement', 0, 0, '1800', 'Remove the old tap, fit the new tap and test for leaks', 'Bathroom basin', [], 'waiting'),
            ('needs_review_2', 'Ceiling light fitting', 1, 1, '1200', 'Remove the old fitting, install the new light and test the switch', 'Living room ceiling', [], 'waiting'),
            ('needs_review_3', 'Kitchen tap leak', 2, 0, '950', 'Replace the washer and tighten the fittings', 'Kitchen sink', [], 'waiting'),
            ('needs_review_4', 'Window latch repair', 3, 1, '700', 'Replace the latch and adjust the frame', 'Bedroom window', [], 'waiting'),
            ('estimate_revision_2', 'Tile regrouting', 3, 0, '3400', 'Remove the old grout and regrout the wall', 'Bathroom wall', [], 'waiting'),
            ('needs_quote', 'Pipe leak repair', 0, 1, '4500', 'Repair the leaking pipe, replace the fittings and pressure test', 'Kitchen pipes', [], 'waiting'),
            ('estimate_revision', 'Door lock fitting', 1, 0, '2600', 'Fit the new lock and adjust the door', 'Front door', [], 'waiting'),
            ('draft', 'Kitchen shelf install', 1, 1, '1500', 'Fix the brackets and mount two shelves', 'Kitchen wall', [], 'waiting'),
            ('sent', 'Ceiling fan installation', 1, 0, '2000', 'Mount the fan, connect the wiring and test the speeds', 'Bedroom ceiling',
             [('Ceiling fan', 1, 3100), ('Mounting bracket', 1, 300)], 'sent'),
            ('changes_requested', 'Wall painting', 2, 1, '6500', 'Prepare the walls and apply two coats of paint', 'Living room walls',
             [('Wall paint (5 L)', 3, 550), ('Paint roller', 2, 175), ('Masking tape', 1, 250)], 'changes'),
            ('changes_requested_2', 'Deck staining', 0, 0, '4800', 'Sand the deck and apply two coats of stain', 'Back deck (about 20 m2)',
             [('Deck stain (4 L)', 2, 950), ('Sanding pack', 1, 500)], 'revised'),
            ('changes_requested_3', 'Bathroom fan install', 3, 1, '2200', 'Cut the vent, install the fan and connect the wiring', 'Bathroom ceiling',
             [('Bathroom extractor fan', 1, 1400), ('Vent duct (1 m)', 1, 200), ('Wall grille', 1, 150)], 'changes'),
            ('accepted', 'Garden fence repair', 2, 0, '3000', 'Replace the panels, level the posts and paint the section', 'Garden fence (back)',
             [('Fence panel', 4, 600), ('Post', 2, 250), ('Wood paint (tin)', 1, 300)], 'accepted'),
            ('labour_only', 'Light switch replacement', 2, 1, '900', 'Replace two light switches and test the circuit', 'Hallway', [], 'accepted'),
            ('no_request', 'Curtain rail fitting', 1, 1, '800', 'Fit two curtain rails and check the wall plugs', 'Bedroom windows', [], 'accepted'),
            ('ready_invoice', 'Bathroom tap replacement', 1, 0, '1600', 'Remove the old taps, fit the new mixer tap and test for leaks', 'Bathroom basin',
             [('Mixer tap', 1, 1000), ('Flexible hose', 2, 150)], 'accepted'),
            ('accepted_waiting', 'Gate repair', 0, 0, '2800', 'Fix the hinges, realign the gate and oil the lock', 'Front gate',
             [('Gate hinge', 2, 300), ('Padlock', 1, 300)], 'accepted'),
            ('paid', 'Water heater service', 3, 1, '2400', 'Drain the tank, replace the element and test', 'Water heater (roof)',
             [('Heating element', 1, 1300), ('Thermostat', 1, 600)], 'paid'),
            ('paid_2', 'Kitchen sink unblocking', 0, 0, '1400', 'Clear the drain, replace the trap and test the flow', 'Kitchen sink',
             [('Sink trap', 1, 300), ('Drain cleaner', 1, 150)], 'paid'),
            ('paid_3', 'Bedroom door rehang', 2, 1, '1700', 'Remove the door, fit new hinges, rehang and adjust', 'Bedroom door', [], 'paid'),
            ('paid_4', 'Outdoor light fitting', 1, 0, '1100', 'Fit the outdoor light, connect it to the switch and test', 'Front porch',
             [('Outdoor wall light', 1, 1100), ('Outdoor cable (1 m)', 3, 50)], 'paid'),
            ('declined', 'Roof gutter cleaning', 3, 0, '5700', 'Clear the gutters and flush the downpipes', 'Roof gutters',
             [('Gutter bracket', 2, 240), ('Sealant tube', 1, 300)], 'declined'),
            ('cancelled', 'Shower installation', 0, 1, '4200', 'Remove the old unit, install the shower, seal and test', 'Main bathroom',
             [('Shower unit', 1, 3800)], 'cancelled'),
        ]
        changes = {'changes_requested': 'Could the price be lower? We can supply the paint.',
                   'changes_requested_2': 'Please do one coat only, and finish before Friday.',
                   'changes_requested_3': 'Can you use the existing vent instead of cutting a new one?'}
        # Material receipts uploaded by the handyman after the customer approved: (amount, review status).
        # In all these examples the handyman clicked "All receipts uploaded". Final quotations wait
        # until the linked job is completed and confirmed by the customer, and all receipts are reviewed.
        receipts = {'accepted': [('1850', 'approved'), ('1250', 'submitted')],
                    'ready_invoice': [('950', 'approved'), ('350', 'approved')],
                    'paid': [('1150', 'approved'), ('690', 'approved')],
                    'paid_2': [('430', 'approved')], 'paid_4': [('1240', 'approved')]}
        # Requests still waiting for their quotation are created last, so they show at the top of the lists.
        rows.sort(key=lambda r: r[8] == 'waiting')
        self.ids = {}
        for key, service, c, h, labour, work, parts, items, stage in rows:
            req = ServiceRequest.objects.create(
                materials_confirmed_at=timezone.now(),      # the administrator already confirmed who provides them
                customer=customers[c], service_category=service, problem_description=f'Demo request: {service}.',
                service_address='12 Royal Road, Port Louis', contact_name=customers[c].get_full_name(),
                contact_phone='5 123 4567', preferred_date=date(2026, 11, 25), preferred_slot='morning',
                status='booked' if stage == 'paid' else 'assigned')
            ServiceRequestAssignment.objects.create(service_request=req, handyman=handymen[h],
                                                    status='accepted', sent_by=admin, responded_at=timezone.now())
            self.ids[key] = {'request': req.pk, 'quotation': None}
            if stage == 'waiting':
                continue
            materials = [{'description': d, 'quantity': q, 'unit_price': p} for d, q, p in items]
            quote = submit_service_quotation(handymen[h], req, work_to_do=work, parts_or_areas=parts,
                                             labour_amount=labour, materials=materials,
                                             estimated_hours=self.hours(labour))
            if stage in ('changes', 'revised'):
                quote.request_revision(customers[c], changes[key])
            if stage == 'revised':
                quote = revise_service_quotation(handymen[h], quote, work_to_do='Sand the deck and apply one coat of stain',
                                                 parts_or_areas=parts, labour_amount='3200', estimated_hours=self.hours('3200'),
                                                 materials=[{'description': 'Deck stain (4 L)', 'quantity': 1, 'unit_price': 950},
                                                            {'description': 'Sanding pack', 'quantity': 1, 'unit_price': 500}],
                                                 note='One coat, finished by Thursday.')
            if stage in ('accepted', 'paid'):
                quote.accept(customers[c])
            elif stage == 'declined':
                decline_service_quotation(customers[c], quote)
            elif stage == 'cancelled':
                quote.cancel(admin)
            purchase = MaterialPurchaseRequest.objects.filter(request=req).first()
            for i, (amount, state) in enumerate(receipts.get(key, ()), 1):
                MaterialReceipt.objects.create(
                    purchase_request=purchase, uploaded_by=handymen[h], amount_spent=Decimal(amount), status=state,
                    image=self.receipt_image(f'demo_receipt_{purchase.pk}_{i}.png', amount),
                    reviewed_by=admin if state != 'submitted' else None,
                    reviewed_at=timezone.now() if state != 'submitted' else None)
            if key in receipts:
                purchase.receipts_done_at = timezone.now()
                purchase.save(update_fields=['receipts_done_at'])
            if stage == 'paid':
                # The current flow: job invoice (labour + fee + quoted material cost), then the bank transfer is
                # cleared, which issues the receipt and marks the quotation paid
                invoice = Invoice.issue_job(admin, req, timezone.localdate() + timedelta(days=5))
                invoice.record_payment(admin, amount=invoice.total_amount, date_received=timezone.localdate(),
                                       method='bank_transfer', reference=f'DEMO-{invoice.number}', clear=True)
                quote.refresh_from_db()
            self.ids[key]['quotation'] = quote.pk
        self.held_quotations(admin, customers, handymen)
        self.quotation_details(admin, customers, handymen)
        self.higher_costs(admin, customers, handymen)

        # Private feedback: completed jobs with customer reviews (pending, approved, rejected)
        reviews = [
            (0, 0, 'Kitchen sink leak repair', 4, 'pending', 'Marcus was friendly and explained the repair clearly. The cabinet could have been dried a little more thoroughly.', 2),
            (1, 1, 'Bedroom wall painting', 5, 'pending', 'Very good service and professional. The room looks brand new.', 4),
            (2, 0, 'Door hinge replacement', 2, 'pending', 'The door still squeaks a bit and the handyman arrived late.', 6),
            (3, 1, 'Bathroom tile repair', 5, 'pending', 'Satisfied with the work. Completed on time and left everything clean.', 9),
            (0, 1, 'Shelf installation', 4, 'approved', 'Good work, but could improve on cleanup.', 15),
            (2, 0, 'Light fitting', 5, 'approved', 'Quick and tidy. Would book again.', 25),
            (3, 0, 'Fence painting', 1, 'rejected', 'Terrible!!! call me now 5 999 9999', 40),
        ]
        review_jobs = []
        for c, h, service, rating, status, comment, days_ago in reviews:
            when = timezone.now() - timedelta(days=days_ago)
            job = Job.objects.create(customer=customers[c], handyman=handymen[h], service_name=service,
                                     description=f'Demo job: {service}.', address='12 Royal Road, Port Louis',
                                     status=Job.COMPLETED, completed_at=when - timedelta(hours=3),
                                     scheduled_start=when - timedelta(days=1))
            Job.objects.filter(pk=job.pk).update(created_at=when - timedelta(days=5))
            review_jobs.append(job)
            # Finished visits, in minutes, so the work history shows the time taken. The last job has none.
            visits = dict(enumerate([(120, 75), (95,), (240,), (60, 30), (150,), (45,)], 1)).get(len(review_jobs), ())
            for day, spent in enumerate(reversed(visits)):
                out = when - timedelta(hours=3, days=day)
                TimeLog.objects.create(job=job, arrived_at=out - timedelta(minutes=spent), clocked_out_at=out)
            review = Review.objects.create(job=job, customer=customers[c], rating=rating, comment=comment)
            done = status != 'pending'
            Review.objects.filter(pk=review.pk).update(
                created_at=when, status=status, assessed_by=admin if done else None,
                assessed_at=when + timedelta(days=1) if done else None)

        # Jobs for the Job Summary report (created after the review jobs, so they are listed first), linked to the requests above so the report shows
        # the accepted quotation amount and the payment status.
        now = timezone.now()
        report_jobs = {}
        for key, status, h, days in [('paid', Job.COMPLETED, 1, 6), ('accepted', Job.ASSIGNED, 0, -3),
                                     ('accepted_waiting', Job.ASSIGNED, 0, -5),
                                     ('changes_requested', Job.IN_PROGRESS, 1, -1),
                                     ('cancelled', Job.CANCELLED, 1, 2),
                                     ('paid_3', Job.COMPLETED, 1, 4), ('paid_4', Job.ASSIGNED, 0, -6)]:
            req = ServiceRequest.objects.get(pk=self.ids[key]['request'])
            job = Job.objects.create(
                service_request=req, customer=req.customer, handyman=handymen[h],
                service_name=req.service_category, description=req.problem_description,
                address=req.service_address, status=status, scheduled_start=now - timedelta(days=days),
                completed_at=now - timedelta(days=days - 1) if status == Job.COMPLETED else None)
            # created_at is set automatically; move it back so the report's date filter has a spread
            Job.objects.filter(pk=job.pk).update(created_at=now - timedelta(days=abs(days) + 4))
            report_jobs[key] = job

        self.complaints(admin, review_jobs)
        self.work_progress(admin, customers, handymen, report_jobs)
        self.appointments(admin, handymen)
        self.old_records(admin, customers, handymen)
        self.service_requests(admin, customers, handymen)
        self.request_dates()

    def request_dates(self):
        """Put each demo request's saved dates in a possible order for its timeline. Everything is created within the
        same second, and the offer's sent_at is set automatically after responded_at was worked out, so the
        handyman seemed to answer before the request was sent; work done days ago came before the request itself."""
        for req in ServiceRequest.objects.filter(customer__username__startswith='demo_'):
            for answer in req.handyman_responses.exclude(responded_at=None):
                answer.responded_at = max(answer.responded_at, answer.sent_at)
                answer.save(update_fields=['responded_at'])
            # Requests whose work already started: everything before the work moves to the days before it
            started = [log.arrived_at for job in req.jobs.all() for log in job.time_logs.all()]
            started += [job.completed_at for job in req.jobs.all() if job.completed_at]
            if not started or min(started) > req.created_at:
                continue
            back = timezone.now() - min(started) + timedelta(days=1)
            ServiceRequest.objects.filter(pk=req.pk).update(created_at=req.created_at - back)
            invoices = Invoice.objects.filter(request=req)
            for rows, fields in ((req.handyman_responses, ('sent_at', 'responded_at')),
                                 (req.quotations, ('sent_at', 'responded_at')),
                                 (invoices, ('issued_at',)),
                                 (InvoicePayment.objects.filter(invoice__in=invoices), ('cleared_at',)),
                                 (req.appointments, ('confirmed_at',))):
                for row in rows.all():
                    changed = {f: getattr(row, f) - back for f in fields if getattr(row, f)}
                    if changed:
                        type(row).objects.filter(pk=row.pk).update(**changed)

    def service_requests(self, admin, customers, handymen):
        """Manage Service Requests: requests in every stage (new, forwarded, rejected, cancelled)."""
        rows = [
            # (service, customer, handyman or None, request status, answer, handyman's note, date, slot, address, problem)
            ('Bathroom plumbing', 3, None, 'submitted', None, '', 27, 'morning', 'Quatre Bornes',
             'Leaking tap and damaged pipe connection beneath the bathroom sink.'),
            ('Tap replacement', 0, None, 'reviewing', None, '', 28, 'afternoon', 'Rose Hill',
             'Kitchen mixer tap is loose and drips constantly.'),
            # Sent to Alex, then withdrawn; his subscription has lapsed since, so it cannot be forwarded to him again
            ('Garden tap fitting', 2, 1, 'reviewing', 'withdrawn', '', 30, 'morning', 'Moka',
             'Fit an outdoor tap on the garden wall.'),
            ('Electrical repair', 1, 0, 'assigned', 'sent', '', 29, 'morning', 'Curepipe',
             'Two sockets in the living room stopped working.'),
            ('Carpentry', 2, 1, 'assigned', 'rejected', 'Unavailable on the requested date.', 26, 'afternoon', 'Vacoas',
             'Wardrobe door hinge is broken and the door does not close.'),
            ('Curtain rail fitting', 1, None, 'cancelled', None, '', 24, 'morning', 'Moka',
             'Fit two curtain rails in the bedroom.'),
        ]
        for service, c, h, status, answer, note, day, slot, town, problem in rows:
            req = ServiceRequest.objects.create(
                customer=customers[c], service_category=service, problem_description=problem,
                service_address=f'{town}, Mauritius', contact_name=customers[c].get_full_name(),
                contact_phone=customers[c].phone, preferred_date=date(2026, 11, day), preferred_slot=slot,
                status=status,
                chosen_handyman=(handymen[h] if h is not None else
                                 handymen[0] if status in ('submitted', 'reviewing') else None))
            if h is not None:
                ServiceRequestAssignment.objects.create(
                    service_request=req, handyman=handymen[h], status=answer, sent_by=admin, response_note=note,
                    responded_at=timezone.now() if answer not in ('sent', 'withdrawn') else None)
        # The handyman accepted and asks for an inspection: the customer accepts or declines it on the request page
        req = ServiceRequest.objects.create(
            customer=customers[0], service_category='Leak detection', service_address='Rose Hill, Mauritius',
            problem_description='Damp patch on the living room wall, getting bigger every week.',
            contact_name=customers[0].get_full_name(), contact_phone=customers[0].phone,
            preferred_date=timezone.localdate() + timedelta(days=9), preferred_slot='morning',
            status='assigned', chosen_handyman=handymen[0])
        ServiceRequestAssignment.objects.create(service_request=req, handyman=handymen[0], status='accepted',
                                                sent_by=admin, responded_at=timezone.now())
        request_inspection(req, handymen[0], 'The pipe is behind the wall, so I need to test it before I can give a price.')

    def complaints(self, admin, jobs):
        """Demo complaints in every status, with private messages, a photo and a status log."""
        now = timezone.now()

        def make(job, by_customer, subject, description, days_ago):
            filer, other = (job.customer, job.handyman) if by_customer else (job.handyman, job.customer)
            c = Complaint.objects.create(submitted_by=filer, against=other, job=job,
                                         subject=subject, description=description)
            when = now - timedelta(days=days_ago)
            Complaint.objects.filter(pk=c.pk).update(created_at=when)
            c.created_at = when   # keep it when the status is saved later
            log = ComplaintLog.objects.create(complaint=c, actor=filer, to_status=Complaint.PENDING,
                                              note='Complaint submitted')
            ComplaintLog.objects.filter(pk=log.pk).update(created_at=when)
            return c, when

        def say(c, author, body, when, recipient=None):
            kind = ComplaintMessage.ENQUIRY if recipient else ComplaintMessage.RESPONSE
            m = ComplaintMessage.objects.create(complaint=c, author=author, recipient=recipient, kind=kind, body=body)
            ComplaintMessage.objects.filter(pk=m.pk).update(created_at=when)

        def move(c, to, when, note, outcome=''):
            ComplaintLog.objects.filter(pk=ComplaintLog.objects.create(
                complaint=c, actor=admin, from_status=c.status, to_status=to, note=note).pk).update(created_at=when)
            c.status = to
            if outcome:
                c.outcome, c.resolved_by, c.resolved_at = outcome, admin, when
            c.save()

        # Pending: nobody has looked yet
        make(jobs[2], True, 'Door still squeaks',
             'The hinge was replaced but the door still squeaks when it closes. The handyman also arrived an hour late.', 2)
        make(jobs[3], False, 'Customer was not home',
             'I arrived at the agreed time but nobody was home, and the customer did not answer the phone.', 1)

        # In progress: enquiries sent, one person replied, with a photo
        c, when = make(jobs[0], True, 'Cabinet still damp',
                       'The sink no longer leaks, but the cabinet floor still feels damp. Could someone check it is safe?', 6)
        say(c, admin, 'Thanks for letting us know. Is there fresh water under the sink, or is the wood damp from before? A photo would help.',
            when + timedelta(hours=2), recipient=c.submitted_by)
        say(c, admin, 'We are looking into a moisture concern after the sink repair. Was the cabinet dry when you finished?',
            when + timedelta(hours=2, minutes=5), recipient=c.against)
        move(c, Complaint.IN_PROGRESS, when + timedelta(hours=2), 'Enquiry sent')
        say(c, c.submitted_by, 'There is no fresh drip. The wood feels damp near the back. I have attached a photo.',
            when + timedelta(hours=5))
        ComplaintEvidence.objects.create(complaint=c, uploaded_by=c.submitted_by,
                                         file=ContentFile(b'%PDF-1.4 demo photo', name='cabinet-moisture.pdf'))

        # Resolved: both replied, outcome recorded
        c, when = make(jobs[1], True, 'Paint marks on the floor',
                       'There are paint marks on the wooden floor near the wall that was painted.', 12)
        say(c, admin, 'Could you send a photo of the marks and tell us how large they are?', when + timedelta(hours=3),
            recipient=c.submitted_by)
        say(c, admin, 'The customer reports paint marks on the floor. Was the floor covered while you worked?',
            when + timedelta(hours=3, minutes=10), recipient=c.against)
        move(c, Complaint.IN_PROGRESS, when + timedelta(hours=3), 'Enquiry sent')
        say(c, c.submitted_by, 'Three small marks near the skirting board, each about the size of a coin.', when + timedelta(hours=6))
        say(c, c.against, 'The floor was covered, but one sheet moved. I can come back and clean it at no charge.',
            when + timedelta(hours=8))
        move(c, Complaint.RESOLVED, when + timedelta(days=2), 'Outcome recorded',
             outcome='The handyman returned at no charge and removed the paint marks. The customer confirmed the floor is clean.')

    def appointments(self, admin, handymen):
        """Inspection and service appointments in every status, around today, with one booking clash."""
        today = timezone.localdate()
        A = Appointment
        rows = [
            # key, type, handyman, days from today, slot, status, note
            ('paid', A.TYPE_SERVICE, 1, 2, 'morning', A.STATUS_CONFIRMED, 'The handyman will call 30 minutes before arriving.'),
            ('paid_2', A.TYPE_SERVICE, 0, 3, 'afternoon', A.STATUS_PENDING, ''),         # paid, waiting for the customer: Confirm works
            ('paid_3', A.TYPE_SERVICE, 1, -4, 'morning', A.STATUS_COMPLETED, 'Door rehung and tested with the customer.'),
            ('paid_4', A.TYPE_SERVICE, 0, 6, 'morning', A.STATUS_CONFIRMED, ''),
            ('accepted', A.TYPE_SERVICE, 0, 4, 'morning', A.STATUS_PENDING, ''),         # not paid: Confirm and Reschedule stay locked
            ('needs_review_3', A.TYPE_INSPECTION, 1, 2, 'morning', A.STATUS_PENDING, ''),          # clashes with the one above
            ('needs_review', A.TYPE_INSPECTION, 0, 1, 'afternoon', A.STATUS_PENDING, ''),
            ('estimate_revision', A.TYPE_INSPECTION, 0, 5, 'morning', A.STATUS_CONFIRMED, ''),
            ('sent', A.TYPE_INSPECTION, 1, 8, 'afternoon', A.STATUS_CONFIRMED, ''),
            ('needs_review_2', A.TYPE_INSPECTION, 1, 0, 'afternoon', A.STATUS_CONFIRMED, ''),
            ('accepted_waiting', A.TYPE_INSPECTION, 0, -6, 'morning', A.STATUS_COMPLETED, ''),
            ('needs_quote', A.TYPE_INSPECTION, 1, -3, 'afternoon', A.STATUS_COMPLETED, ''),
            ('declined', A.TYPE_INSPECTION, 0, -1, 'morning', A.STATUS_CANCELLED, 'Customer was away.'),
            ('changes_requested', A.TYPE_INSPECTION, 1, -2, 'morning', A.STATUS_PENDING, ''),  # date passed, never confirmed
        ]
        for key, kind, h, days, slot, status, note in rows:
            done = status in (A.STATUS_CONFIRMED, A.STATUS_COMPLETED)
            A.objects.create(service_request_id=self.ids[key]['request'], handyman=handymen[h], appointment_type=kind,
                             appointment_date=today + timedelta(days=days), time_slot=slot, status=status, notes=note,
                             customer_response=A.CUSTOMER_ACCEPTED if done else A.CUSTOMER_PENDING,
                             confirmed_by=admin if done else None, confirmed_at=timezone.now() if done else None)
            if status == A.STATUS_PENDING and kind == A.TYPE_INSPECTION:      # scheduling a visit issues its fee
                Invoice.issue_inspection(None, ServiceRequest.objects.get(pk=self.ids[key]['request']),
                                         max(today, today + timedelta(days=min(days, 5))),
                                         'Site visit to check the work before the quotation.')
            if done and kind == A.TYPE_INSPECTION:
                # An inspection is confirmed only once its fee is paid: a paid fee invoice with its receipt
                invoice = Invoice.issue_inspection(admin, ServiceRequest.objects.get(pk=self.ids[key]['request']),
                                                   today, 'Site visit to check the work before the quotation.')
                invoice.record_payment(admin, amount=invoice.total_amount, date_received=today, method='bank_transfer', clear=True)
    def old_records(self, admin, customers, handymen):
        """For the Archive pages. Requests finished about two months ago: the website archives them on the first
        signed-in visit, except the one whose payout was never confirmed. The last one finished 10 days ago, so it
        stays in the lists and can be archived with the button."""
        from archive.models import ArchiveSchedule
        from payments.models import DocumentCounter
        from payments.payouts import HandymanPayout
        A, today = Appointment, timezone.localdate()
        rows = [  # service, customer, handyman, labour, days since it finished, what happened
            ('Garden tap replacement', 0, 0, '1300', 75, 'done'),
            ('Wardrobe door repair', 1, 1, '1650', 71, 'done'),
            ('Hallway painting', 2, 1, '5200', 66, 'complaint'),
            ('Water pump check', 0, 0, '1900', 62, 'complaint'),
            ('Balcony light fitting', 3, 1, '1250', 58, 'done'),
            ('Washing machine connection', 0, 0, '1100', 55, 'cancelled'),
            ('Garage shelf fitting', 0, 1, '1450', 52, 'payout not confirmed'),
            ('Kitchen shelf fitting', 0, 0, '1500', 10, 'complaint'),
        ]
        for service, c, h, labour, days, story in rows:
            customer, handyman = customers[c], handymen[h]
            when, cancelled = timezone.now() - timedelta(days=days), story == 'cancelled'
            req = ServiceRequest.objects.create(
                materials_confirmed_at=timezone.now(),      # the administrator already confirmed who provides them
                customer=customer, service_category=service, problem_description=f'Demo request: {service}.',
                service_address='12 Royal Road, Port Louis', contact_name=customer.get_full_name(),
                contact_phone='5 123 4567', preferred_date=today - timedelta(days=days), preferred_slot='morning',
                status='cancelled' if cancelled else 'assigned')
            assignment = ServiceRequestAssignment.objects.create(
                service_request=req, handyman=handyman, status='accepted', sent_by=admin,
                responded_at=when - timedelta(days=9))
            ServiceRequestAssignment.objects.filter(pk=assignment.pk).update(sent_at=when - timedelta(days=10))
            visit = A.objects.create(
                service_request=req, handyman=handyman, appointment_type=A.TYPE_SERVICE,
                appointment_date=today - timedelta(days=days), time_slot='morning',
                status=A.STATUS_CANCELLED if cancelled else A.STATUS_COMPLETED,
                cancellation_reason='The customer moved house.' if cancelled else '', customer_response=A.CUSTOMER_ACCEPTED,
                confirmed_by=admin, confirmed_at=when - timedelta(days=4))
            A.objects.filter(pk=visit.pk).update(created_at=when - timedelta(days=5), updated_at=when)
            if not cancelled:
                quote = submit_service_quotation(handyman, req, work_to_do=f'{service}: do the work, test it and clean up',
                                                 parts_or_areas='Home', labour_amount=labour, materials=[])
                quote.accept(customer)
                invoice = Invoice.issue_job(admin, req, today)
                invoice.record_payment(admin, amount=invoice.total_amount, date_received=today - timedelta(days=days),
                                       method='bank_transfer', reference=f'DEMO-{invoice.number}', clear=True)
                Quotation.objects.filter(pk=quote.pk).update(created_at=when - timedelta(days=8), sent_at=when - timedelta(days=8),
                                                                 responded_at=when - timedelta(days=7))
                Invoice.objects.filter(pk=invoice.pk).update(issued_at=when - timedelta(days=6))
                InvoicePayment.objects.filter(invoice=invoice).update(cleared_at=when - timedelta(days=5))
                job = Job.objects.create(customer=customer, handyman=handyman, service_request=req, service_name=service,
                                         description=f'Demo job: {service}.', address='12 Royal Road, Port Louis',
                                         status=Job.COMPLETED, completed_at=when, scheduled_start=when - timedelta(hours=3))
                Job.objects.filter(pk=job.pk).update(created_at=when - timedelta(days=4))
                TimeLog.objects.create(job=job, arrived_at=when - timedelta(hours=2), clocked_out_at=when)
                confirmed = story != 'payout not confirmed'
                HandymanPayout.objects.create(
                    number=DocumentCounter.next_number('PAY'), job=job, handyman=handyman, invoice=invoice,
                    labour_amount=Decimal(labour), amount=Decimal(labour), date_paid=today - timedelta(days=days),
                    method='bank_transfer', recorded_by=admin, status='confirmed' if confirmed else 'paid',
                    confirmed_at=when if confirmed else None)
                HandymanPayout.objects.filter(job=job).update(recorded_at=when)
                if story == 'complaint':
                    complaint = Complaint.objects.create(
                        submitted_by=customer, against=handyman, job=job, subject=f'Late arrival for the {service.lower()}',
                        category='late', description='The handyman arrived two hours after the agreed time.',
                        status=Complaint.RESOLVED, outcome='The handyman apologised and the customer was satisfied.')
                    ComplaintMessage.objects.create(complaint=complaint, author=admin, recipient=customer, kind='enquiry',
                                                    body='Thank you for telling us. We spoke to the handyman.')
                    Complaint.objects.filter(pk=complaint.pk).update(created_at=when, resolved_at=when + timedelta(days=2))
            ServiceRequest.objects.filter(pk=req.pk).update(
                status='cancelled' if cancelled else 'completed', created_at=when - timedelta(days=12), updated_at=when)
        for user, subject, days in [(customers[0], 'How do I change my phone number?', 64),
                                    (handymen[0], 'Where can I see my statements?', 59),
                                    (customers[0], 'Can I change my visit time?', 6)]:
            when = timezone.now() - timedelta(days=days)
            ticket = Ticket.objects.create(opened_by=user, subject=subject, status=Ticket.CLOSED, closed_by=admin, closed_at=when)
            TicketMessage.objects.create(ticket=ticket, author=user, body=subject)
            TicketMessage.objects.create(ticket=ticket, author=admin, from_admin=True, body='You can do this from your profile page.')
            Ticket.objects.filter(pk=ticket.pk).update(created_at=when - timedelta(days=1), updated_at=when)
        ArchiveSchedule.objects.all().delete()          # so the next visit to the website starts the archive

    def subscriptions(self, admin, handymen):
        """Handyman subscriptions: Marcus paid monthly (listed), Alex lapsed after the grace period (cannot take new
        requests until he pays). Jean (suspended) and Amir (pending approval) have none."""
        from payments.subscriptions import HandymanSubscription
        today = timezone.localdate()
        for handyman, lapsed in [(handymen[0], False), (handymen[1], True)]:
            sub = HandymanSubscription.for_handyman(handyman)
            invoice = sub.subscribe('monthly', by=handyman)
            invoice.record_payment(admin, amount=invoice.total_amount, date_received=today, method='bank_transfer',
                                   reference='DEMO-SUB', clear=True)
            if lapsed:   # an older payment, which ran out 12 days ago: after the grace period
                start, end = today - timedelta(days=42), today - timedelta(days=12)
                Invoice.objects.filter(pk=invoice.pk).update(period_start=start, period_end=end)
                HandymanSubscription.objects.filter(pk=sub.pk).update(expires_on=end)

    def profile_requests(self, admin, handymen):
        """Skills and services for the Handyman Profile (approved, pending and rejected changes)."""
        now = timezone.now()
        H = HandymanProfileRequest
        rows = [
            (0, H.TYPE_SKILL, H.ACTION_ADD, '', 'Pipe fitting', H.STATUS_APPROVED, 30),
            (0, H.TYPE_SKILL, H.ACTION_ADD, '', 'Water heater maintenance', H.STATUS_APPROVED, 29),
            (0, H.TYPE_SKILL, H.ACTION_ADD, '', 'Leak detection', H.STATUS_APPROVED, 28),
            (0, H.TYPE_SERVICE, H.ACTION_ADD, '', 'Pipe leak repair', H.STATUS_APPROVED, 28),
            (0, H.TYPE_SERVICE, H.ACTION_ADD, '', 'Tap replacement', H.STATUS_APPROVED, 27),
            (0, H.TYPE_SERVICE, H.ACTION_MODIFY, 'Tap replacement', 'Tap and mixer replacement', H.STATUS_APPROVED, 10),
            (0, H.TYPE_SERVICE, H.ACTION_ADD, '', 'Gate repair', H.STATUS_APPROVED, 8),
            (0, H.TYPE_SKILL, H.ACTION_ADD, '', 'Roof waterproofing', H.STATUS_PENDING, 2),
            (1, H.TYPE_SKILL, H.ACTION_ADD, '', 'Circuit testing', H.STATUS_APPROVED, 25),
            (1, H.TYPE_SKILL, H.ACTION_ADD, '', 'Spray painting', H.STATUS_APPROVED, 24),
            (1, H.TYPE_SERVICE, H.ACTION_ADD, '', 'Light fitting', H.STATUS_APPROVED, 24),
            (1, H.TYPE_SERVICE, H.ACTION_ADD, '', 'Wall painting', H.STATUS_APPROVED, 23),
            (1, H.TYPE_SERVICE, H.ACTION_ADD, '', 'Gas fitting', H.STATUS_REJECTED, 12),
        ]
        for h, kind, action, current, requested, status, days in rows:
            done = status != H.STATUS_PENDING
            r = H.objects.create(handyman=handymen[h], request_type=kind, action=action, current_value=current,
                                 requested_value=requested, status=status,
                                 reviewed_by=admin if done else None,
                                 reviewed_at=now - timedelta(days=days - 1) if done else None)
            H.objects.filter(pk=r.pk).update(submitted_at=now - timedelta(days=days))   # auto_now_add

    def skills(self, handymen):
        """Skill catalogue, handyman profiles and extra skill requests (Manage Skills pages).
        Needs the services app and accounts.HandymanProfile (services PR); skipped without them."""
        try:
            from accounts.models import HandymanProfile
            from services.models import Service, ServiceArea, ServiceCategory, Skill
        except ImportError:
            return
        skill = {}
        for name, cat, active in DEMO_SKILLS:
            category = ServiceCategory.objects.filter(name=cat).first() if cat else None
            obj, _ = Skill.objects.update_or_create(name=name, defaults={'category': category, 'is_active': active})
            skill[name] = obj
        jean = User.objects.get(username='demo_jean')
        # A new handyman whose registration waits for approval (Pending on Manage Users)
        amir = self.user('demo_amir', 'handyman', 'Amir', 'Patel', '5 418 2276')
        profiles = [
            (handymen[0], HandymanProfile.STATUS_ACTIVE, ['Pipe fitting', 'Water heater maintenance', 'Leak detection']),
            (handymen[1], HandymanProfile.STATUS_ACTIVE, ['Circuit testing', 'Spray painting', 'Fault finding']),
            (jean, HandymanProfile.STATUS_PENDING, ['Leak detection', 'House wiring']),
            (amir, HandymanProfile.STATUS_PENDING, ['Pipe fitting', 'Drain inspection']),
        ]
        areas = {a.name: a for a in ServiceArea.objects.all()}
        coverage = {handymen[0]: ['Port Louis', 'Moka'], handymen[1]: ['Plaines Wilhems'], jean: ['Flacq'], amir: ['Grand Port', 'Savanne']}
        offered = {   # services (bookable tasks) each handyman offers, from the services catalogue
            handymen[0]: ['Pipe leak repair', 'Tap replacement', 'Water heater installation'],
            handymen[1]: ['Light fitting installation', 'Interior wall painting'],
            jean: ['Drain unblocking'], amir: ['Pipe leak repair'],
        }
        about = {   # availability, years of experience, About me: what the handyman types on My Profile
            handymen[0]: ('weekdays', 8, 'Plumber from Port Louis. I fix leaks, taps and water heaters, and leave the place clean.'),
            handymen[1]: ('all_week', 5, 'Electrician and painter. Evenings on request.'),
            jean: ('weekends', 2, ''), amir: ('on_request', None, ''),
        }
        for user, status, names in profiles:
            availability, years, bio = about[user]
            profile = HandymanProfile.objects.create(user=user, status=status, availability=availability,
                                                     years_experience=years, bio=bio)
            profile.skills.set([skill[n] for n in names])
            chosen = list(Service.objects.filter(name__in=offered[user]))
            profile.services.set(chosen)
            profile.categories.set({s.category for s in chosen})
            profile.service_areas.set([areas[a] for a in coverage[user] if a in areas])
            User.objects.filter(pk=user.pk).update(region=areas.get(coverage[user][0]))

        H = HandymanProfileRequest
        now = timezone.now()
        rows = [   # handyman, action, current, requested, status, days ago, reason, admin note
            (handymen[1], H.ACTION_ADD, '', 'House wiring', H.STATUS_PENDING, 1,
             'Five years of house wiring work and a valid electrician licence.', ''),
            (handymen[0], H.ACTION_MODIFY, 'Water heater maintenance', 'Solar heater maintenance', H.STATUS_PENDING, 3,
             'Most of my water heater jobs are now solar systems.', ''),
            (handymen[1], H.ACTION_REMOVE, 'Spray painting', '', H.STATUS_PENDING, 4,
             'I no longer do spray painting.', ''),
            (handymen[0], H.ACTION_ADD, '', 'Drain inspection', H.STATUS_REJECTED, 15,
             'I can inspect drains with a camera.', 'Please upload proof of drain inspection work first.'),
        ]
        for h, action, current, requested, status, days, reason, note in rows:
            done = status != H.STATUS_PENDING
            r = H.objects.create(handyman=h, request_type=H.TYPE_SKILL, action=action, current_value=current,
                                 requested_value=requested, reason=reason, status=status, admin_note=note,
                                 reviewed_at=now - timedelta(days=days - 1) if done else None)
            H.objects.filter(pk=r.pk).update(submitted_at=now - timedelta(days=days))   # auto_now_add

    def work_progress(self, admin, customers, handymen, report_jobs):
        """Arrival times, daily reports and photos for Monitor Work Progress,
        with one delayed job and one flagged job."""
        today = timezone.localdate()

        def at(days_ago, hour, minute=0):
            return timezone.make_aware(datetime.combine(today - timedelta(days=days_ago), time(hour, minute)))

        def arrive(job, days_ago, out=True):
            TimeLog.objects.create(job=job, arrived_at=at(days_ago, 9),
                                   clocked_out_at=at(days_ago, 16) if out else None)

        def report(job, days_ago, percent, details, photos=()):
            r = ProgressReport.objects.create(job=job, author=job.handyman, report_date=today - timedelta(days=days_ago),
                                              details=details, percent_complete=percent)
            ProgressReport.objects.filter(pk=r.pk).update(updated_at=at(days_ago, 16, 30))
            for i, caption in enumerate(photos, 1):
                ev = WorkEvidence.objects.create(
                    job=job,
                    report=r,
                    uploaded_by=job.handyman,
                    caption=caption,
                    image=self.photo(
                        f'{job.reference.lower()}_{days_ago}_{i}.png', i
                    ),
                )
                WorkEvidence.objects.filter(pk=ev.pk).update(uploaded_at=at(days_ago, 16, 10 + i))

        # Delayed: due 2 days ago and still in progress (waiting for a part)
        late = Job.objects.create(customer=customers[0], handyman=handymen[0], service_name='Plumbing',
                                  description='Kitchen pipe repair and replacement', address='12 Royal Road, Port Louis',
                                  status=Job.IN_PROGRESS, scheduled_start=at(6, 9), due_date=today - timedelta(days=2))
        Job.objects.filter(pk=late.pk).update(created_at=at(8, 10, 30))
        arrive(late, 6)
        report(late, 6, 10, 'Met the customer on site, confirmed the work and photographed the damaged pipe.',
               ['Damaged pipe before work'])
        report(late, 5, 35, 'Turned off the water and removed the damaged pipe section. Site ready for the new pipes.',
               ['Old pipe removed', 'Water supply isolated'])
        report(late, 4, 65, 'New supply pipes fitted and joints tightened. First leak check passed.',
               ['Pipework overview', 'New supply connection', 'Under-sink joint', 'Leak check'])
        report(late, 2, 65, 'Waiting for a replacement elbow fitting before the final pressure test.',
               ['Missing fitting'])

        # Flagged: on time, but the latest photo does not match the report
        flagged = Job.objects.create(customer=customers[1], handyman=handymen[1], service_name='Electrical',
                                     description='Living room rewiring', address='5 Rue Pope Hennessy, Curepipe',
                                     status=Job.IN_PROGRESS, scheduled_start=at(3, 9), due_date=today + timedelta(days=2),
                                     is_flagged=True, flagged_by=admin, flagged_at=at(0, 9, 15),
                                     flag_reason='The photo uploaded yesterday shows a different room from the one in the report.')
        Job.objects.filter(pk=flagged.pk).update(created_at=at(5, 11))
        arrive(flagged, 3)
        report(flagged, 3, 30, 'Old wiring traced and the circuit switched off. Started removing old sockets.',
               ['Old socket removed'])
        report(flagged, 1, 50, 'New cables run along the living room wall. Sockets fitted on one side.',
               ['New sockets fitted'])

        # On time and in progress (Wall painting)
        job = report_jobs['changes_requested']
        Job.objects.filter(pk=job.pk).update(due_date=today + timedelta(days=3))
        arrive(job, 1)
        report(job, 1, 40, 'Walls washed, cracks filled and sanded. Masking done around the windows.',
               ['Walls prepared', 'Cracks filled'])
        arrive(job, 0, out=False)
        report(job, 0, 55, 'First coat applied to two walls.', ['First coat'])

        # Completed (Water heater service)
        job = report_jobs['paid']
        Job.objects.filter(pk=job.pk).update(due_date=today - timedelta(days=5),
                                             completion_notes='Old element replaced and thermostat set to 60°C. '
                                                              'The tank was refilled and tested; no leaks.')
        arrive(job, 6)
        report(job, 6, 50, 'Drained the tank and removed the old heating element.', ['Tank drained'])
        report(job, 5, 100, 'New element and thermostat fitted. Tank refilled and tested.',
               ['New element fitted', 'Thermostat set'])

        # Assigned, not started yet
        for key, days in [('accepted', 4), ('accepted_waiting', 6)]:
            Job.objects.filter(pk=report_jobs[key].pk).update(due_date=today + timedelta(days=days))

    def registration_documents(self):
        """Registration Verification: Jean has his ID, BRN document and BRN number, so he can be approved. Amir
        has no BRN, so Approve is blocked until he adds it on his status page."""
        from accounts.models import HandymanProfile, ProviderDocument as D
        for username, kinds in [('demo_jean', [D.KIND_ID, D.KIND_BRN, D.KIND_CERTIFICATE]),
                                ('demo_amir', [D.KIND_ID, D.KIND_CERTIFICATE])]:
            profile = HandymanProfile.objects.filter(user__username=username).first()
            if profile is None:
                continue
            if D.KIND_BRN in kinds:
                profile.brn_number = 'C07012345'
                profile.save()
            for n, kind in enumerate(kinds, 1):
                name = f'{username}_{kind}.png'
                D.objects.create(profile=profile, kind=kind, file=self.photo(name, n), original_name=name)

    def receipt_image(self, name, amount):
        """A small image that looks like a shop receipt."""
        from PIL import Image, ImageDraw
        img = Image.new('RGB', (300, 420), (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.text((24, 22), 'HARDWARE STORE LTD', fill=(40, 50, 70))
        for y in range(70, 300, 28):
            d.line([24, y, 200, y], fill=(170, 180, 195), width=3)
            d.line([230, y, 276, y], fill=(170, 180, 195), width=3)
        d.line([24, 330, 276, 330], fill=(40, 50, 70), width=2)
        d.text((24, 350), f'TOTAL  MUR {amount}', fill=(40, 50, 70))
        buf = BytesIO()
        img.save(buf, 'PNG')
        return ContentFile(buf.getvalue(), name=name)

    def photo(self, name, n):
        """A small plain image to stand in for a site photograph."""
        from PIL import Image, ImageDraw
        colours = [(203, 221, 240), (226, 214, 196), (210, 228, 214), (232, 215, 222)]
        img = Image.new('RGB', (480, 320), colours[(n - 1) % len(colours)])
        d = ImageDraw.Draw(img)
        d.rectangle([60, 70, 420, 250], outline=(70, 90, 120), width=6)
        d.line([60, 250, 200, 140, 300, 210, 360, 160, 420, 250], fill=(70, 90, 120), width=6)
        d.ellipse([320, 95, 370, 145], fill=(240, 170, 80))
        buf = BytesIO()
        img.save(buf, 'PNG')
        return ContentFile(buf.getvalue(), name=name)

    # -------------------------------------------------------------------- links
    def held_quotations(self, admin, customers, handymen):
        """Quotation checks: one held quotation for each reason, and one the admin returned to the handyman.
        Gives a usual price range and keywords to the catalogue services (Manage Services) when the admin
        has not set them yet; these are rough demo values for the team to replace."""
        ranges = {'Tap replacement': ('500', '4000', 'tap, mixer, valve, washer'),
                  'Pipe leak repair': ('800', '6000', 'leak, pipe, fitting, joint, plumbing'),
                  'Socket and switch repair': ('300', '3000', 'socket, switch, plug, outlet'),
                  'Light fitting installation': ('500', '5000', 'light, lamp, fitting, bulb, wiring'),
                  'Air conditioner installation': ('3000', '25000', 'aircon, air conditioner, unit, split, install'),
                  'Air conditioner servicing': ('800', '5000', 'aircon, service, clean, filter, gas'),
                  'Refrigerator repair': ('800', '8000', 'fridge, refrigerator, freezer, cooling'),
                  'Washing machine repair': ('800', '7000', 'washing machine, drum, motor, drain'),
                  'Door and lock repair': ('500', '6000', 'door, lock, hinge, handle, key'),
                  'Furniture assembly': ('500', '5000', 'furniture, assemble, wardrobe, bed, table'),
                  'Shelf installation': ('400', '4000', 'shelf, shelves, bracket, wall'),
                  'Home deep cleaning': ('1500', '10000', 'clean, cleaning, house, rooms'),
                  'Post-renovation cleaning': ('2500', '15000', 'clean, dust, renovation, debris'),
                  'Electrical repair': ('500', '8000', 'electrical, wiring, breaker, power, fault'),
                  'Hedge trimming': ('500', '4000', 'hedge, trim, bush, garden'),
                  'Lawn mowing': ('400', '3000', 'lawn, grass, mow, garden'),
                  'Exterior painting': ('5000', '60000', 'paint, exterior, wall, facade'),
                  'Interior wall painting': ('2000', '30000', 'paint, wall, room, ceiling'),
                  'Drain unblocking': ('500', '4000', 'drain, blocked, sink, toilet, pipe'),
                  'Water heater installation': ('2500', '20000', 'water heater, geyser, solar, hot water')}
        services = {}
        for name, (low, high, words) in ranges.items():
            svc = Service.objects.filter(name=name).first()
            if svc is None:
                continue
            if svc.price_min is None and svc.price_max is None:
                svc.price_min, svc.price_max = Decimal(low), Decimal(high)
                svc.keywords = svc.keywords or words
                svc.save(update_fields=['price_min', 'price_max', 'keywords'])
            services[name] = svc
        # (key, category, service, customer, handyman, labour, work to be done, parts or areas)
        rows = [('held_price', 'Plumbing', 'Tap replacement', 0, 0, '6000',
                 'Replace the kitchen mixer tap and both isolating valves', 'Kitchen sink'),
                ('held_short', 'Electrical', 'Socket and switch repair', 1, 1, '900', 'Fix socket', 'Kitchen'),
                ('held_hours', 'Plumbing', 'Tap replacement', 1, 0, '1200',
                 'Replace the leaking bathroom tap and test for leaks', 'Bathroom basin'),
                ('held_mismatch', 'Plumbing', 'Pipe leak repair', 2, 0, '1500',
                 'Paint the bedroom walls with two coats of emulsion', 'Bedroom'),
                ('returned', 'Electrical', 'Light fitting installation', 3, 1, '350',
                 'Install the new ceiling light in the hallway and test it', 'Hallway ceiling')]
        for key, category, service, c, h, labour, work, parts in rows:
            svc = services.get(service)
            if svc is None:
                continue
            req = ServiceRequest.objects.create(
                materials_confirmed_at=timezone.now(),      # the administrator already confirmed who provides them
                customer=customers[c], service_category=category, problem_description=f'Demo request: {service}.',
                service_address='12 Royal Road, Port Louis', contact_name=customers[c].get_full_name(),
                contact_phone='5 123 4567', preferred_date=date(2026, 11, 25), preferred_slot='morning',
                status='assigned')
            ServiceRequestAssignment.objects.create(service_request=req, handyman=handymen[h],
                                                    status='accepted', sent_by=admin, responded_at=timezone.now())
            quote = submit_service_quotation(handymen[h], req, work_to_do=work, parts_or_areas=parts,
                                             labour_amount=labour, service=svc,
                                             estimated_hours=None if key == 'held_hours' else self.hours(labour))
            if key == 'returned' and quote.status == 'held':
                return_held(admin, quote, 'The price looks too low for a new light. Please check the labour and '
                                          'add the fitting if you are supplying it.')
            self.ids[key] = {'request': req.pk, 'quotation': quote.pk}

    def quotation_details(self, admin, customers, handymen):
        """A quotation with items the customer supplies (approved: demo_aisha adds the photos), and one that expired
        before the customer answered, so the request is open for another handyman."""
        rows = [('customer_supplies', 'Plumbing', 0, 'customer', '1800',
                 'Fit the customer\'s mixer tap and hoses and test for leaks', 'Kitchen sink',
                 [('Mixer tap, 1/2 inch', 1), ('Flexible hose, 40 cm', 2), ('PTFE tape', 1)]),
                ('expired', 'Plumbing', 3, 'handyman', '1500', 'Clear the blocked drain pipe and test the flow', 'Kitchen drain', [])]
        for key, category, c, provider, labour, work, parts, items in rows:
            req = ServiceRequest.objects.create(
                materials_confirmed_at=timezone.now(),      # the administrator already confirmed who provides them
                customer=customers[c], chosen_handyman=handymen[0], service_category=category,
                problem_description=f'Demo request: {work}.',
                service_address='12 Royal Road, Port Louis', contact_name=customers[c].get_full_name(),
                contact_phone='5 123 4567', preferred_date=date(2026, 11, 25), preferred_slot='morning',
                status='assigned', materials_provider=provider)
            ServiceRequestAssignment.objects.create(service_request=req, handyman=handymen[0],
                                                    status='accepted', sent_by=admin, responded_at=timezone.now())
            quote = submit_service_quotation(
                handymen[0], req, work_to_do=work, parts_or_areas=parts, labour_amount=labour,
                estimated_hours=self.hours(labour),
                customer_materials=[{'description': d, 'quantity': q} for d, q in items])
            if key == 'expired':
                Quotation.objects.filter(pk=quote.pk).update(valid_until=timezone.localdate() - timedelta(days=1))
                quote.refresh_from_db()
                expire_quotation(quote)
            else:
                quote.accept(customers[c])
                issue_if_ready(req)
            self.ids[key] = {'request': req.pk, 'quotation': quote.pk}

    def higher_costs(self, admin, customers, handymen):
        """Higher material cost, sent by the handyman before buying: one waiting for the customer, one approved
        (the handyman can buy and upload receipts), one declined (the request is cancelled)."""
        svc = Service.objects.filter(name='Tap replacement').first()
        materials = [{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '850'},
                     {'description': 'Isolating valve', 'quantity': '2', 'unit_price': '150'}]
        dearer = [{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '1050'},
                  {'description': 'Isolating valve', 'quantity': '2', 'unit_price': '175'}]
        for key, c, h in (('higher_waiting', 0, 0), ('higher_approved', 1, 0), ('higher_declined', 2, 0)):
            req = ServiceRequest.objects.create(
                materials_confirmed_at=timezone.now(),      # the administrator already confirmed who provides them
                customer=customers[c], service_category='Plumbing', problem_description='Demo request: Tap replacement.',
                service_address='12 Royal Road, Port Louis', contact_name=customers[c].get_full_name(),
                contact_phone='5 123 4567', preferred_date=date(2026, 12, 15), preferred_slot='morning',
                status='assigned', materials_provider=ServiceRequest.MATERIALS_HANDYMAN)
            ServiceRequestAssignment.objects.create(service_request=req, handyman=handymen[h],
                                                    status='accepted', sent_by=admin, responded_at=timezone.now())
            quote = submit_service_quotation(handymen[h], req, work_to_do='Replace the kitchen mixer tap and both isolating valves',
                                             parts_or_areas='Kitchen sink', labour_amount='1200', materials=materials,
                                             service=svc)
            if quote.status != 'sent':
                continue
            quote.accept(customers[c])
            purchase = MaterialPurchaseRequest.objects.get(quotation=quote)
            extra = send_higher_cost(handymen[h], purchase, materials=dearer,
                                     reason='The hardware shop raised its prices: the mixer tap is now MUR 1,050 '
                                            'and each valve MUR 175.')
            if key == 'higher_approved':
                answer_higher_cost(customers[c], extra, 'accept')
            elif key == 'higher_declined':
                answer_higher_cost(customers[c], extra, 'decline')
            self.ids[key] = {'request': req.pk, 'quotation': quote.pk, 'higher': extra.pk}

    def print_links(self):
        quotes = {}
        for key, service in [('sent', 'Ceiling fan installation'), ('changes', 'Wall painting'),
                             ('revised', 'Deck staining'), ('accepted', 'Garden fence repair'),
                             ('labour_only', 'Light switch replacement'), ('paid', 'Water heater service'),
                             ('declined', 'Roof gutter cleaning'), ('cancelled', 'Shower installation')]:
            q = (Quotation.objects.filter(request__customer__username__startswith='demo_', quotation_type='service',
                                          request__service_category=service)
                 .exclude(status='replaced').first())
            if q:
                quotes[key] = q
        out = self.stdout.write
        out('\nService Quotations (the handyman sends one quotation straight to the customer)')
        out(f'  Handyman, log in as demo_marcus or demo_alex:  {BASE}/payments/handyman/estimates/')
        out(f'  Customer, log in as demo_aisha / demo_priya / demo_david / demo_sarah:  {BASE}/payments/my/quotations/')
        out(f'  Admin list:        {BASE}/payments/quotations/')
        out('\nQuotation details (admin)')
        for key, label in [('sent', 'Sent, awaiting customer'), ('changes', 'Changes asked'), ('revised', 'Revised (version 2)'),
                           ('accepted', 'Approved, receipts uploaded'), ('labour_only', 'Approved, no materials'),
                           ('paid', 'Paid'), ('declined', 'Declined'), ('cancelled', 'Cancelled')]:
            if key in quotes:
                out(f'  {label + ":":30} {BASE}/payments/quotations/{quotes[key].pk}/')
        held = Quotation.objects.filter(request__customer__username__startswith='demo_', status__in=['held', 'returned'])
        if held.exists():
            out('\nQuotation checks (held for the admin, or returned to the handyman)')
            for q in held.order_by('created_at'):
                label = f"{'Returned' if q.status == 'returned' else 'Held'}, {q.service.name if q.service else ''}:"
                out(f'  {label:30} {BASE}/payments/quotations/{q.pk}/')
        higher = (Quotation.objects.filter(request__customer__username__startswith='demo_', quotation_type='extra')
                  .exclude(status='replaced').order_by('created_at'))
        if higher.exists():
            out('\nHigher material cost (sent by the handyman before buying)')
            out(f'  Handyman, log in as demo_marcus:  {BASE}/payments/handyman/materials/')
            for q in higher:
                label = {'sent': 'Waiting for the customer', 'accepted': 'Approved, buy now',
                         'declined': 'Declined, request cancelled'}.get(q.status, q.get_status_display())
                out(f'  {label + " (" + q.request.customer.username + "):":42} {BASE}/payments/my/quotations/{q.pk}/')
        if 'accepted' in quotes:
            out('\nPayment Status (receipt example: final quotation waits for job completion, customer confirmation and receipt review)')
            out(f'  {BASE}/admin-portal/payments/{quotes["accepted"].request_id}/')
        ready = Quotation.objects.filter(request__customer__username__startswith='demo_', quotation_type='final',
                                         based_on__payment__isnull=True).first()
        if ready:
            out('\nPayment Status (final material quotation sent after job completion and receipt review)')
            out(f'  {BASE}/admin-portal/payments/{ready.request_id}/')
        out('\nLists')
        out(f'  Materials:         {BASE}/payments/materials/')
        out(f'  Private feedback:  {BASE}/reviews/admin/')
        out(f'  Work progress:     {BASE}/admin-portal/work-progress/')
        out(f'  Manage users:      {BASE}/admin-portal/users/')
        out(f'  Appointments:      {BASE}/admin-portal/appointments/')
        out(f'  Service requests:  {BASE}/bookings/admin/requests/')
        out(f'  Archive:           {BASE}/archive/   (the first signed-in visit archives the old demo records)')
        late = Job.objects.filter(customer__username__startswith='demo_', is_flagged=False,
                                  description='Kitchen pipe repair and replacement').first()
        if late:
            out('\nWork progress (delayed job)')
            out(f'  Job progress:      {BASE}/admin-portal/work-progress/{late.pk}/')
            out(f'  Daily reports:     {BASE}/admin-portal/work-progress/{late.pk}/reports/')
            out(f'  Evidence:          {BASE}/admin-portal/work-progress/{late.pk}/evidence/')
        out('')
