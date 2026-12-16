from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.core.exceptions import ValidationError

from notifications.models import Notification

from .alerts import handyman_notified_on, notify_handyman_about_quotation as notify_handyman_material_approved
from .models import MaterialPurchaseRequest, Quotation
from .test_invoicing import PASSWORD, make_quotation, make_service_request, make_user


class NotifyHandymanTests(TestCase):
    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.customer = make_user('cust', 'customer')
        self.handyman = make_user('kevin', 'handyman')
        self.req = make_service_request(self.customer)
        self.quotation = make_quotation(self.req, self.admin, Quotation.MATERIAL, '1500.00')     # accepted
        MaterialPurchaseRequest.objects.create(request=self.req, handyman=self.handyman, items='2 gate hinges',
                                               estimated_cost=Decimal('1500.00'), quotation=self.quotation,
                                               status=MaterialPurchaseRequest.FORWARDED)

    def test_the_handyman_gets_a_notification_that_opens_my_materials(self):
        notify_handyman_material_approved(self.quotation, self.admin)
        note = Notification.objects.get(recipient=self.handyman)
        self.assertEqual(note.notification_type, 'quotation')
        purchase = MaterialPurchaseRequest.objects.get(quotation=self.quotation)
        expected_url = reverse('payments:my_materials') + f'?material={purchase.pk}#material-{purchase.pk}'
        self.assertEqual(note.url, expected_url)
        self.assertIn(self.req.reference, note.message)

    def test_notification_opens_material_request_on_second_page(self):
        purchase = MaterialPurchaseRequest.objects.get(
            quotation=self.quotation
        )

        for i in range(5):
            MaterialPurchaseRequest.objects.create(
                request=make_service_request(self.customer),
                handyman=self.handyman,
                items=f'New material request {i}',
                estimated_cost=Decimal('500.00'),
            )

        notify_handyman_material_approved(
            self.quotation, self.admin
        )

        note = Notification.objects.get(
            recipient=self.handyman
        )

        self.client.force_login(self.handyman)

        response = self.client.get(note.url)

        self.assertEqual(response.status_code, 200)

        self.assertEqual(
            response.context['pagination']['page'].number,
            2,
        )

        self.assertIn(
            purchase,
            response.context['purchases'],
        )

        self.assertContains(
            response,
            f'id="material-{purchase.pk}"',
        )

    def test_it_cannot_be_sent_twice(self):
        notify_handyman_material_approved(self.quotation, self.admin)
        self.assertIsNotNone(handyman_notified_on(self.quotation))
        with self.assertRaises(ValidationError):
            notify_handyman_material_approved(self.quotation, self.admin)
        self.assertEqual(Notification.objects.filter(recipient=self.handyman).count(), 1)

    def test_only_after_the_customer_approved(self):
        self.quotation.status = Quotation.SENT
        self.quotation.save()
        with self.assertRaises(ValidationError):
            notify_handyman_material_approved(self.quotation, self.admin)

    def test_only_an_admin_can_send_it(self):
        with self.assertRaises(ValidationError):
            notify_handyman_material_approved(self.quotation, self.customer)

    def test_button_posts_then_handyman_sees_it_in_the_bell(self):
        self.client.login(username='adm', password=PASSWORD)
        url = reverse('payments:quotation_notify_handyman', args=[self.quotation.pk])
        response = self.client.post(url)
        self.assertRedirects(response, reverse('payments:quotation_detail_admin', args=[self.quotation.pk]),
                             fetch_redirect_response=False)
        detail = self.client.get(reverse('payments:quotation_detail_admin', args=[self.quotation.pk]))
        self.assertIsNotNone(detail.context['handyman_notified_on'])
        self.client.logout()
        self.client.login(username='kevin', password=PASSWORD)
        feed = self.client.get(reverse('notifications:my_notification_list')).json()['notifications']
        self.assertEqual(feed[0]['title'], f'Material quotation {self.quotation.number} approved')

    def test_the_button_needs_a_post_and_an_admin(self):
        url = reverse('payments:quotation_notify_handyman', args=[self.quotation.pk])
        self.client.login(username='adm', password=PASSWORD)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.logout()
        self.client.login(username='kevin', password=PASSWORD)
        self.assertEqual(self.client.post(url).status_code, 403)


class OtherNoticesTests(TestCase):
    """The same button also covers a declined quotation and an accepted labour quotation."""

    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.customer = make_user('cust', 'customer')
        self.handyman = make_user('kevin', 'handyman')
        self.req = make_service_request(self.customer)

    def labour_quotation(self, status):
        from .models import LabourEstimate
        estimate = LabourEstimate.objects.create(request=self.req, handyman=self.handyman,
                                                 amount=Decimal('11000.00'), breakdown='work')
        quotation = make_quotation(self.req, self.admin, Quotation.LABOUR, '11000.00', status=status)
        quotation.labour_estimate = estimate
        quotation.save()
        return quotation

    def test_accepted_labour_quotation_asks_for_the_material_request(self):
        quotation = self.labour_quotation(Quotation.ACCEPTED)
        notify_handyman_material_approved(quotation, self.admin)
        note = Notification.objects.get(recipient=self.handyman)
        self.assertEqual(note.title, f'Labour quotation {quotation.number} accepted')
        self.assertIn('material request', note.message)
        self.assertEqual(note.url, reverse('payments:my_materials'))

    def test_declined_labour_quotation_links_to_my_estimates(self):
        quotation = self.labour_quotation(Quotation.DECLINED)
        notify_handyman_material_approved(quotation, self.admin)
        note = Notification.objects.get(recipient=self.handyman)
        self.assertIn('declined', note.title)
        self.assertEqual(note.url, reverse('payments:my_estimates'))

    def test_declined_material_quotation_says_do_not_buy(self):
        quotation = make_quotation(self.req, self.admin, Quotation.MATERIAL, '1500.00', status=Quotation.DECLINED)
        MaterialPurchaseRequest.objects.create(request=self.req, handyman=self.handyman, items='x',
                                               estimated_cost=Decimal('1500.00'), quotation=quotation,
                                               status=MaterialPurchaseRequest.FORWARDED)
        notify_handyman_material_approved(quotation, self.admin)
        note = Notification.objects.get(recipient=self.handyman)
        self.assertIn('do not buy the materials', note.message)

        purchase = MaterialPurchaseRequest.objects.get(quotation=quotation)
        expected_url = reverse('payments:my_materials') + f'?material={purchase.pk}#material-{purchase.pk}'
        self.assertEqual(note.url, expected_url)

    def test_nothing_to_send_before_the_customer_answers(self):
        quotation = self.labour_quotation(Quotation.SENT)
        self.assertIsNone(handyman_notified_on(quotation))
        with self.assertRaises(ValidationError):
            notify_handyman_material_approved(quotation, self.admin)


class BackgroundSendTests(TestCase):
    """The pop-up sends the notification without reloading the page."""

    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.customer = make_user('cust', 'customer')
        self.handyman = make_user('kevin', 'handyman')
        self.req = make_service_request(self.customer)
        self.quotation = make_quotation(self.req, self.admin, Quotation.MATERIAL, '1500.00')
        MaterialPurchaseRequest.objects.create(request=self.req, handyman=self.handyman, items='2 gate hinges',
                                               estimated_cost=Decimal('1500.00'), quotation=self.quotation,
                                               status=MaterialPurchaseRequest.FORWARDED)
        self.client.login(username='adm', password=PASSWORD)
        self.url = reverse('payments:quotation_notify_handyman', args=[self.quotation.pk])

    def test_background_post_returns_json_and_a_second_one_is_refused(self):
        first = self.client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()['ok'])
        second = self.client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(second.status_code, 400)
        self.assertIn('already notified', second.json()['error'])
        self.assertEqual(Notification.objects.filter(recipient=self.handyman).count(), 1)

    def test_button_is_greyed_out_in_the_pop_up_once_sent(self):
        page = reverse('payments:quotation_detail_admin', args=[self.quotation.pk])
        self.assertContains(self.client.get(page), 'data-notify-handyman')
        self.client.post(self.url, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        after = self.client.get(page)
        self.assertContains(after, 'Handyman notified')
        self.assertNotContains(after, 'data-notify-handyman')

class MaterialResubmitTests(TestCase):
    """The handyman revises a material request the admin sent back."""

    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.customer = make_user('cust', 'customer')
        self.handyman = make_user('kevin', 'handyman')
        self.other = make_user('other', 'handyman')
        self.req = make_service_request(self.customer)
        self.purchase = MaterialPurchaseRequest.objects.create(
            request=self.req, handyman=self.handyman, items='Cement', estimated_cost=Decimal('500.00'))
        self.url = reverse('payments:material_request_resubmit', args=[self.purchase.pk])

    def send_back(self):
        self.purchase.request_revision(self.admin, 'Add the price of sand')

    def test_admin_must_give_a_reason(self):
        with self.assertRaises(ValidationError):
            self.purchase.request_revision(self.admin, '   ')

    def test_owner_can_resubmit(self):
        self.send_back()
        self.client.login(username='kevin', password=PASSWORD)
        response = self.client.post(self.url, {'items': 'Cement, sand', 'estimated_cost': '650.00'})
        expected_url = reverse('payments:my_materials') + f'?material={self.purchase.pk}#material-{self.purchase.pk}'
        self.assertRedirects(response, expected_url, fetch_redirect_response=False)
        self.purchase.refresh_from_db()
        # A revised request under the review limit goes straight to the customer as a material quotation
        self.assertEqual(self.purchase.status, MaterialPurchaseRequest.FORWARDED)
        self.assertEqual(self.purchase.quotation.total_amount, Decimal('650.00'))
        self.assertEqual(self.purchase.items, 'Cement, sand')
        self.assertEqual(self.purchase.estimated_cost, Decimal('650.00'))

    def test_another_handyman_gets_a_404(self):
        self.send_back()
        self.client.login(username='other', password=PASSWORD)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {'items': 'x', 'estimated_cost': '1'}).status_code, 404)

    def test_wrong_status_is_rejected(self):
        self.client.login(username='kevin', password=PASSWORD)       # still 'submitted'
        response = self.client.post(self.url, {'items': 'Changed', 'estimated_cost': '1'})
        expected_url = reverse('payments:my_materials') + f'?material={self.purchase.pk}#material-{self.purchase.pk}'
        self.assertRedirects(response, expected_url, fetch_redirect_response=False)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.items, 'Cement')

    def test_my_materials_shows_the_revise_button_only_when_asked(self):
        self.client.login(username='kevin', password=PASSWORD)
        self.assertNotContains(self.client.get(reverse('payments:my_materials')), self.url)
        self.send_back()
        self.assertContains(self.client.get(reverse('payments:my_materials')), self.url)
