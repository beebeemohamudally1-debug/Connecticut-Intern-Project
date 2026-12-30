"""Admin quotation lists: the server filters, counts and pages the rows (accounts/paging.py,
payments/admin_lists.py), and Quotation Details follows the section it was opened from."""
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.paging import PAGE_SIZE
from bookings.models import ServiceRequest, ServiceRequestAssignment

from .models import LabourEstimate, MaterialPurchaseRequest, Quotation
from .quotations import submit_service_quotation

MATERIALS = [{'description': 'Mixer tap', 'quantity': '1', 'unit_price': '850'}]
WORK = 'Replace the leaking kitchen tap and washer'


class ListPagesBase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user('adm', password='x', role='admin', is_staff=True)
        self.handyman = User.objects.create_user('han', password='x', role='handyman')
        self.ann = User.objects.create_user('ann', password='x', role='customer', first_name='Ann', last_name='Lee')
        self.bob = User.objects.create_user('bob', password='x', role='customer', first_name='Bob', last_name='Ray')
        self.client.force_login(self.admin)

    def request_for(self, customer):
        req = ServiceRequest.objects.create(customer=customer, materials_confirmed_at=timezone.now())
        ServiceRequestAssignment.objects.create(service_request=req, handyman=self.handyman, status='accepted')
        return req

    def quote(self, customer, work=WORK, materials=None):
        return submit_service_quotation(self.handyman, self.request_for(customer), work_to_do=work,
                                        parts_or_areas='Kitchen sink', labour_amount='1000',
                                        materials=materials if materials is not None else [], note='')


class PagerTests(ListPagesBase):
    def test_page_size_is_in_the_spec_range(self):
        self.assertTrue(5 <= PAGE_SIZE <= 10)

    def test_service_quotations_are_paged_on_the_server(self):
        quotes = [self.quote(self.ann) for _ in range(PAGE_SIZE + 2)]
        page1 = self.client.get(reverse('payments:quotation_list'))
        self.assertEqual(len(page1.context['quotations']), PAGE_SIZE)
        self.assertContains(page1, f'Showing 1–{PAGE_SIZE} of {PAGE_SIZE + 2} quotations')
        self.assertContains(page1, 'href="?page=2"')
        self.assertNotContains(page1, f'>{quotes[0].number}<')            # oldest is on page 2
        page2 = self.client.get(reverse('payments:quotation_list'), {'page': 2})
        self.assertEqual(len(page2.context['quotations']), 2)
        self.assertContains(page2, f'>{quotes[0].number}<')

    def test_a_page_past_the_end_shows_the_last_page(self):
        self.quote(self.ann)
        response = self.client.get(reverse('payments:quotation_list'), {'page': 9})
        self.assertEqual(len(response.context['quotations']), 1)

    def test_page_links_keep_the_filters(self):
        for _ in range(PAGE_SIZE + 1):
            self.quote(self.ann)
        response = self.client.get(reverse('payments:quotation_list'), {'customer': 'Ann Lee'})
        self.assertContains(response, 'href="?customer=Ann+Lee&amp;page=2"')

    def test_no_page_links_for_one_page(self):
        self.quote(self.ann)
        self.assertNotContains(self.client.get(reverse('payments:quotation_list')), 'aria-label="Pagination"')


class FilterTests(ListPagesBase):
    def test_status_customer_and_search_are_done_on_the_server(self):
        held = self.quote(self.ann, work='Replace tap')                  # too short: held
        sent = self.quote(self.bob)
        url = reverse('payments:quotation_list')
        self.assertEqual(held.status, 'held')
        self.assertEqual([q.pk for q in self.client.get(url, {'status': 'held'}).context['quotations']], [held.pk])
        self.assertEqual([q.pk for q in self.client.get(url, {'customer': 'Bob Ray'}).context['quotations']], [sent.pk])
        self.assertEqual([q.pk for q in self.client.get(url, {'q': sent.number}).context['quotations']], [sent.pk])
        self.assertEqual([q.pk for q in self.client.get(url, {'q': 'ann'}).context['quotations']], [held.pk])

    def test_number_cards_count_every_row_not_just_the_page(self):
        for _ in range(PAGE_SIZE + 1):
            self.quote(self.ann)
        response = self.client.get(reverse('payments:quotation_list'), {'status': 'held'})
        self.assertEqual(response.context['counts']['pending'], PAGE_SIZE + 1)
        self.assertContains(response, 'Nothing matches that search')

    def test_customer_filter_lists_every_customer(self):
        self.quote(self.ann)
        self.quote(self.bob)
        self.assertEqual(self.client.get(reverse('payments:quotation_list')).context['customers'], ['Ann Lee', 'Bob Ray'])

    def test_material_quotations_tab(self):
        with_materials = self.quote(self.ann, materials=MATERIALS)
        self.quote(self.bob)                                               # no materials: not on this tab
        response = self.client.get(reverse('payments:material_quotation_list'), {'status': 'pending'})
        self.assertEqual([q.pk for q in response.context['quotations']], [with_materials.pk])
        self.assertEqual(response.context['counts']['pending'], 1)

    def test_purchase_requests_stage_and_date(self):
        self.quote(self.ann, materials=MATERIALS)
        old = self.quote(self.bob, materials=MATERIALS)
        MaterialPurchaseRequest.objects.filter(quotation=old).update(created_at=timezone.now() - timedelta(days=40))
        Quotation.objects.filter(pk=old.pk).update(responded_at=None)
        url = reverse('payments:admin_materials')
        self.assertEqual(len(self.client.get(url, {'status': 'customer'}).context['purchase_requests']), 2)
        recent = self.client.get(url, {'date': '30'}).context['purchase_requests']
        self.assertEqual([p.request.customer for p in recent], [self.ann])
        self.assertEqual(len(self.client.get(url, {'date': 'bad'}).context['purchase_requests']), 2)


class FindTests(ListPagesBase):
    def estimates(self, n):
        return [LabourEstimate.objects.create(request=self.request_for(self.ann), handyman=self.handyman, amount=100)
                for _ in range(n)]

    def test_find_opens_the_page_with_that_row(self):
        estimates = self.estimates(PAGE_SIZE + 1)
        first = estimates[0]                                               # oldest: on the last page
        response = self.client.get(reverse('payments:estimate_list'), {'find': f'est-{first.pk}', 'status': 'ready'})
        self.assertIn(first, response.context['estimates'])
        self.assertContains(response, f'id="est-{first.pk}"')            # its pop-up is on the page
        self.assertFalse(response.context['filters'].active)             # find ignores the filters

    def test_after_a_review_the_list_comes_back_to_that_estimate(self):
        estimate = self.estimates(1)[0]
        response = self.client.post(reverse('payments:estimate_action', args=[estimate.pk]), {'action': 'approve'})
        self.assertRedirects(response, reverse('payments:estimate_list') + f'?find=est-{estimate.pk}')

    def test_receipts_pop_up_link(self):
        quotes = [self.quote(self.ann, materials=MATERIALS) for _ in range(PAGE_SIZE + 1)]
        purchase = MaterialPurchaseRequest.objects.get(quotation=quotes[0])
        response = self.client.get(reverse('payments:admin_materials'), {'find': f'mr-{purchase.pk}'})
        self.assertIn(purchase.pk, [p.pk for p in response.context['purchase_requests']])


class QuotationDetailsTitleTests(ListPagesBase):
    def test_neutral_title_from_service_quotations(self):
        q = self.quote(self.ann)
        response = self.client.get(reverse('payments:quotation_detail_admin', args=[q.pk]))
        self.assertContains(response, '<h1>Quotation Details</h1>', html=True)
        self.assertContains(response, '<title>Quotation Details | HandyConnect</title>', html=True)
        self.assertContains(response, 'Back to Service Quotations')
        self.assertFalse(response.context['from_materials'])

    def test_opened_from_material_quotations(self):
        q = self.quote(self.ann, materials=MATERIALS)
        response = self.client.get(reverse('payments:quotation_detail_admin', args=[q.pk]), {'from': 'materials'})
        self.assertTrue(response.context['from_materials'])
        self.assertContains(response, 'Back to Material Quotations')
        self.assertContains(response, '<strong>Material Quotations</strong>', html=True)

    def test_material_lists_link_with_from_materials(self):
        q = self.quote(self.ann, materials=MATERIALS)
        link = reverse('payments:quotation_detail_admin', args=[q.pk]) + '?from=materials'
        self.assertContains(self.client.get(reverse('payments:material_quotation_list')), link)
        self.assertContains(self.client.get(reverse('payments:admin_materials')), link)
