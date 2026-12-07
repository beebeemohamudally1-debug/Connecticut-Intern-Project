from django.contrib.auth import get_user_model
from django.test import TestCase

import helpdesk

from .models import Ticket, TicketMessage

User = get_user_model()
PASSWORD = 'Str0ngPass!word'


class TicketModelTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            username='tc1', email='tc1@example.com', password=PASSWORD, role='customer')
        self.handyman = User.objects.create_user(
            username='th1', email='th1@example.com', password=PASSWORD, role='handyman')

    def make(self, **kwargs):
        data = {'opened_by': self.customer, 'subject': 'My payment is missing'}
        data.update(kwargs)
        return Ticket.objects.create(**data)

    def test_reference_is_created_automatically(self):
        first, second = self.make(), self.make()
        self.assertRegex(first.reference, r'^HLP-\d+$')
        self.assertNotEqual(first.reference, second.reference)

    def test_a_new_ticket_is_open_and_needs_an_administrator(self):
        ticket = self.make()
        self.assertEqual(ticket.status, Ticket.OPEN)
        self.assertTrue(ticket.needs_admin)
        self.assertIn(ticket, Ticket.objects.needing_admin())

    def test_tickets_are_never_deleted(self):
        ticket = self.make()
        with self.assertRaises(RuntimeError):
            ticket.delete()
        with self.assertRaises(RuntimeError):
            Ticket.objects.all().delete()
        self.assertTrue(Ticket.objects.filter(pk=ticket.pk).exists())

    def test_messages_are_never_deleted(self):
        ticket = self.make()
        message = TicketMessage.objects.create(ticket=ticket, author=self.customer, body='Hello')
        with self.assertRaises(RuntimeError):
            message.delete()

    def test_messages_are_listed_oldest_first(self):
        ticket = self.make()
        TicketMessage.objects.create(ticket=ticket, author=self.customer, body='first')
        TicketMessage.objects.create(ticket=ticket, author=self.handyman, body='second', from_admin=True)
        self.assertEqual([m.body for m in ticket.messages.all()], ['first', 'second'])

    def test_a_closed_ticket_shows_its_outcome(self):
        ticket = self.make(status=Ticket.CLOSED, outcome=Ticket.DENIED)
        self.assertEqual(ticket.status_label, 'Denied')
        self.assertEqual(self.make(status=Ticket.CLOSED).status_label, 'Closed')

    def test_some_ticket_types_are_for_one_role_only(self):
        self.assertIn('payout', Ticket.CATEGORIES_BY_ROLE['handyman'])
        self.assertNotIn('payout', Ticket.CATEGORIES_BY_ROLE['customer'])
        self.assertIn('no_show', Ticket.CATEGORIES_BY_ROLE['customer'])
        self.assertNotIn('no_show', Ticket.CATEGORIES_BY_ROLE['handyman'])