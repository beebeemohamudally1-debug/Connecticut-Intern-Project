"""Admin Settings page: who can use it, what it checks, and that pages, PDFs and payments use its values."""
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import User
from bookings.models import ServiceRequest, ServiceRequestAssignment
from payments.models import Invoice, default_payment_instructions, inspection_fee, processing_fee_percent
from payments.test_service_quotation import ServiceFlowBase

from .models import SiteSettings
from .values import current

MEDIA = tempfile.mkdtemp(prefix='site-settings-tests-')


def picture(fmt='PNG', size=(64, 64), name='logo.png', content_type='image/png'):
    buffer = BytesIO()
    Image.new('RGB', size, '#2563EB').save(buffer, fmt)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)


def form_data(**over):
    data = {'tab': 'company', 'company_name': '', 'address': '', 'phone': '', 'email': '', 'support_hours': '',
            'brn': '', 'vat_number': '', 'bank_name': '', 'account_number': '', 'processing_fee_percent': '',
            'inspection_fee': '', 'quotation_hold_amount': ''}
    data.update(over)
    return data


@override_settings(MEDIA_ROOT=MEDIA)
class SettingsPageTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.admin = User.objects.create_user('adm', password='x', role='admin', is_staff=True,
                                              first_name='Mai', last_name='Admin')
        self.url = reverse('site_settings:settings')

    def test_only_admins(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)          # login first
        for role in ('customer', 'handyman'):
            user = User.objects.create_user(role, password='x', role=role)
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.client.post(self.url, form_data(company_name='Hacked')).status_code, 403)
        self.assertFalse(SiteSettings.objects.exists())

    def test_page_opens_with_the_values_in_use(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertContains(response, 'Settings')
        self.assertContains(response, 'placeholder="15.00"')                  # fee used while empty
        self.assertContains(response, 'Now showing the temporary logo.')
        self.assertFalse(SiteSettings.objects.exists())                       # opening it saves nothing

    def test_save_everything(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, form_data(
            tab='payments', company_name='HandyConnect Ltd', address='12 Royal Road', phone='+230 5712 3456',
            email='support@handyconnect.mu', brn='C26123456', vat_number='27654321', bank_name='MCB',
            account_number='000 444', processing_fee_percent='12.5', inspection_fee='650',
            quotation_hold_amount='20000', logo=picture()))
        self.assertRedirects(response, self.url + '?tab=payments', fetch_redirect_response=False)
        row = SiteSettings.objects.get()
        self.assertEqual((row.pk, row.company_name, row.brn, row.updated_by), (1, 'HandyConnect Ltd', 'C26123456', self.admin))
        self.assertTrue(row.logo.name.startswith('site/'))
        site = current()
        self.assertEqual((site.processing_fee_percent, site.inspection_fee, site.quotation_hold_amount),
                         (Decimal('12.50'), Decimal('650.00'), Decimal('20000.00')))
        page = self.client.get(self.url)
        self.assertContains(page, 'Settings saved')
        self.assertContains(page, 'Last changed by Mai Admin')
        self.assertContains(page, 'Replace logo')

    def test_wrong_values_are_refused_and_their_tab_opens(self):
        self.client.force_login(self.admin)
        cases = [
            (dict(processing_fee_percent='60'), 'payments'),
            (dict(inspection_fee='-1'), 'payments'),
            (dict(quotation_hold_amount='0'), 'payments'),
            (dict(email='not-an-email'), 'company'),
            (dict(logo=picture('GIF', name='logo.gif', content_type='image/gif')), 'documents'),
            (dict(logo=SimpleUploadedFile('logo.png', b'not a picture', content_type='image/png')), 'documents'),
        ]
        for data, tab in cases:
            response = self.client.post(self.url, form_data(**data))
            self.assertEqual(response.status_code, 200, data)
            self.assertEqual(response.context['tab'], tab, data)
            self.assertFalse(SiteSettings.objects.exists(), data)

    def test_logo_over_2_mb_is_refused(self):
        self.client.force_login(self.admin)
        big = SimpleUploadedFile('big.png', b'0' * (2 * 1024 * 1024 + 1), content_type='image/png')
        response = self.client.post(self.url, form_data(tab='documents', logo=big))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(SiteSettings.objects.exists())

    def test_replace_and_remove_logo(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, form_data(logo=picture(name='one.png')))
        first = SiteSettings.objects.get().logo
        storage, first_name = first.storage, first.name
        self.client.post(self.url, form_data(logo=picture(name='two.png')))
        second_name = SiteSettings.objects.get().logo.name
        self.assertNotEqual(first_name, second_name)
        self.assertFalse(storage.exists(first_name))                          # old picture removed
        self.client.post(self.url, form_data(remove_logo='on'))
        self.assertFalse(SiteSettings.objects.get().logo)
        self.assertFalse(storage.exists(second_name))
        self.assertEqual(current().logo_url, '')

    def test_logo_and_name_on_every_portal(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, form_data(company_name='HandyConnect Ltd', logo=picture()))
        logo_url = SiteSettings.objects.get().logo.url
        customer = User.objects.create_user('cus', password='x', role='customer')
        handyman = User.objects.create_user('han', password='x', role='handyman')
        pages = [(None, reverse('accounts:home')), (None, reverse('accounts:login')),
                 (self.admin, reverse('dashboard:admin_dashboard')), (customer, reverse('customer_portal:requests')),
                 (handyman, reverse('jobs:list'))]
        for user, url in pages:
            if user:
                self.client.force_login(user)
            else:
                self.client.logout()
            response = self.client.get(url)
            self.assertContains(response, logo_url, msg_prefix=url)
            self.assertContains(response, 'HandyConnect Ltd', msg_prefix=url)

    def test_company_name_in_tab_titles_and_copyright(self):
        SiteSettings.objects.create(company_name='Acme & Co')
        handyman = User.objects.create_user('han', password='x', role='handyman')
        home = self.client.get(reverse('accounts:home'))
        self.assertContains(home, 'Acme &amp; Co. All rights reserved.')
        self.assertNotContains(home, '<title>HandyConnect')
        self.client.force_login(self.admin)
        page = self.client.get(self.url)
        self.assertContains(page, '<title>Settings | Acme &amp; Co</title>', html=False)
        self.client.force_login(handyman)
        self.assertContains(self.client.get(reverse('jobs:list')), 'Acme &amp; Co')

    def test_title_unchanged_without_a_company_name(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.url), '<title>Settings | HandyConnect</title>')

    def test_contact_page_details(self):
        contact = reverse('accounts:contact')
        self.assertContains(self.client.get(contact), 'Support email address to be added')
        SiteSettings.objects.create(email='help@acme.mu', phone='+230 5712 3456', support_hours='Mon to Fri')
        response = self.client.get(contact)
        self.assertContains(response, 'href="mailto:help@acme.mu"')
        self.assertContains(response, 'href="tel:+23057123456"')
        self.assertContains(response, 'Mon to Fri')
        self.assertNotContains(response, 'Placeholder: contact details')

    def test_without_a_logo_the_temporary_logo_stays(self):
        response = self.client.get(reverse('accounts:home'))
        self.assertContains(response, '#hm-i-house')
        self.assertNotContains(response, '/media/site/')

    def test_sidebar_has_finance_section_and_settings(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.url)
        self.assertContains(response, 'Finance &amp; Accounting')
        self.assertContains(response, f'href="{self.url}" data-nav="settings"')


class FallbackTests(TestCase):
    """An empty field uses the old config/settings.py value."""

    def test_defaults_without_a_row(self):
        site = current()
        self.assertEqual((site.company_name, site.brn, site.vat_number), ('HandyConnect', 'Not configured', 'Not configured'))
        self.assertEqual((processing_fee_percent(), inspection_fee()), (Decimal('15.00'), Decimal('500.00')))
        self.assertIsNone(site.quotation_hold_amount)
        self.assertIn('[BANK NAME]', default_payment_instructions())
        self.assertTrue(site.logo_path.endswith('default_logo.png'))           # PDFs draw the temporary logo

    @override_settings(PROCESSING_FEE_PERCENT='12.5', INSPECTION_FEE='700', PAYMENT_BANK_NAME='SBM')
    def test_settings_py_still_works_when_the_field_is_empty(self):
        SiteSettings.objects.create(company_name='X')
        self.assertEqual((processing_fee_percent(), inspection_fee()), (Decimal('12.5'), Decimal('700')))
        self.assertIn('SBM', default_payment_instructions())

    @override_settings(PROCESSING_FEE_PERCENT='12.5')
    def test_saved_value_wins(self):
        SiteSettings.objects.create(processing_fee_percent=Decimal('10'), bank_name='MCB', account_number='123')
        self.assertEqual(processing_fee_percent(), Decimal('10'))
        self.assertEqual(default_payment_instructions(),
                         'Pay by bank transfer to MCB, account 123, using the invoice number as the reference.')


class PaymentValuesTests(ServiceFlowBase):
    """New quotations and invoices use the saved values; old ones keep theirs."""

    def test_new_fee_for_new_quotations_only(self):
        old = self.submit(materials=[])
        SiteSettings.objects.create(processing_fee_percent=Decimal('10'))
        old.refresh_from_db()
        self.assertEqual((old.fee_percent, old.fee_amount), (Decimal('15.00'), Decimal('150.00')))
        req2 = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(service_request=req2, handyman=self.handyman, status='accepted')
        self.req = req2
        new = self.submit(materials=[])
        self.assertEqual((new.fee_percent, new.fee_amount), (Decimal('10.00'), Decimal('100.00')))

    def test_inspection_invoice_uses_fee_and_bank(self):
        SiteSettings.objects.create(inspection_fee=Decimal('650'), bank_name='MCB', account_number='000 444')
        invoice = Invoice.issue_inspection(self.admin, self.req, timezone.localdate() + timedelta(days=5), 'Hidden leak')
        self.assertEqual(invoice.total_amount, Decimal('650.00'))
        self.assertIn('MCB, account 000 444', invoice.payment_instructions)

    def test_hold_amount(self):
        SiteSettings.objects.create(quotation_hold_amount=Decimal('2000'))
        held = self.submit()                                                  # 2050 is above 2000
        self.assertEqual(held.status, 'held')
        self.assertIn('High amount', held.hold_reasons)
        req2 = ServiceRequest.objects.create(customer=self.customer)
        ServiceRequestAssignment.objects.create(service_request=req2, handyman=self.handyman, status='accepted')
        self.req = req2
        self.assertEqual(self.submit(materials=[]).status, 'sent')           # 1150 goes straight to the customer

    def test_no_hold_amount_means_no_limit(self):
        self.assertEqual(self.submit(labour_amount='90000', materials=[]).status, 'sent')


@override_settings(MEDIA_ROOT=MEDIA)
class PdfTests(ServiceFlowBase):
    def test_invoice_pdf_uses_settings(self):
        from payments import pdf_documents
        SiteSettings.objects.create(company_name='HandyConnect Ltd', brn='C26123456', vat_number='27654321',
                                    address='12 Royal Road', email='support@handyconnect.mu')
        from PIL import ImageDraw
        drawn = []                                       # every piece of text drawn on the page
        real_text = ImageDraw.ImageDraw.text

        def text(self, xy, value, *args, **kwargs):
            drawn.append(str(value))
            return real_text(self, xy, value, *args, **kwargs)

        ImageDraw.ImageDraw.text = text
        try:
            response = pdf_documents.payment_document_pdf('Invoice', 'INV-2026-0001', timezone.localdate(), ['Customer'], [('Total', Decimal('10'))])
        finally:
            ImageDraw.ImageDraw.text = real_text
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertIn('HandyConnect Ltd', drawn)
        self.assertIn('BRN: C26123456   VAT: 27654321', drawn)
        self.assertIn('HandyConnect Ltd · 12 Royal Road', drawn)
        self.assertIn('support@handyconnect.mu', drawn)


@override_settings(MEDIA_ROOT=MEDIA)
class SeedSettingsCommandTests(TestCase):
    def test_fill_and_clear(self):
        from django.core.management import call_command
        call_command('seed_settings', '--logo', stdout=StringIO())
        row = SiteSettings.objects.get()
        self.assertEqual(row.brn, 'C00000000 (test)')
        self.assertTrue(row.logo)
        self.assertIsNone(row.processing_fee_percent)                     # undecided values stay empty
        self.assertIn('Test Bank', default_payment_instructions())
        logo_name, storage = row.logo.name, row.logo.storage
        call_command('seed_settings', '--clear', stdout=StringIO())
        row.refresh_from_db()
        self.assertEqual((row.brn, row.company_name), ('', ''))
        self.assertFalse(row.logo)
        self.assertFalse(storage.exists(logo_name))
        self.assertEqual(current().company_name, 'HandyConnect')
