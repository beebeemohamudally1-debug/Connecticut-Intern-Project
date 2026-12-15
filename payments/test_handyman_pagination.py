from decimal import Decimal

from django.urls import reverse

from bookings.models import ServiceRequest
from .models import LabourEstimate, MaterialPurchaseRequest
from .test_payouts import PayoutBase
from django.contrib.auth import get_user_model
from bookings.models import ServiceRequestAssignment
from .quotations import submit_service_quotation
from .test_service_quotation import ServiceFlowBase

class HandymanPaginationTests(PayoutBase):

    def setUp(self):
        super().setUp()
        self.client.force_login(self.handyman)

    def test_materials_pagination(self):
        purchases = []

        for i in range(12):
            sr = ServiceRequest.objects.create(
                customer=self.customer
            )
            purchase = MaterialPurchaseRequest.objects.create(
                request=sr,
                handyman=self.handyman,
                items=f'Material {i}',
                estimated_cost=Decimal('900.00'),
            )
            purchases.append(purchase)

        # Another handyman's record must remain private.
        sr = ServiceRequest.objects.create(
            customer=self.customer
        )
        MaterialPurchaseRequest.objects.create(
            request=sr,
            handyman=self.other_handyman,
            items='Private material',
            estimated_cost=Decimal('500.00'),
        )

        url = reverse('payments:my_materials')
        expected = list(reversed(purchases))

        for number, count in [(1, 5), (2, 5), (3, 2)]:
            with self.subTest(page=number):
                response = self.client.get(
                    url, {'page': number}
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context['pagination']['total'], 12
                )
                self.assertEqual(
                    len(response.context['purchases']), count
                )

                start = (number - 1) * 5
                self.assertEqual(
                    list(response.context['purchases']),
                    expected[start:start + 5],
                )
                self.assertNotContains(response, 'Private material')

    def test_materials_invalid_page_numbers(self):
        url = reverse('payments:my_materials')

        for value in ['invalid', '-1', '999']:
            with self.subTest(page=value):
                response = self.client.get(
                    url, {'page': value}
                )
                self.assertEqual(response.status_code, 200)

    def test_material_target_opens_correct_page(self):
        purchases = []

        for i in range(12):
            purchase = MaterialPurchaseRequest.objects.create(
                request=ServiceRequest.objects.create(
                    customer=self.customer
                ),
                handyman=self.handyman,
                items=f'Material {i}',
                estimated_cost=Decimal('900.00'),
            )
            purchases.append(purchase)

        url = reverse('payments:my_materials')

        for target, expected_page in [
            (purchases[11], 1),
            (purchases[6], 2),
            (purchases[0], 3),
        ]:
            with self.subTest(target=target.pk):
                response = self.client.get(
                    url, {'material': target.pk}
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context['pagination']['page'].number,
                    expected_page,
                )
                self.assertIn(
                    target,
                    response.context['purchases'],
                )
                self.assertContains(
                    response,
                    f'id="material-{target.pk}"',
                )

                pagination = response.context['pagination']

                for link in [
                    pagination['previous_url'],
                    pagination['next_url'],
                ]:
                    if link:
                        self.assertNotIn('material=', link)
                        self.assertTrue(
                            link.endswith('#materials-list')
                        )

    def test_material_target_cannot_access_other_handyman(self):
        private = MaterialPurchaseRequest.objects.create(
            request=ServiceRequest.objects.create(
                customer=self.customer
            ),
            handyman=self.other_handyman,
            items='Private material request',
            estimated_cost=Decimal('500.00'),
        )

        response = self.client.get(
            reverse('payments:my_materials'),
            {'material': private.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            private,
            response.context['purchases'],
        )
        self.assertNotContains(
            response,
            'Private material request',
        )

    def test_invalid_material_target_falls_back_to_page(self):
        for i in range(7):
            MaterialPurchaseRequest.objects.create(
                request=ServiceRequest.objects.create(
                    customer=self.customer
                ),
                handyman=self.handyman,
                items=f'Material {i}',
                estimated_cost=Decimal('900.00'),
            )

        url = reverse('payments:my_materials')

        for value in ['invalid', '-1', '999999999', '']:
            with self.subTest(material=value):
                response = self.client.get(
                    url,
                    {'material': value, 'page': 2},
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context['pagination']['page'].number,
                    2,
                )

    def test_earlier_estimates_pagination(self):
        estimates = []

        for i in range(12):
            sr = ServiceRequest.objects.create(
                customer=self.customer
            )
            estimate = LabourEstimate.objects.create(
                request=sr,
                handyman=self.handyman,
                amount=Decimal('8000.00'),
                breakdown=f'Estimate {i}',
                status='approved',
            )
            estimates.append(estimate)

        url = reverse('payments:my_estimates')

        response = self.client.get(
            url, {'estimate_page': 2}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context['estimate_pagination']['total'], 12
        )
        self.assertEqual(
            list(response.context['estimates']),
            list(reversed(estimates))[5:10],
        )
        self.assertEqual(
            response.context['waiting_pagination']['page'].number,
            1,
        )
        self.assertEqual(
            response.context['quotation_pagination']['page'].number,
            1,
        )

    def test_payout_history_pagination(self):
        payouts = [
            self.pay(self.make_job(receipt=False))
            for _ in range(7)
        ]

        url = reverse('payments:my_earnings')

        first = self.client.get(url)
        second = self.client.get(
            url, {'payout_page': 2}
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)

        self.assertEqual(
            first.context['payout_pagination']['total'], 7
        )
        self.assertEqual(
            list(first.context['payouts']),
            list(reversed(payouts))[:5],
        )
        self.assertEqual(
            list(second.context['payouts']),
            list(reversed(payouts))[5:],
        )

        # Financial totals must not depend on the displayed page.
        self.assertEqual(
            first.context['earnings'],
            second.context['earnings'],
        )
        self.assertEqual(
            second.context['earnings']['paid_this_month'],
            Decimal('61950.00'),
        )

    def test_pending_payouts_pagination(self):
        for _ in range(4):
            self.make_job(receipt=False)

        for _ in range(3):
            self.make_job(
                pay_invoice=False,
                receipt=False,
            )

        url = reverse('payments:my_earnings')

        first = self.client.get(url)
        second = self.client.get(
            url, {'pending_page': 2}
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)

        self.assertEqual(
            first.context['pending_pagination']['total'], 7
        )
        self.assertEqual(
            len(first.context['pending_jobs']), 5
        )
        self.assertEqual(
            len(second.context['pending_jobs']), 2
        )

        self.assertEqual(
            second.context['payout_pagination']['page'].number,
            1,
        )

        self.assertEqual(
            first.context['earnings'],
            second.context['earnings'],
        )

        self.assertEqual(
            second.context['earnings']['ready_for_payout'], 4
        )
        self.assertEqual(
            second.context['earnings']['waiting_for_customer'], 3
        )

class HandymanQuotationPaginationTests(ServiceFlowBase):

    def setUp(self):
        super().setUp()
        self.client.force_login(self.handyman)

    def make_request(self, handyman=None):
        sr = ServiceRequest.objects.create(
            customer=self.customer
        )

        ServiceRequestAssignment.objects.create(
            service_request=sr,
            handyman=handyman or self.handyman,
            status='accepted',
        )

        return sr

    def make_quotation(self, sr, handyman=None):
        return submit_service_quotation(
            handyman or self.handyman,
            sr,
            work_to_do='Replace leaking tap',
            parts_or_areas='Kitchen sink',
            labour_amount='1000',
            materials=[],
        )

    def test_waiting_quotations_pagination(self):
        requests = [self.req]

        for _ in range(11):
            requests.append(self.make_request())

        url = reverse('payments:my_estimates')
        expected = list(reversed(requests))

        for number, count in [(1, 5), (2, 5), (3, 2)]:
            with self.subTest(page=number):
                response = self.client.get(
                    url, {'waiting_page': number}
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context['waiting_pagination']['total'],
                    12,
                )
                self.assertEqual(
                    len(response.context['waiting']), count
                )

                start = (number - 1) * 5

                self.assertEqual(
                    list(response.context['waiting']),
                    expected[start:start + 5],
                )

                for sr in expected[start:start + 5]:
                    self.assertContains(
                        response,
                        reverse(
                            'payments:estimate_submit',
                            args=[sr.pk],
                        ),
                    )

    def test_sent_quotations_pagination(self):
        quotations = [self.make_quotation(self.req)]

        for _ in range(11):
            quotations.append(
                self.make_quotation(self.make_request())
            )

        url = reverse('payments:my_estimates')
        expected = list(reversed(quotations))

        for number, count in [(1, 5), (2, 5), (3, 2)]:
            with self.subTest(page=number):
                response = self.client.get(
                    url, {'quotation_page': number}
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context['quotation_pagination']['total'],
                    12,
                )
                self.assertEqual(
                    len(response.context['quotations']), count
                )

                start = (number - 1) * 5

                self.assertEqual(
                    list(response.context['quotations']),
                    expected[start:start + 5],
                )

                self.assertEqual(
                    response.context['waiting_pagination']['total'],
                    0,
                )

    def test_quotation_lists_paginate_independently(self):
        for _ in range(11):
            self.make_request()

        for _ in range(12):
            self.make_quotation(self.make_request())

        for _ in range(12):
            LabourEstimate.objects.create(
                request=ServiceRequest.objects.create(
                    customer=self.customer
                ),
                handyman=self.handyman,
                amount=Decimal('8000.00'),
                breakdown='Earlier estimate',
                status='approved',
            )

        response = self.client.get(
            reverse('payments:my_estimates'),
            {
                'waiting_page': 2,
                'quotation_page': 2,
                'estimate_page': 2,
            },
        )

        self.assertEqual(response.status_code, 200)

        for key in [
            'waiting_pagination',
            'quotation_pagination',
            'estimate_pagination',
        ]:
            self.assertEqual(
                response.context[key]['page'].number,
                2,
            )
            self.assertEqual(
                response.context[key]['total'],
                12,
            )

        waiting_url = response.context[
            'waiting_pagination'
        ]['next_url']

        self.assertIn('waiting_page=3', waiting_url)
        self.assertIn('quotation_page=2', waiting_url)
        self.assertIn('estimate_page=2', waiting_url)
        self.assertTrue(
            waiting_url.endswith('#waiting-quotations')
        )

        quotation_url = response.context[
            'quotation_pagination'
        ]['next_url']

        self.assertIn('waiting_page=2', quotation_url)
        self.assertIn('quotation_page=3', quotation_url)
        self.assertIn('estimate_page=2', quotation_url)
        self.assertTrue(
            quotation_url.endswith('#sent-quotations')
        )

        estimate_url = response.context[
            'estimate_pagination'
        ]['next_url']

        self.assertIn('waiting_page=2', estimate_url)
        self.assertIn('quotation_page=2', estimate_url)
        self.assertIn('estimate_page=3', estimate_url)
        self.assertTrue(
            estimate_url.endswith('#earlier-estimates')
        )

    def test_other_handyman_quotations_are_excluded(self):
        other = get_user_model().objects.create_user(
            'other_handyman',
            password='x',
            role='handyman',
        )

        private_request = self.make_request(other)

        private_quotation = self.make_quotation(
            self.make_request(other),
            other,
        )

        own_quotation = self.make_quotation(
            self.make_request()
        )

        response = self.client.get(
            reverse('payments:my_estimates')
        )

        self.assertEqual(response.status_code, 200)

        self.assertEqual(
            list(response.context['waiting']),
            [self.req],
        )
        self.assertEqual(
            list(response.context['quotations']),
            [own_quotation],
        )

        self.assertNotContains(
            response,
            reverse(
                'payments:estimate_submit',
                args=[private_request.pk],
            ),
        )

        self.assertNotContains(
            response,
            reverse(
                'payments:handyman_quotation_detail',
                args=[private_quotation.pk],
            ),
        )