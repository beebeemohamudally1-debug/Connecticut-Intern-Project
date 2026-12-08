from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from .models import Penalty
from .test_invoicing import PASSWORD, make_service_request, make_user


class PenaltyTests(TestCase):
    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.customer = make_user('cust', 'customer')
        self.other = make_user('other', 'customer')
        self.handyman = make_user('kevin', 'handyman')
        self.req = make_service_request(self.customer)
        self.url = reverse('payments:penalty_list')

    def issue(self, user, reason=Penalty.MISSED_APPOINTMENT):
        return Penalty.objects.create(user=user, request=self.req, reason=reason,
                                      amount=settings.PENALTY_AMOUNT, issued_by=self.admin)

    def test_admin_records_a_penalty_with_the_fixed_amount(self):
        self.client.login(username='adm', password=PASSWORD)
        response = self.client.post(self.url, {
            'user': self.customer.pk, 'request': self.req.pk,
            'reason': 'missed_appointment', 'amount': '1'})        # the amount sent is ignored
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        p = Penalty.objects.get()
        self.assertEqual(p.user, self.customer)
        self.assertEqual(p.amount, settings.PENALTY_AMOUNT)
        self.assertEqual(p.issued_by, self.admin)
        self.assertEqual(p.status, Penalty.UNPAID)

    def test_an_admin_cannot_be_penalised(self):
        self.client.login(username='adm', password=PASSWORD)
        self.client.post(self.url, {'user': self.admin.pk, 'reason': 'missed_appointment'})
        self.assertFalse(Penalty.objects.exists())

    def test_only_an_admin_can_record_or_mark_paid(self):
        p = self.issue(self.customer)
        self.client.login(username='cust', password=PASSWORD)
        self.assertEqual(self.client.post(self.url, {'user': self.customer.pk, 'reason': 'missed_inspection'}).status_code, 403)
        paid_url = reverse('payments:penalty_mark_paid', args=[p.pk])
        self.assertEqual(self.client.post(paid_url).status_code, 403)
        p.refresh_from_db()
        self.assertEqual(p.status, Penalty.UNPAID)
        self.assertEqual(Penalty.objects.count(), 1)

    def test_mark_paid_once(self):
        p = self.issue(self.handyman, Penalty.MISSED_INSPECTION)
        self.client.login(username='adm', password=PASSWORD)
        paid_url = reverse('payments:penalty_mark_paid', args=[p.pk])
        self.client.post(paid_url)
        p.refresh_from_db()
        self.assertEqual(p.status, Penalty.PAID)
        first = p.paid_at
        self.assertIsNotNone(first)
        self.client.post(paid_url)
        p.refresh_from_db()
        self.assertEqual(p.paid_at, first)

    def test_customer_sees_only_their_own_penalties(self):
        self.issue(self.customer)
        self.issue(self.other, Penalty.MISSED_INSPECTION)
        self.client.login(username='cust', password=PASSWORD)
        response = self.client.get(reverse('payments:my_penalties'))
        self.assertEqual(len(response.context['penalties']), 1)
        self.assertContains(response, 'Missed appointment')
        self.assertNotContains(response, 'Missed inspection')

    def test_empty_state_when_there_are_no_penalties(self):
        self.client.login(username='cust', password=PASSWORD)
        self.assertContains(self.client.get(reverse('payments:my_penalties')), 'You have no penalties')

    def test_my_penalties_is_for_customers(self):
        self.client.login(username='kevin', password=PASSWORD)
        self.assertEqual(self.client.get(reverse('payments:my_penalties')).status_code, 403)