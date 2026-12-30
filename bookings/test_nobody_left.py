"""Nobody left to choose (specification v6, 11.3 item 2 / V6): bookings/waiting.py."""
from datetime import timedelta
from io import StringIO

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from notifications.models import Notification
from services.models import ServiceArea, ServiceCategory

from . import cancellation, services, waiting
from .models import HandymanWatch, ServiceRequest, ServiceRequestAssignment as Offer
from .stages import NOBODY_LEFT, customer_stage, stage_of
from .test_job_limit import SATURDAY, LimitBase, next_day

PANEL = 'No other handyman covers this service now'


class NobodyBase(LimitBase):
    """anna left the job. Nobody else covers the service, unless the test brings somebody back."""

    def setUp(self):
        super().setUp()
        self.leave_only()
        Notification.objects.all().delete()

    def leave_only(self, *handymen):
        HandymanProfile.objects.exclude(user__in=handymen).exclude(user=self.anna).update(status=HandymanProfile.STATUS_PENDING)

    def approve(self, handyman):
        HandymanProfile.objects.filter(user=handyman).update(status=HandymanProfile.STATUS_ACTIVE)

    def anna_leaves(self):
        cancellation.withdraw(self.offer, self.anna, 'My van broke down this week.')
        self.refresh()

    def titles(self, user):
        return list(Notification.objects.filter(recipient=user).order_by('pk').values_list('title', flat=True))

    def request_page(self):
        return self.page(self.customer, 'customer_portal:request_submitted', self.sr.pk)

    def watch(self):
        return self.page(self.customer, 'bookings:customer_watch', self.sr.pk, post={}, follow=True)


class Panel(NobodyBase):
    def test_everybody_declined(self):
        sr = self.request_for(self.bruno)
        self.approve(self.bruno)
        self.set_profile(self.anna, status=HandymanProfile.STATUS_PENDING)
        services.respond_to_assignment(services.send_request(sr), self.bruno, False)
        page = self.page(self.customer, 'customer_portal:request_submitted', sr.pk)
        self.assertContains(page, PANEL)
        self.assertNotContains(page, 'Choose another handyman')
        self.assertNotContains(page, 'data-cp-picker')
        self.assertContains(page, 'Tell me when one is available')
        self.assertContains(page, reverse('bookings:cancel_request', args=[sr.pk]))

    def test_the_handyman_left(self):
        self.anna_leaves()
        page = self.request_page()
        self.assertContains(page, PANEL)
        self.assertNotContains(page, 'Choose another handyman')
        self.assertEqual(self.titles(self.customer), ['No other handyman is available now'])
        self.assertEqual(self.titles(self.admin), [f'Nobody can take {self.sr.reference}'])
        text = Notification.objects.get(recipient=self.admin).message
        self.assertIn('Plumbing, Moka', text)
        self.assertIn('My van broke down', text)

    def test_with_somebody_left_nothing_changes(self):
        self.approve(self.bruno)
        self.anna_leaves()
        page = self.request_page()
        self.assertNotContains(page, PANEL)
        self.assertContains(page, 'data-cp-picker')
        self.assertEqual(self.titles(self.customer), ['Choose another handyman'])
        self.assertEqual(stage_of(self.sr).waiting_on, 'Customer')

    def test_the_stage_waits_on_the_administrator_everywhere(self):
        self.anna_leaves()
        stage = stage_of(self.sr)
        self.assertEqual((stage.key, stage.short, stage.waiting_on, stage.no_other), ('declined', NOBODY_LEFT, 'Admin', True))
        self.assertEqual(customer_stage(self.sr).short, NOBODY_LEFT)
        for user, name in ((self.admin, 'bookings:admin_requests'), (self.customer, 'customer_portal:requests')):
            self.assertContains(self.page(user, name), NOBODY_LEFT)

    def test_the_admin_page_says_what_is_missing(self):
        self.anna_leaves()
        page = self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk)
        self.assertContains(page, 'Nobody can take this request')
        self.assertContains(page, 'Plumbing, Moka')
        self.assertContains(page, '?status=pending')

    def test_the_admin_can_decline_after_a_real_decline(self):
        Offer.objects.filter(pk=self.offer.pk).update(status=Offer.STATUS_REJECTED)
        ServiceRequest.objects.filter(pk=self.sr.pk).update(status='reviewing')
        page = self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk)
        self.assertContains(page, 'data-open="modal-decline"', count=1)
        self.assertContains(page, 'id="modal-decline"', count=1)
        with self.assertRaisesMessage(ValidationError, 'nobody to choose'):
            services.notify_customer_rejection(self.sr)

    def test_only_the_preferred_day_is_the_reason(self):
        self.approve(self.bruno)                                     # he works weekdays
        ServiceRequest.objects.filter(pk=self.sr.pk).update(preferred_date=next_day(SATURDAY))
        self.anna_leaves()
        self.assertContains(self.request_page(), 'usually work on other days than Saturday')
        self.assertContains(self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk), 'other days than Saturday')

    def test_only_another_region_has_somebody(self):
        flacq = ServiceArea.objects.get_or_create(name='Flacq')[0]
        self.approve(self.bruno)
        self.bruno.handyman_profile.service_areas.set([flacq])
        self.anna_leaves()
        page = self.request_page()
        self.assertContains(page, 'Nobody else covers Moka now')
        self.assertContains(page, 'work in: Flacq.')
        self.assertContains(page, 'data-cp-picker')
        self.assertEqual(page.context['region'], '')

    def test_a_paid_job_is_the_administrators_task(self):
        self.paid()
        self.anna_leaves()
        page = self.request_page()
        self.assertNotContains(page, PANEL)
        self.assertNotContains(page, 'Tell me when one is available')
        with self.assertRaises(ValidationError):
            waiting.watch_for_handyman(self.sr, self.customer)

    def test_a_list_of_requests_reads_the_handymen_once(self):
        self.anna_leaves()

        def queries():
            self.client.force_login(self.admin)
            with CaptureQueriesContext(connection) as found:
                self.client.get(reverse('bookings:admin_requests'))
            return len(found)

        queries()                                                    # the first page also reads the settings
        few = queries()
        for _ in range(4):
            sr = self.request_for(self.bruno)
            Offer.objects.create(service_request=sr, handyman=self.bruno, status=Offer.STATUS_REJECTED)
            ServiceRequest.objects.filter(pk=sr.pk).update(status='reviewing')
        self.assertEqual(queries(), few)


class Watching(NobodyBase):
    def setUp(self):
        super().setUp()
        self.anna_leaves()
        Notification.objects.all().delete()

    def test_the_button_and_the_answer(self):
        page = self.watch()
        self.assertContains(page, 'We will tell you as soon as somebody is available.')
        self.assertNotContains(page, 'Tell me when one is available')
        self.assertEqual(len(self.titles(self.admin)), 1)
        self.watch()                                                 # a second click
        self.assertEqual(len(self.titles(self.admin)), 1)
        self.assertEqual(HandymanWatch.objects.count(), 1)
        self.assertContains(self.page(self.admin, 'bookings:admin_request_detail', self.sr.pk), 'asked to be told')

    def test_only_the_customer_of_the_request(self):
        url = reverse('bookings:customer_watch', args=[self.sr.pk])
        for user, status in ((self.stranger, 404), (self.anna, 403), (self.admin, 403)):
            self.client.force_login(user)
            self.assertEqual(self.client.post(url).status_code, status)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertFalse(HandymanWatch.objects.exists())

    def test_not_when_somebody_can_be_chosen(self):
        self.approve(self.bruno)
        page = self.watch()
        self.assertContains(page, 'This is not needed now')
        self.assertFalse(HandymanWatch.objects.exists())

    def test_told_once_when_somebody_is_free(self):
        self.watch()
        self.assertEqual(waiting.notify_waiting_customers(), [])
        self.approve(self.bruno)
        self.assertEqual(waiting.notify_waiting_customers(), [self.sr])
        self.assertEqual(waiting.notify_waiting_customers(), [])
        self.assertEqual(self.titles(self.customer), [f'A handyman is available for {self.sr.reference}'])
        self.assertTrue(Notification.objects.get(recipient=self.customer).url.endswith(f'/{self.sr.pk}/submitted/#choose'))
        page = self.request_page()
        self.assertContains(page, 'data-cp-picker')

    def test_told_again_only_after_asking_again(self):
        self.watch()
        self.approve(self.bruno)
        waiting.notify_waiting_customers()
        self.leave_only()
        self.assertContains(self.request_page(), 'Tell me when one is available')
        self.watch()
        self.approve(self.chloe)
        self.assertEqual(waiting.notify_waiting_customers(), [self.sr])

    def test_choosing_ends_the_watch(self):
        self.watch()
        self.approve(self.bruno)
        services.change_handyman(self.sr, self.bruno)
        self.assertFalse(HandymanWatch.objects.exists())

    def test_cancelling_ends_the_watch(self):
        self.watch()
        cancellation.cancel_request(self.sr, self.customer, 'I found somebody else', role='customer')
        self.assertFalse(HandymanWatch.objects.exists())
        self.approve(self.bruno)
        self.assertEqual(waiting.notify_waiting_customers(), [])

    def test_two_customers_wait_for_the_same_handyman(self):
        self.watch()
        other = ServiceRequest.objects.create(customer=self.stranger, service_category='Plumbing', status='reviewing',
                                              problem_description='Leak', chosen_handyman=self.anna)
        Offer.objects.create(service_request=other, handyman=self.anna, status=Offer.STATUS_REJECTED)
        waiting.watch_for_handyman(other, self.stranger)
        self.approve(self.bruno)
        self.limit(1)
        self.assertEqual(waiting.notify_waiting_customers(), [self.sr, other])
        services.respond_to_assignment(services.change_handyman(self.sr, self.bruno), self.bruno, True)
        self.assertContains(self.page(self.stranger, 'customer_portal:request_submitted', other.pk), PANEL)

    def free(self, action):
        """What the customer hears right after `action`, without waiting for the hourly task."""
        self.watch()
        Notification.objects.filter(recipient=self.customer).delete()
        with self.captureOnCommitCallbacks(execute=True):
            action()
        return f'A handyman is available for {self.sr.reference}' in self.titles(self.customer)

    def test_told_when_a_pause_ends(self):
        self.approve(self.bruno)
        self.set_profile(self.bruno, paused=True)
        self.client.force_login(self.bruno)
        self.assertTrue(self.free(lambda: self.page(self.bruno, 'dashboard:take_jobs_again', post={})))

    def test_told_when_a_place_becomes_free(self):
        self.approve(self.bruno)
        other = self.request_for(self.bruno)
        ServiceRequest.objects.filter(pk=other.pk).update(status='assigned')
        offer = Offer.objects.create(service_request=other, handyman=self.bruno, status=Offer.STATUS_ACCEPTED)
        self.limit(1)
        self.assertTrue(self.free(lambda: cancellation.withdraw(offer, self.bruno, 'I am ill for two weeks now.')))

    def test_told_when_a_subscription_is_paid(self):
        self.approve(self.bruno)
        subscription = self.bruno.subscription
        type(subscription).objects.filter(pk=subscription.pk).update(expires_on=timezone.localdate() - timedelta(days=90))
        subscription.refresh_from_db()
        self.assertTrue(self.free(subscription.activate_after_payment))

    def test_told_when_a_handyman_is_approved(self):
        from unittest import mock
        with mock.patch('accounts.models.HandymanProfile.missing_requirements', return_value=[]), \
                mock.patch('accounts.admin_verification._notify', return_value=True):
            self.assertTrue(self.free(lambda: self.page(self.admin, 'accounts_admin:handyman_decide', self.bruno.pk,
                                                        post={'decision': 'approve'})))

    def test_told_when_the_limit_is_raised_or_a_job_is_finished_by_the_command(self):
        self.watch()
        self.approve(self.bruno)
        out = StringIO()
        call_command('run_hourly_tasks', stdout=out, stderr=StringIO())
        self.assertIn('1 customer(s) told', out.getvalue())
        self.assertIn('All hourly tasks finished', out.getvalue())
        out = StringIO()
        call_command('run_daily_tasks', stdout=out, stderr=StringIO())
        self.assertIn('0 customer(s) told', out.getvalue())


class AskAgain(NobodyBase):
    """An offer that was only taken back before an answer does not block the handyman for ever."""

    def late(self, offer):
        Offer.objects.filter(pk=offer.pk).update(sent_at=timezone.now() - timedelta(hours=30))

    def test_after_a_timeout_he_can_be_asked_again(self):
        self.approve(self.bruno)
        self.approve(self.chloe)
        sr = self.request_for(self.bruno)
        self.late(services.send_request(sr))
        second = services.change_handyman(sr, self.chloe)            # bruno's unanswered offer is taken back
        services.respond_to_assignment(second, self.chloe, False)
        again = services.change_handyman(sr, self.bruno)
        self.assertEqual((again.handyman, again.status), (self.bruno, Offer.STATUS_SENT))
        self.assertEqual(sr.handyman_responses.filter(handyman=self.bruno).count(), 2)
        self.assertContains(self.page(self.bruno, 'dashboard:job_requests'), sr.reference)

    def test_after_a_decline_or_after_leaving_he_is_not(self):
        self.anna_leaves()
        with self.assertRaisesMessage(ValidationError, 'already received'):
            services.change_handyman(self.sr, self.anna)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Offer.objects.create(service_request=self.sr, handyman=self.anna)

    def test_a_new_category_counts(self):
        self.anna_leaves()
        painter = self.handyman('paula')
        painter.handyman_profile.categories.set([ServiceCategory.objects.get_or_create(name='Painting')[0]])
        self.assertContains(self.request_page(), PANEL)
        painter.handyman_profile.categories.add(self.plumbing)
        self.assertNotContains(self.request_page(), PANEL)
