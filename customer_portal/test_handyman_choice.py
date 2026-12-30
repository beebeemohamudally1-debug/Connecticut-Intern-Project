from datetime import date, timedelta

from django.test import TestCase
from django.urls import reverse

from accounts.models import HandymanProfile, User
from bookings.models import ServiceRequest, ServiceRequestAssignment
from jobs.models import Job
from notifications.models import Notification
from payments.subscriptions import HandymanSubscription
from reviews.models import Review
from services.models import ServiceArea, ServiceCategory


def a_weekday():
    """A working day at least three days ahead: a handyman who works weekdays cannot be asked for a weekend."""
    day = date.today() + timedelta(days=3)
    while day.weekday() > 4:
        day += timedelta(days=1)
    return day


class ChooseHandymanTests(TestCase):
    def setUp(self):
        self.plumbing = ServiceCategory.objects.get_or_create(name='Plumbing')[0]
        self.moka = ServiceArea.objects.get_or_create(name='Moka')[0]
        self.flacq = ServiceArea.objects.get_or_create(name='Flacq')[0]
        self.customer = self.user('cust', 'customer', region=self.moka)
        self.anna = self.handyman('anna')
        self.bruno = self.handyman('bruno')
        self.client.force_login(self.customer)
        self.url = reverse('customer_portal:new_request')

    def user(self, name, role, **kw):
        return User.objects.create_user(username=name, email=name + '@example.com',
                                        password='Str0ngPass!word', role=role, **kw)

    def handyman(self, name, status=HandymanProfile.STATUS_ACTIVE, days=30):
        user = self.user(name, 'handyman')
        profile = HandymanProfile.objects.create(user=user, status=status)
        profile.categories.add(self.plumbing)
        profile.service_areas.add(self.moka)
        HandymanSubscription.objects.create(handyman=user, expires_on=date.today() + timedelta(days=days))
        return user

    def post(self, **changes):
        data = {'service_category': 'Plumbing', 'region': 'Moka', 'handyman': str(self.anna.pk),
                'title': 'Leaking tap', 'problem_description': 'The kitchen tap leaks.',
                'service_address': '1 Rue Royale', 'contact_name': 'Pat', 'contact_phone': '57123456',
                'preferred_date': a_weekday().isoformat(),
                'preferred_slot': 'morning', 'access_notes': 'Blue gate', 'materials_provider': 'customer'}
        data.update(changes)
        return self.client.post(self.url, data)

    def assert_refused(self, **changes):
        response = self.post(**changes)
        self.assertEqual(response.status_code, 200)
        self.assertIn('handyman', response.context['errors'])
        self.assertFalse(ServiceRequest.objects.exists())

    def test_chosen_handyman_is_saved_and_shown(self):
        response = self.post()
        sr = ServiceRequest.objects.get()
        self.assertEqual(sr.chosen_handyman, self.anna)
        self.assertNotIn('Service type', sr.problem_description)
        page = self.client.get(response.url)
        self.assertEqual(page.context['req']['handyman'], 'anna')
        self.assertEqual(page.context['req']['description'], 'The kitchen tap leaks.')
        self.assertEqual(page.context['req']['access_notes'], 'Blue gate')

    def test_request_goes_straight_to_the_chosen_handyman(self):
        admin = self.user('boss', 'admin', is_staff=True)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.post()
        sr = ServiceRequest.objects.get()
        offer = ServiceRequestAssignment.objects.get(service_request=sr)
        self.assertEqual((offer.handyman, offer.status, offer.sent_by), (self.anna, 'sent', None))
        self.assertEqual(sr.status, ServiceRequest.STATUS_SUBMITTED)
        self.assertEqual(Notification.objects.filter(recipient=self.anna).count(), 1)
        self.assertEqual(Notification.objects.get(recipient=self.customer).url + '?sent=1', response.url)
        note = Notification.objects.get(recipient=admin)
        self.assertIn('anna', note.message)
        self.assertEqual(note.url, reverse('bookings:admin_request_detail', args=[sr.pk]))

    def test_old_request_page_sends_and_lists_only_eligible_handymen(self):
        self.handyman('lapsed', days=-8)
        url = reverse('bookings:create_request')
        listed = self.client.get(url).context['form'].fields['chosen_handyman'].queryset
        self.assertEqual({u.username for u in listed}, {'anna', 'bruno'})
        self.client.post(url, {'service_category': 'Plumbing', 'problem_description': 'Leak',
                               'service_address': '1 Road', 'contact_name': 'Pat', 'contact_phone': '57123456',
                               'chosen_handyman': self.anna.pk})
        self.assertEqual(ServiceRequestAssignment.objects.get().handyman, self.anna)

    def test_a_handyman_is_required(self):
        self.assert_refused(handyman='')

    def test_handyman_must_cover_the_region(self):
        self.assert_refused(region='Flacq')

    def test_unapproved_unsubscribed_or_suspended_cannot_be_chosen(self):
        pending = self.handyman('pending', status=HandymanProfile.STATUS_PENDING)
        lapsed = self.handyman('lapsed', days=-8)
        self.bruno.is_suspended = True
        self.bruno.save()
        listed = [h['name'] for h in self.client.get(self.url).context['handymen']]
        self.assertEqual(listed, ['anna'])
        for user in (pending, lapsed, self.bruno):
            self.assert_refused(handyman=str(user.pk))

    def test_best_rated_first_counting_approved_reviews_only(self):
        for handyman, rating, status in ((self.bruno, 5, Review.APPROVED), (self.anna, 3, Review.APPROVED),
                                         (self.anna, 5, 'pending')):
            sr = ServiceRequest.objects.create(customer=self.customer, service_category='Plumbing',
                                               problem_description='Old job')
            job = Job.objects.create(service_request=sr, customer=self.customer, handyman=handyman,
                                     service_name='Plumbing', description='Old job', address='Moka',
                                     status=Job.COMPLETED)
            Review.objects.create(job=job, customer=self.customer, rating=rating, status=status, comment='Done')
        choices = self.client.get(self.url).context['handymen']
        self.assertEqual([(h['name'], h['rating'], h['reviews']) for h in choices],
                         [('bruno', 5, 1), ('anna', 3, 1)])

    def test_region_and_handyman_are_preselected(self):
        values = self.client.get(self.url, {'handyman': self.bruno.pk}).context['values']
        self.assertEqual((values['region'], values['handyman']), ('Moka', str(self.bruno.pk)))
