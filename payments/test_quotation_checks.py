"""Quotation checks: a Service Quotation that fails a check is held for the administrator instead of being
sent. The administrator approves it (sent to the customer) or returns it to the handyman, whose new version
is checked again."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse

from notifications.models import Notification
from services.models import Service, ServiceCategory

from .models import Quotation
from .quotations import approve_held, return_held, revise_service_quotation, services_for
from .test_service_quotation import ServiceFlowBase


class QuotationCheckTests(ServiceFlowBase):
    """Labour 1000 + fee 150 + materials 900 = 2050 (see ServiceFlowBase.submit)."""

    def setUp(self):
        super().setUp()
        self.category = ServiceCategory.objects.create(name='Test plumbing')
        self.tap = Service.objects.create(category=self.category, name='Tap fitting', description='Taps and mixers',
                                          price_min=Decimal('500'), price_max=Decimal('3000'), keywords='washer, valve')
        self.drain = Service.objects.create(category=self.category, name='Drain clearing')
        self.req.service_category = 'Test plumbing'
        self.req.save()

    def test_passes_and_is_sent(self):
        q = self.submit(service=self.tap, materials=[])                 # 1000 + 150 = 1150, inside 500-3000
        self.assertEqual((q.status, q.hold_reasons, q.service), ('sent', '', self.tap))
        self.assertTrue(Notification.objects.filter(recipient=self.customer).exists())

    def test_price_outside_the_range(self):
        q = self.submit(service=self.tap)                                # 2050 is fine
        self.assertEqual(q.status, 'sent')
        q.request_revision(self.customer, 'Add the second tap')
        q2 = revise_service_quotation(self.handyman, q, work_to_do='Replace the leaking kitchen tap and washer',
                                      parts_or_areas='Kitchen sink', labour_amount='5000', service=self.tap)
        self.assertEqual(q2.status, 'held')                              # new versions are checked again
        self.assertIn('Price', q2.hold_reasons)
        self.assertFalse(Notification.objects.filter(recipient=self.customer, title__startswith='Revised').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.admin, title__startswith='Quotation held').exists())

    def test_no_range_means_no_price_check(self):
        q = self.submit(service=self.drain, work_to_do='Clear the blocked drain under the sink',
                        labour_amount='90000', materials=[])
        self.assertEqual(q.status, 'sent')

    def test_too_short(self):
        q = self.submit(service=self.tap, work_to_do='Replace tap')
        self.assertEqual(q.status, 'held')
        self.assertIn('Too short', q.hold_reasons)

    @override_settings(QUOTATION_MIN_WORDS=2)
    def test_minimum_words_is_a_setting(self):
        self.assertEqual(self.submit(service=self.tap, work_to_do='Replace tap').status, 'sent')

    def test_does_not_match(self):
        q = self.submit(service=self.tap, work_to_do='Paint the bedroom walls with two coats', parts_or_areas='Bedroom')
        self.assertEqual(q.status, 'held')
        self.assertIn('Does not match', q.hold_reasons)

    def test_matches_a_keyword_or_a_service_in_the_category(self):
        q = self.submit(service=self.tap, work_to_do='Change the valves under the basin today', parts_or_areas='Basin')
        self.assertEqual(q.status, 'sent')                               # "valve" is a keyword of the service

    def test_several_reasons_are_all_listed(self):
        q = self.submit(service=self.tap, work_to_do='Paint walls', parts_or_areas='Bedroom', labour_amount='9000')
        self.assertEqual(len(q.hold_reason_list), 3)

    def test_unknown_category_and_no_service_skips_price_and_match(self):
        self.req.service_category = 'Something else'
        self.req.save()
        self.assertEqual(self.submit(work_to_do='Paint the bedroom walls with two coats').status, 'sent')

    def test_service_must_be_one_of_the_list(self):
        other = Service.objects.create(category=ServiceCategory.objects.create(name='Other'), name='Lawn mowing')
        self.assertNotIn(other, services_for(self.req))
        with self.assertRaises(ValidationError):
            self.submit(service=other)

    def test_admin_approves_and_it_is_sent(self):
        q = self.submit(service=self.tap, work_to_do='Replace tap')
        with self.assertRaises(ValidationError):
            approve_held(self.customer, q)                               # only an administrator
        approve_held(self.admin, q)
        q.refresh_from_db()
        self.assertEqual((q.status, q.checked_by), ('sent', self.admin))
        self.assertTrue(Notification.objects.filter(recipient=self.customer, title__startswith='New quotation').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__startswith='Quotation approved').exists())
        with self.assertRaises(ValidationError):
            approve_held(self.admin, q)                                  # already sent

    def test_admin_returns_it_and_the_new_version_is_checked(self):
        q = self.submit(service=self.tap, work_to_do='Replace tap')
        with self.assertRaises(ValidationError):
            return_held(self.admin, q, '  ')                             # a reason is needed
        return_held(self.admin, q, 'Describe the work properly.')
        q.refresh_from_db()
        self.assertEqual((q.status, q.admin_note), ('returned', 'Describe the work properly.'))
        self.assertTrue(Notification.objects.filter(recipient=self.handyman, title__startswith='Quotation returned').exists())
        q2 = revise_service_quotation(self.handyman, q, work_to_do='Replace the leaking kitchen tap and washer',
                                      parts_or_areas='Kitchen sink', labour_amount='1000', service=self.tap)
        q.refresh_from_db()
        self.assertEqual((q.status, q2.status, q2.revision_number), ('replaced', 'sent', 2))

    def test_customer_never_sees_held_or_returned(self):
        q = self.submit(service=self.tap, work_to_do='Replace tap')
        self.client.login(username='cus', password='x')
        self.assertEqual(self.client.get(reverse('payments:quotation_detail', args=[q.pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse('payments:my_quotations')), q.number)
        self.assertEqual(self.client.get(reverse('payments:quotation_pdf', args=[q.pk])).status_code, 403)
        with self.assertRaises(ValidationError):
            q.accept(self.customer)
        return_held(self.admin, q, 'Too short')
        revise_service_quotation(self.handyman, q, work_to_do='Replace the leaking kitchen tap and washer',
                                 parts_or_areas='Kitchen sink', labour_amount='1000', service=self.tap)
        self.assertEqual(self.client.get(reverse('payments:quotation_detail', args=[q.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('payments:quotation_pdf', args=[q.pk])).status_code, 403)

    def test_admin_pages(self):
        q = self.submit(service=self.tap, work_to_do='Replace tap')
        self.client.login(username='adm', password='x')
        self.assertContains(self.client.get(reverse('payments:quotation_list')), 'Held for your check')
        page = self.client.get(reverse('payments:quotation_detail_admin', args=[q.pk]))
        self.assertContains(page, 'Too short')
        self.assertContains(page, 'Approve and Send')
        self.client.post(reverse('payments:quotation_check', args=[q.pk]), {'action': 'return', 'note': ''})
        q.refresh_from_db()
        self.assertEqual(q.status, 'held')                               # no reason: refused
        self.client.post(reverse('payments:quotation_check', args=[q.pk]), {'action': 'approve'})
        q.refresh_from_db()
        self.assertEqual(q.status, 'sent')

    def test_handyman_pages(self):
        self.client.login(username='han', password='x')
        response = self.client.post(reverse('payments:estimate_submit', args=[self.req.pk]), {
            'service': str(self.tap.pk), 'work_to_do': 'Replace tap', 'parts_or_areas': 'Kitchen',
            'labour_amount': '800', 'estimated_hours': '2', 'note': ''})
        q = Quotation.objects.get(quotation_type='service')
        self.assertEqual(q.status, 'held')
        page = self.client.get(response.url)
        self.assertContains(page, 'The administrator is checking this quotation')
        return_held(self.admin, q, 'Say which tap.')
        page = self.client.get(reverse('payments:handyman_quotation_detail', args=[q.pk]))
        self.assertContains(page, 'Say which tap.')
        self.assertContains(page, reverse('payments:handyman_quotation_revise', args=[q.pk]))
        self.assertContains(self.client.get(reverse('payments:handyman_quotation_revise', args=[q.pk])),
                            'The administrator returned it')

    def test_manage_services_saves_the_range(self):
        self.client.login(username='adm', password='x')
        url = reverse('accounts_admin:edit_service', args=[self.drain.pk])
        data = {'name': 'Drain clearing', 'category': self.category.pk, 'description': 'Blocked drains',
                'availability': 'active', 'price_min': '900', 'price_max': '400', 'keywords': 'drain, blocked'}
        self.client.post(url, data)
        self.drain.refresh_from_db()
        self.assertIsNone(self.drain.price_min)                          # lowest above highest: refused
        data['price_max'] = '4000'
        self.client.post(url, data)
        self.drain.refresh_from_db()
        self.assertEqual((self.drain.price_min, self.drain.price_max, self.drain.keywords),
                         (Decimal('900.00'), Decimal('4000.00'), 'drain, blocked'))
