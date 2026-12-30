from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, TransactionTestCase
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
        self.assertEqual(Notification.objects.get(recipient=self.h1).url, reverse('bookings:thread_page', args=[self.sr.pk]))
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
        listing = self.client.get(reverse('dashboard:job_requests'))
        self.assertContains(listing, reverse('bookings:thread_page', args=[self.sr.pk]))   # Messages action stays
        r = self.client.get(reverse('bookings:thread_page', args=[self.sr.pk]))
        self.assertContains(r, 'Which floor?')
        self.assertContains(r, 'Second')
        self.assertContains(r, 'You have declined or left this request.')
        self.assertNotContains(r, 'name="body"')
        # the customer still sees it, read only
        self.client.force_login(self.customer)
        page = self.client.get(reverse('customer_portal:request_submitted', args=[self.sr.pk]))
        self.assertContains(page, 'Which floor?')

    def test_conversations_are_collapsible_and_open_when_waiting(self):
        thread.post_message(self.h1, self.sr, 'Which floor?')
        self.client.force_login(self.customer)
        url = reverse('customer_portal:request_submitted', args=[self.sr.pk])
        page = self.client.get(url).content.decode()
        self.assertIn('<details class="rt-box"', page)
        box = page[page.index(f'id="thread-{self.sr.pk}-{self.h1.pk}"') - 40:][:120]
        self.assertIn(' open', box)                                   # waiting for the customer: open
        box = page[page.index(f'id="thread-{self.sr.pk}-{self.h2.pk}"') - 40:][:120]
        self.assertNotIn(' open', box)                                # nothing from h2: closed
        self.client.force_login(self.h1)                              # the handyman asked last: not waiting, but the
        page = self.client.get(reverse('bookings:thread_page', args=[self.sr.pk])).content.decode()   # own page opens it
        box = page[page.index(f'id="thread-{self.sr.pk}-{self.h1.pk}"') - 40:][:120]
        self.assertIn(' open', box)

    def test_error_shown_not_saved(self):
        self.client.force_login(self.h1)
        self.client.post(self.url(), {'body': ''})
        self.assertEqual(RequestMessage.objects.count(), 0)

    def test_pages_show_thread(self):
        thread.post_message(self.h1, self.sr, 'Which floor?')
        self.client.force_login(self.customer)
        self.assertContains(self.client.get(reverse('customer_portal:request_submitted', args=[self.sr.pk])), 'Which floor?')
        self.client.force_login(self.h1)
        self.assertContains(self.client.get(reverse('bookings:thread_page', args=[self.sr.pk])), 'Which floor?')
        self.client.force_login(self.admin)
        r = self.client.get(reverse('bookings:admin_request_detail', args=[self.sr.pk]))
        self.assertContains(r, 'Which floor?')
        self.assertNotContains(r, 'name="body"')


class MessagesActionTests(ThreadBase):
    """A Messages action beside each request opens its conversation on a page of its own, outside the lists."""

    def add_requests(self, n, status=ServiceRequestAssignment.STATUS_SENT):
        for i in range(n):
            sr = ServiceRequest.objects.create(customer=self.customer, problem_description=f'Other {i}')
            ServiceRequestAssignment.objects.create(service_request=sr, handyman=self.h1, status=status)

    def test_lists_carry_a_messages_action_and_no_inline_thread(self):
        thread.post_message(self.h1, self.sr, 'Which floor?')
        thread.post_message(self.customer, self.sr, 'Second floor', handyman=self.h1)
        self.client.force_login(self.h1)
        page = self.client.get(reverse('dashboard:job_requests'))
        self.assertContains(page, reverse('bookings:thread_page', args=[self.sr.pk]))
        self.assertContains(page, 'Messages (2)')
        self.assertNotContains(page, 'Which floor?')                  # the conversation is not repeated in the list
        self.assertNotContains(page, 'rt-scope')

    def test_action_on_answered_requests_too(self):
        self.a1.status = ServiceRequestAssignment.STATUS_ACCEPTED
        self.a1.save()
        self.client.force_login(self.h1)
        self.assertContains(self.client.get(reverse('dashboard:job_requests')),
                            reverse('bookings:thread_page', args=[self.sr.pk]))

    def test_notification_link_works_whatever_the_page(self):
        self.add_requests(12)                                         # the request is far from page 1
        thread.post_message(self.h1, self.sr, 'Which floor?')
        thread.post_message(self.customer, self.sr, 'Second floor', handyman=self.h1)
        link = Notification.objects.filter(recipient=self.h1).latest('pk').url
        self.client.force_login(self.h1)
        page = self.client.get(link)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Second floor')
        self.assertContains(page, 'Waiting for your reply')

    def test_page_access(self):
        url = reverse('bookings:thread_page', args=[self.sr.pk])
        stranger = make_user('hand3', 'handyman')
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.customer)
        self.assertRedirects(self.client.get(url), reverse('customer_portal:request_submitted', args=[self.sr.pk]) + f'#thread-req-{self.sr.pk}',
                             fetch_redirect_response=False)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)       # to the login page

    def test_form_on_the_page_returns_to_the_page(self):
        self.client.force_login(self.h1)
        url = reverse('bookings:thread_page', args=[self.sr.pk])
        self.assertContains(self.client.get(url), f'name="next" value="{url}"')


class SimultaneousSendTests(TransactionTestCase):
    """Real concurrent sends, from separate database connections, released together. However the database
    serialises them (row lock, or the single-writer lock on SQLite), no more than MAX_IN_A_ROW can get through."""

    def setUp(self):
        self.customer = make_user('cust', 'customer')
        self.h1 = make_user('hand1', 'handyman')
        self.sr = ServiceRequest.objects.create(customer=self.customer, problem_description='Leak')
        ServiceRequestAssignment.objects.create(service_request=self.sr, handyman=self.h1)

    def burst(self, count):
        import threading
        from django.db import OperationalError, connection
        barrier, outcomes = threading.Barrier(count), []

        def send(i):
            try:
                barrier.wait(timeout=10)
                thread.post_message(self.h1, self.sr, f'question {i}')
                outcomes.append('saved')
            except ValidationError:
                outcomes.append('refused')
            except OperationalError:
                outcomes.append('busy')                    # the database turned this one away: it was not saved
            finally:
                connection.close()

        threads = [threading.Thread(target=send, args=(i,)) for i in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        return outcomes

    def test_a_burst_never_passes_the_limit(self):
        for round_number in range(3):                       # a few rounds, so a lucky ordering cannot hide a gap
            RequestMessage.objects.all().delete()
            outcomes = self.burst(8)
            saved = RequestMessage.objects.filter(handyman=self.h1, author=self.h1).count()
            self.assertEqual(len(outcomes), 8)
            # 'saved' is what the sender was told; a turned-away sender may still have saved before the notification
            # step was refused, so the database is the truth and it is the limit that matters
            self.assertLessEqual(saved, thread.MAX_IN_A_ROW, outcomes)
            self.assertEqual(outcomes.count('saved') + outcomes.count('refused') + outcomes.count('busy'), 8)
            self.assertGreaterEqual(outcomes.count('refused') + outcomes.count('busy'), 8 - thread.MAX_IN_A_ROW)

    def test_burst_from_a_thread_that_already_has_two_in_a_row(self):
        thread.post_message(self.h1, self.sr, 'one')
        thread.post_message(self.h1, self.sr, 'two')
        outcomes = self.burst(6)
        self.assertEqual(len(outcomes), 6)
        self.assertLessEqual(RequestMessage.objects.filter(author=self.h1).count(), thread.MAX_IN_A_ROW)


class ContentionAndOldLinkTests(ThreadBase):
    def test_busy_database_gives_a_friendly_message_not_an_error_page(self):
        from unittest import mock
        from django.db import OperationalError
        self.client.force_login(self.h1)
        with mock.patch('bookings.thread_views.post_message', side_effect=OperationalError('database is locked')):
            r = self.client.post(reverse('bookings:thread_post', args=[self.sr.pk]), {'body': 'Hi'}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'The system is busy')

    def test_a_busy_database_while_notifying_does_not_undo_the_message(self):
        from unittest import mock
        from django.db import OperationalError
        with mock.patch('bookings.thread.notify_user', side_effect=OperationalError('locked')):
            thread.post_message(self.h1, self.sr, 'Which floor?')
        self.assertEqual(RequestMessage.objects.count(), 1)

    def test_old_handyman_notification_links_still_work(self):
        self.client.force_login(self.h1)
        old = reverse('dashboard:job_requests') + f'?request={self.sr.pk}&thread={self.h1.pk}'
        self.assertRedirects(self.client.get(old), reverse('bookings:thread_page', args=[self.sr.pk]),
                             fetch_redirect_response=False)

    def test_thread_page_has_no_duplicate_back_link(self):
        self.client.force_login(self.h1)
        page = self.client.get(reverse('bookings:thread_page', args=[self.sr.pk])).content.decode()
        self.assertNotIn('Back to Job Requests', page)
