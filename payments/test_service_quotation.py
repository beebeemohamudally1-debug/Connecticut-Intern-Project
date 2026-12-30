"""Service Quotation, step 1: the new fields and lines, the fee setting, and the migration that
fills lines for the older labour and material quotations."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.http import HttpResponse
from django.test import TestCase, TransactionTestCase, override_settings

from bookings.models import ServiceRequest
from .models import Quotation, QuotationLine, processing_fee_percent

User = get_user_model()


class FeeSettingTests(TestCase):
    def test_default_fee_is_15_percent(self):
        self.assertEqual(processing_fee_percent(), Decimal('15.00'))

    @override_settings(PROCESSING_FEE_PERCENT='12.5')
    def test_fee_can_be_set_in_settings(self):
        self.assertEqual(processing_fee_percent(), Decimal('12.5'))


class QuotationLineTests(TestCase):
    def test_lines_belong_to_one_quotation_in_order(self):
        admin = User.objects.create_user('adm', password='x', role='admin')
        customer = User.objects.create_user('cus', password='x', role='customer')
        req = ServiceRequest.objects.create(customer=customer)
        q = Quotation.objects.create(request=req, quotation_type=Quotation.SERVICE, work_description='Tap',
                                     total_amount=Decimal('1450.00'), created_by=admin)
        QuotationLine.objects.create(quotation=q, line_type='fee', description='Fee', unit_price=150, total=150, position=2)
        QuotationLine.objects.create(quotation=q, line_type='labour', description='Fit tap', unit_price=1000,
                                     total=1000, position=1)
        QuotationLine.objects.create(quotation=q, line_type='material', description='Tap', quantity=2,
                                     unit_price=150, total=300, position=3)
        self.assertEqual([line.line_type for line in q.lines.all()], ['labour', 'fee', 'material'])


class FillLinesMigrationTests(TransactionTestCase):
    """0008 gives each older quotation its lines and amounts and changes nothing else."""
    before = [('payments', '0007_service_quotation_lines')]
    after = [('payments', '0008_fill_quotation_lines')]

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_old_quotations_get_lines(self):
        apps = self.migrate(self.before)
        Estimate = apps.get_model('payments', 'LabourEstimate')
        Quote = apps.get_model('payments', 'Quotation')
        Purchase = apps.get_model('payments', 'MaterialPurchaseRequest')

        # users and requests use the current models: these migrations do not touch their tables
        admin = User.objects.create_user('a', password='x', role='admin')
        handyman = User.objects.create_user('h', password='x', role='handyman')
        customer = User.objects.create_user('c', password='x', role='customer')
        req = ServiceRequest.objects.create(customer=customer)
        est = Estimate.objects.create(request_id=req.pk, handyman_id=handyman.pk, amount=Decimal('1000.00'),
                                      breakdown='Replace tap', status='approved')
        labour = Quote.objects.create(request_id=req.pk, quotation_type='labour', labour_estimate=est,
                                      work_description='Replace tap', total_amount=Decimal('1150.00'),
                                      status='accepted', created_by_id=admin.pk)
        material = Quote.objects.create(request_id=req.pk, quotation_type='material', work_description='Materials',
                                        total_amount=Decimal('400.00'), status='sent', created_by_id=admin.pk)
        Purchase.objects.create(request_id=req.pk, handyman_id=handyman.pk, items='1 tap, 2 washers',
                                estimated_cost=Decimal('400.00'), status='forwarded', quotation=material)

        apps = self.migrate(self.after)
        Quote = apps.get_model('payments', 'Quotation')
        labour, material = Quote.objects.get(pk=labour.pk), Quote.objects.get(pk=material.pk)

        self.assertEqual((labour.labour_amount, labour.fee_amount, labour.fee_percent),
                         (Decimal('1000.00'), Decimal('150.00'), Decimal('15.00')))
        self.assertEqual([(l.line_type, l.total) for l in labour.lines.order_by('position')],
                         [('labour', Decimal('1000.00')), ('fee', Decimal('150.00'))])
        self.assertEqual(material.materials_amount, Decimal('400.00'))
        self.assertEqual(material.lines.get().description, '1 tap, 2 washers')
        # type, status and total are unchanged
        self.assertEqual((labour.quotation_type, labour.status, labour.total_amount),
                         ('labour', 'accepted', Decimal('1150.00')))
        self.assertEqual((material.quotation_type, material.status), ('material', 'sent'))


# ================================================================ step 2 to 6: the flow
from datetime import date

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from bookings.models import ServiceRequestAssignment
from bookings.services import service_payment_readiness
from notifications.models import Notification
from services.models import Service

from .models import Invoice, LabourEstimate, MaterialPurchaseRequest, invoice_quotations
from .quotations import revise_service_quotation, submit_service_quotation, versions

MATERIALS = [{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '850'},
             {'description': 'Washer', 'quantity': '4', 'unit_price': '12.50'},
             {'description': '', 'quantity': '', 'unit_price': ''}]          # empty rows are skipped


class ServiceFlowBase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('adm', password='x', role='admin', is_staff=True)
        self.customer = User.objects.create_user('cus', password='x', role='customer')
        self.handyman = User.objects.create_user('han', password='x', role='handyman')
        # Who provides the materials is already confirmed (Settings has that step on by default)
        self.req = ServiceRequest.objects.create(customer=self.customer, materials_confirmed_at=timezone.now())
        ServiceRequestAssignment.objects.create(service_request=self.req, handyman=self.handyman, status='accepted')

    def any_service(self):
        """A service for the handyman form (the request has no category, so every active service is listed)."""
        return str(Service.objects.active().first().pk)

    def submit(self, **over):
        data = dict(work_to_do='Replace the leaking kitchen tap and washer', parts_or_areas='Kitchen sink', labour_amount='1000',
                    materials=MATERIALS, note='Two hours on site')
        data.update(over)
        return submit_service_quotation(self.handyman, self.req, **data)


class SubmitTests(ServiceFlowBase):
    def test_fee_on_labour_only_and_lines(self):
        q = self.submit()
        self.assertEqual((q.quotation_type, q.status), ('service', 'sent'))
        self.assertEqual((q.labour_amount, q.fee_percent, q.fee_amount, q.materials_amount, q.total_amount),
                         (Decimal('1000.00'), Decimal('15.00'), Decimal('150.00'), Decimal('900.00'), Decimal('2050.00')))
        self.assertEqual([l.line_type for l in q.lines.all()], ['labour', 'material', 'material', 'fee'])
        self.assertIsNotNone(q.sent_at)
        self.assertEqual(q.handyman, self.handyman)

    def test_customer_is_notified(self):
        q = self.submit()
        n = Notification.objects.get(recipient=self.customer)
        self.assertEqual(n.url, reverse('payments:quotation_detail', args=[q.pk]))

    def test_materials_kept_for_receipts(self):
        q = self.submit()
        purchase = MaterialPurchaseRequest.objects.get(request=self.req)
        self.assertEqual((purchase.quotation, purchase.estimated_cost, purchase.status), (q, Decimal('900.00'), 'forwarded'))

    def test_no_materials_no_purchase_record(self):
        q = self.submit(materials=[])
        self.assertEqual(q.materials_amount, 0)
        self.assertFalse(MaterialPurchaseRequest.objects.exists())

    def test_rules(self):
        stranger = User.objects.create_user('h2', password='x', role='handyman')
        with self.assertRaises(ValidationError):
            submit_service_quotation(stranger, self.req, work_to_do='x', parts_or_areas='y', labour_amount='10')
        for bad in ({'work_to_do': ''}, {'parts_or_areas': ' '}, {'labour_amount': '0'},
                    {'materials': [{'description': '', 'quantity': '1', 'unit_price': '5'}]},
                    {'materials': [{'description': 'Tap', 'quantity': '0', 'unit_price': '5'}]},
                    {'materials': [{'description': 'Tap', 'quantity': '1.5', 'unit_price': '5'}]}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                self.submit(**bad)
        self.submit()
        with self.assertRaises(ValidationError):          # one live quotation per request
            self.submit()

    @override_settings(PROCESSING_FEE_PERCENT='10')
    def test_fee_follows_the_setting(self):
        self.assertEqual(self.submit(materials=[]).fee_amount, Decimal('100.00'))


class AnswerAndRevisionTests(ServiceFlowBase):
    def test_revision_creates_a_new_version(self):
        q1 = self.submit()
        q1.request_revision(self.customer, 'Cheaper tap please')
        q2 = revise_service_quotation(self.handyman, q1, work_to_do='Replace the leaking kitchen tap and washer',
                                      parts_or_areas='Kitchen sink', labour_amount='1000',
                                      materials=[{'description': 'Basic tap', 'quantity': '1', 'unit_price': '500'}])
        q1.refresh_from_db()
        self.assertEqual((q1.status, q2.status, q2.revision_number, q2.previous), ('replaced', 'sent', 2, q1))
        self.assertEqual(q2.total_amount, Decimal('1650.00'))
        self.assertEqual(versions(q1), [q2, q1])
        self.assertEqual(MaterialPurchaseRequest.objects.get().quotation, q2)

    def test_only_after_changes_asked_and_only_by_the_handyman(self):
        q = self.submit()
        with self.assertRaises(ValidationError):
            revise_service_quotation(self.handyman, q, work_to_do='a', parts_or_areas='b', labour_amount='5')
        q.request_revision(self.customer, 'Change it')
        other = User.objects.create_user('h3', password='x', role='handyman')
        with self.assertRaises(ValidationError):
            revise_service_quotation(other, q, work_to_do='a', parts_or_areas='b', labour_amount='5')

    def test_customer_answers_notify_the_handyman(self):
        q = self.submit()
        self.client.login(username='cus', password='x')
        self.client.post(reverse('payments:quotation_detail', args=[q.pk]), {'accept': '1'})
        q.refresh_from_db()
        self.assertEqual(q.status, 'accepted')
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__startswith='Quotation approved').exists())

    def test_invoice_is_issued_on_approval_with_the_quoted_materials(self):
        q = self.submit()
        q.accept(self.customer)
        self.assertEqual(invoice_quotations(self.req), (q, None))
        invoice = Invoice.issue_job(self.admin, self.req, date.today())       # spec 3.1: no waiting for receipts
        self.assertEqual((invoice.labour_amount, invoice.materials_amount, invoice.total_amount),
                         (Decimal('1150.00'), Decimal('900.00'), Decimal('2050.00')))

    def test_invoice_without_materials(self):
        q = self.submit(materials=[])
        q.accept(self.customer)
        invoice = Invoice.issue_job(self.admin, self.req, date.today())
        self.assertEqual((invoice.labour_amount, invoice.materials_amount, invoice.total_amount),
                         (Decimal('1150.00'), Decimal('0'), Decimal('1150.00')))
        self.assertEqual(invoice.labour_quotation, q)

    def test_scheduling_readiness_counts_the_service_quotation(self):
        q = self.submit(materials=[])
        self.assertFalse(service_payment_readiness(self.req)['labour_accepted'])
        q.accept(self.customer)
        self.assertTrue(service_payment_readiness(self.req)['labour_accepted'])


class PageTests(ServiceFlowBase):
    def test_service_quotation_pdf_keeps_its_document_title(self):
        q = self.submit()
        self.client.force_login(self.customer)
        with patch('payments.pdf_views.payment_document_pdf', return_value=HttpResponse(b'%PDF-test')) as render_pdf:
            response = self.client.get(reverse('payments:quotation_pdf', args=[q.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_pdf.call_args.args[0], 'Service Quotation')
        rows = render_pdf.call_args.args[4]
        self.assertTrue(any(row[0].startswith('Processing fee') for row in rows))

    def test_handyman_create_from_the_waiting_list(self):
        self.client.login(username='han', password='x')
        page = self.client.get(reverse('payments:my_estimates'))
        self.assertContains(page, reverse('payments:estimate_submit', args=[self.req.pk]))
        self.assertContains(self.client.get(reverse('payments:estimate_submit', args=[self.req.pk])), 'New quotation')
        response = self.client.post(reverse('payments:estimate_submit', args=[self.req.pk]), {
            'service': self.any_service(), 'work_to_do': 'Fix the leak under the bathroom basin', 'parts_or_areas': 'Bathroom', 'labour_amount': '800', 'note': '',
            'material_description': ['Seal', ''], 'material_quantity': ['2', ''], 'material_unit_price': ['50', '']})
        q = Quotation.objects.get(quotation_type='service')
        self.assertRedirects(response, reverse('payments:handyman_quotation_detail', args=[q.pk]))
        self.assertEqual(q.total_amount, Decimal('1020.00'))
        self.assertNotContains(self.client.get(reverse('payments:my_estimates')),
                               reverse('payments:estimate_submit', args=[self.req.pk]))

    def test_handyman_form_errors_keep_the_rows(self):
        self.client.login(username='han', password='x')
        response = self.client.post(reverse('payments:estimate_submit', args=[self.req.pk]), {
            'service': self.any_service(), 'work_to_do': 'Fix', 'parts_or_areas': 'Bath', 'labour_amount': '800',
            'material_description': [''], 'material_quantity': ['2'], 'material_unit_price': ['50']})
        self.assertContains(response, 'describe the item')
        self.assertFalse(Quotation.objects.exists())

    def test_handyman_revise_page(self):
        q = self.submit()
        q.request_revision(self.customer, 'Cheaper')
        self.client.login(username='han', password='x')
        self.assertContains(self.client.get(reverse('payments:handyman_quotation_detail', args=[q.pk])), 'Edit and Resend')
        page = self.client.get(reverse('payments:handyman_quotation_revise', args=[q.pk]))
        self.assertContains(page, 'Mixer tap')
        self.assertContains(page, 'Cheaper')

    def test_customer_sees_lines_and_fee(self):
        q = self.submit()
        self.client.login(username='cus', password='x')
        page = self.client.get(reverse('payments:quotation_detail', args=[q.pk]))
        self.assertContains(page, 'Mixer tap')
        self.assertContains(page, 'Processing fee (15% of labour)')

    def test_admin_pages_are_view_only(self):
        q = self.submit()
        self.client.login(username='adm', password='x')
        self.assertContains(self.client.get(reverse('payments:quotation_list')), q.number)
        detail = self.client.get(reverse('payments:quotation_detail_admin', args=[q.pk]))
        self.assertContains(detail, 'Quotation lines')
        self.assertNotContains(detail, reverse('payments:quotation_edit', args=[q.pk]))
        self.assertRedirects(self.client.get(reverse('payments:quotation_create', args=[self.req.pk])),
                             reverse('payments:quotation_list'))
        self.client.post(reverse('payments:quotation_send', args=[q.pk]))
        self.assertContains(self.client.get(reverse('payments:material_quotation_list')), q.number)

    def test_payment_status_reads_the_service_quotation(self):
        q = self.submit()
        q.accept(self.customer)
        self.client.login(username='adm', password='x')
        page = self.client.get(reverse('accounts_admin:payment_status', args=[self.req.pk]))
        self.assertContains(page, q.number)
        self.assertContains(page, 'Waiting for the handyman to upload them')
