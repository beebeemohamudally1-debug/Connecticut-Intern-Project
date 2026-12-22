from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from notifications.models import Notification

from . import thread
from .models import RequestMessage, ServiceRequest, ServiceRequestAssignment

User = get_user_model()


def make_user(name, role, **extra):
    return User.objects.create_user(username=name, email=f'{name}@example.com', password='x12345678', role=role, **extra)


class ThreadBase(TestCase):
    def setUp(self):
        self.customer = make_user('cust', 'customer')
        self.other = make_user('cust2', 'customer')
        self.h1 = make_user('hand1', 'handyman')
        self.h2 = make_user('hand2', 'handyman')
        self.admin = make_user('adm', 'admin', is_staff=True)
        self.sr = ServiceRequest.objects.create(customer=self.customer, problem_description='Leak')
        self.a1 = ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=self.h1)
        self.a2 = ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=self.h2)


class RulesTests(ThreadBase):
    def test_handyman_asks_and_customer_replies(self):
        thread.post_message(self.h1, self.sr, 'Which floor is the leak on?')
        thread.post_message(self.customer, self.sr, 'Second floor', handyman=self.h1)
        self.assertEqual([m.author for m in thread.thread_messages(self.sr, self.h1)], [self.h1, self.customer])

    def test_threads_are_separate_per_handyman(self):
        thread.post_message(self.h1, self.sr, 'Q1')
        thread.post_message(self.h2, self.sr, 'Q2')
        self.assertEqual([t['messages'][0].body for t in thread.threads_for(self.h1, self.sr)], ['Q1'])
        self.assertEqual(len(thread.threads_for(self.customer, self.sr)), 2)
        self.assertEqual(len(thread.threads_for(self.admin, self.sr)), 2)

    def test_customer_must_name_the_handyman_when_two(self):
        with self.assertRaises(ValidationError):
            thread.post_message(self.customer, self.sr, 'hello')

    def test_customer_cannot_write_to_a_handyman_not_on_the_request(self):
        stranger = make_user('hand3', 'handyman')
        with self.assertRaises(ValidationError):
            thread.post_message(self.customer, self.sr, 'hello', handyman=stranger)
        self.assertEqual(RequestMessage.objects.count(), 0)

    def test_flood_check_holds_when_two_posts_pass_the_first_check(self):
        # Two messages sent at the same moment both pass the check made before saving; the check after saving stops
        # the one that goes over the limit and rolls it back.
        from unittest import mock
        with mock.patch.object(thread, 'block_reason', return_value=''):
            for i in range(thread.MAX_IN_A_ROW):
                thread.post_message(self.h1, self.sr, f'q{i}')
            with self.assertRaises(ValidationError):
                thread.post_message(self.h1, self.sr, 'one too many')
        self.assertEqual(RequestMessage.objects.count(), thread.MAX_IN_A_ROW)
        self.assertEqual(Notification.objects.filter(recipient=self.customer).count(), thread.MAX_IN_A_ROW)

    def test_customer_default_when_only_one(self):
        self.a2.delete()
        thread.post_message(self.customer, self.sr, 'hello')
        self.assertEqual(RequestMessage.objects.get().handyman, self.h1)

    def test_admin_cannot_write(self):
        with self.assertRaises(ValidationError):
            thread.post_message(self.admin, self.sr, 'hi', handyman=self.h1)

    def test_strangers_denied(self):
        with self.assertRaises(PermissionDenied):
            thread.post_message(self.other, self.sr, 'hi', handyman=self.h1)
        self.assertEqual(thread.threads_for(self.other, self.sr), [])

    def test_declined_handyman_cannot_write(self):
        self.a1.status = ServiceRequestAssignment.STATUS_REJECTED
        self.a1.save()
        with self.assertRaises(ValidationError):
            thread.post_message(self.h1, self.sr, 'still here?')

    def test_never_offered_handyman_sees_nothing(self):
        stranger = make_user('hand3', 'handyman')
        self.assertEqual(thread.threads_for(stranger, self.sr), [])

    def test_declined_handyman_keeps_history_read_only(self):
        thread.post_message(self.h1, self.sr, 'Q')
        self.a1.status = ServiceRequestAssignment.STATUS_REJECTED
        self.a1.save()
        t = thread.threads_for(self.h1, self.sr)[0]
        self.assertFalse(t['can_write'])
        self.assertEqual(len(t['messages']), 1)

    def test_closed_request_takes_no_messages(self):
        self.sr.status = ServiceRequest.STATUS_CANCELLED
        self.sr.save()
        with self.assertRaises(ValidationError):
            thread.post_message(self.h1, self.sr, 'late')

    def test_empty_and_too_long(self):
        for body in ('', '   ', 'x' * (thread.MAX_LENGTH + 1)):
            with self.assertRaises(ValidationError):
                thread.post_message(self.h1, self.sr, body)
        thread.post_message(self.h1, self.sr, 'x' * thread.MAX_LENGTH)

    def test_no_flooding(self):
        for i in range(thread.MAX_IN_A_ROW):
            thread.post_message(self.h1, self.sr, f'q{i}')
        with self.assertRaises(ValidationError):
            thread.post_message(self.h1, self.sr, 'more')
        thread.post_message(self.customer, self.sr, 'ok', handyman=self.h1)
        thread.post_message(self.h1, self.sr, 'thanks')

    def test_notifications(self):
        thread.post_message(self.h1, self.sr, 'Question?')
        n = Notification.objects.get(recipient=self.customer)
        self.assertIn(f'?thread={self.h1.pk}#thread-{self.sr.pk}-{self.h1.pk}', n.url)
        thread.post_message(self.customer, self.sr, 'Answer', handyman=self.h1)
        self.assertEqual(Notification.objects.filter(recipient=self.h1).count(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.admin).count(), 0)


class ViewTests(ThreadBase):
    def url(self):
        return reverse('bookings:thread_post', args=[self.sr.pk])

    def test_handyman_posts(self):
        self.client.force_login(self.h1)
        r = self.client.post(self.url(), {'body': 'Hi', 'next': reverse('dashboard:job_requests')})
        self.assertRedirects(r, reverse('dashboard:job_requests'), fetch_redirect_response=False)
        self.assertEqual(RequestMessage.objects.count(), 1)

    def test_customer_posts_to_chosen_handyman(self):
        self.client.force_login(self.customer)
        self.client.post(self.url(), {'body': 'Hi', 'handyman': self.h2.pk})
        self.assertEqual(RequestMessage.objects.get().handyman, self.h2)

    def test_other_customer_forbidden(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url(), {'body': 'Hi', 'handyman': self.h1.pk}).status_code, 403)

    def test_get_not_allowed_and_login_needed(self):
        self.assertIn(self.client.get(self.url()).status_code, (302, 405))
        self.client.force_login(self.h1)
        self.assertEqual(self.client.get(self.url()).status_code, 405)

    def test_open_redirect_ignored(self):
        self.client.force_login(self.h1)
        r = self.client.post(self.url(), {'body': 'Hi', 'next': 'https://evil.example/'})
        self.assertNotIn('evil', r['Location'])

    def test_invalid_handyman_ids_are_rejected_not_redirected(self):
        self.a2.delete()                       # only h1 is left: an unknown id must still not fall back to h1
        self.client.force_login(self.customer)
        for bad in ('abc', '99999', str(self.customer.pk), ''):
            self.client.post(self.url(), {'body': 'Hi', 'handyman': bad})
        self.assertEqual(RequestMessage.objects.count(), 0)
        self.client.post(self.url(), {'body': 'Hi'})            # no id at all, one handyman: fine
        self.assertEqual(RequestMessage.objects.get().handyman, self.h1)

    def test_handyman_not_on_request_rejected(self):
        stranger = make_user('hand3', 'handyman')
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(self.url(), {'body': 'Hi'}).status_code, 403)

    def test_declined_handyman_history_stays_on_their_page_read_only(self):
        thread.post_message(self.h1, self.sr, 'Which floor?')
        thread.post_message(self.customer, self.sr, 'Second', handyman=self.h1)
        self.client.force_login(self.h1)
        self.client.post(reverse('bookings:handyman_respond', args=[self.a1.pk]), {'action': 'reject'})
        self.a1.refresh_from_db()
        self.assertEqual(self.a1.status, ServiceRequestAssignment.STATUS_REJECTED)
        r = self.client.get(reverse('dashboard:job_requests'))
        self.assertContains(r, 'Which floor?')
        self.assertContains(r, 'Second')
        self.assertContains(r, 'You have declined or left this request.')
        self.assertNotContains(r, 'name="body"')
        # the customer still sees it, read only
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_portal:request_submitted', args=[self.sr.pk]))
        self.assertContains(page, 'Which floor?')

    def test_conversations_are_collapsible_and_open_when_waiting_or_targeted(self):
        thread.post_message(self.h1, self.sr, 'Which floor?')
        self.client.force_login(self.customer)
        url = reverse('customer_portal:request_submitted', args=[self.sr.pk])
        page = self.client.get(url).content.decode()
        self.assertIn('<details class="rt-box"', page)
        box = page[page.index(f'id="thread-{self.sr.pk}-{self.h1.pk}"') - 40:][:120]
        self.assertIn(' open', box)                                   # waiting for the customer: open
        self.client.force_login(self.h1)                              # the handyman asked last: not waiting, closed
        page = self.client.get(reverse('dashboard:job_requests')).content.decode()
        box = page[page.index(f'id="thread-{self.sr.pk}-{self.h1.pk}"') - 40:][:120]
        self.assertNotIn(' open', box)
        page = self.client.get(reverse('dashboard:job_requests') + f'?request={self.sr.pk}&thread={self.h1.pk}').content.decode()
        box = page[page.index(f'id="thread-{self.sr.pk}-{self.h1.pk}"') - 40:][:120]
        self.assertIn(' open', box)                                   # targeted by the notification link

    def test_error_shown_not_saved(self):
        self.client.force_login(self.h1)
        self.client.post(self.url(), {'body': ''})
        self.assertEqual(RequestMessage.objects.count(), 0)

    def test_pages_show_thread(self):
        thread.post_message(self.h1, self.sr, 'Which floor?')
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('customer_portal:request_submitted', args=[self.sr.pk])), 'Which floor?')
        self.client.force_login(self.h1)
        self.assertContains(self.client.get(reverse('dashboard:job_requests')), 'Which floor?')
        self.client.force_login(self.admin)
        r = self.client.get(reverse('bookings:admin_request_detail', args=[self.sr.pk]))
        self.assertContains(r, 'Which floor?')
        self.assertNotContains(r, 'name="body"')


class DeepLinkTests(ThreadBase):
    def test_notification_link_opens_the_right_page_of_the_handyman_list(self):
        # Seven more requests offered after this one: the first request is on page 2 of 5-per-page "new" requests
        for i in range(7):
            sr = ServiceRequest.objects.create(customer=self.customer, problem_description=f'Other {i}')
            ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.h1)
        thread.post_message(self.h1, self.sr, 'Which floor?')
        thread.post_message(self.customer, self.sr, 'Second floor', handyman=self.h1)
        link = Notification.objects.filter(recipient=self.h1).latest('pk').url
        self.client.force_login(self.h1)
        plain = self.client.get(reverse('dashboard:job_requests'))
        self.assertNotContains(plain, 'Second floor')                # not on page 1
        page = self.client.get(link)
        self.assertContains(page, 'Second floor')
        self.assertContains(page, f'id="thread-{self.sr.pk}-{self.h1.pk}"')

    def test_a_page_the_person_chose_wins(self):
        for i in range(7):
            sr = ServiceRequest.objects.create(customer=self.customer, problem_description=f'Other {i}')
            ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.h1)
        thread.post_message(self.h1, self.sr, 'Which floor?')
        self.client.force_login(self.h1)
        url = reverse('dashboard:job_requests') + f'?request={self.sr.pk}&thread={self.h1.pk}&new_page=1'
        self.assertNotContains(self.client.get(url), 'Which floor?')

    def test_answered_request_on_a_later_page(self):
        for i in range(7):
            sr = ServiceRequest.objects.create(customer=self.customer, problem_description=f'Other {i}')
            ServiceRequestAssignment.objects.create(
                service_request=sr, handyman=self.h1, status=ServiceRequestAssignment.STATUS_ACCEPTED)
        self.a1.status = ServiceRequestAssignment.STATUS_ACCEPTED
        self.a1.save()
        thread.post_message(self.h1, self.sr, 'Which floor?')
        self.client.force_login(self.h1)
        r = self.client.get(reverse('dashboard:job_requests') + f'?request={self.sr.pk}&thread={self.h1.pk}')
        self.assertContains(r, 'Which floor?')
