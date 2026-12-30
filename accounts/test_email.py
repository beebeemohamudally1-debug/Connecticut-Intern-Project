"""Emails: the check_email command, and what people see when an email cannot be sent."""
import smtplib
import socket
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from . import auth_messages as M
from .management.commands.check_email import provider
from .models import EmailVerification, HandymanProfile
from .views import EMAIL_FAILED

User = get_user_model()
NOTHING = {'GMAIL_ADDRESS': '', 'GMAIL_APP_PASSWORD': '', 'RESEND_API_KEY': ''}
GMAIL = {**NOTHING, 'GMAIL_ADDRESS': 'me@gmail.com', 'GMAIL_APP_PASSWORD': 'abcdabcdabcdabcd'}
RESEND = {**NOTHING, 'RESEND_API_KEY': 're_secret', 'DEFAULT_FROM_EMAIL': 'HandyConnect <no-reply@site.mu>'}
DOWN = ConnectionRefusedError('no answer')


def check(**options):
    out = StringIO()
    call_command('check_email', stdout=out, **options)
    return out.getvalue()


class CheckEmailTests(TestCase):
    def test_which_service_is_used(self):
        for values, service in ((NOTHING, 'none'), (GMAIL, 'Gmail'), (RESEND, 'Resend'), ({**GMAIL, 'RESEND_API_KEY': 'x'}, 'Gmail'),
                                ({**RESEND, 'GMAIL_ADDRESS': 'me@gmail.com'}, 'Resend')):
            with self.subTest(service=service), override_settings(**values):
                self.assertEqual(provider(), service)
                self.assertIn(f'Service: {service}', check())
        self.assertEqual(mail.outbox, [])                                       # nothing is sent without --to

    def test_the_real_backend_is_reported_even_when_overridden(self):
        """Review: a development override must not hide behind the .env values."""
        console = {'default': {'BACKEND': 'django.core.mail.backends.console.EmailBackend'}}
        with override_settings(**GMAIL, MAILERS=console):
            out = check()
        self.assertIn('Backend: django.core.mail.backends.console.EmailBackend (printed in the terminal)', out)
        self.assertIn('.env is set for Gmail, but the website uses django.core.mail.backends.console.EmailBackend', out)
        self.assertNotIn('Add --to', out)

    def test_setup_mistakes_are_named(self):
        for values, text in (({**NOTHING, 'GMAIL_ADDRESS': 'me@gmail.com'}, 'GMAIL_APP_PASSWORD is empty'),
                             ({**GMAIL, 'GMAIL_APP_PASSWORD': 'my password'}, 'not your normal Gmail password'),
                             ({**GMAIL, 'RESEND_API_KEY': 'x'}, 'RESEND_API_KEY is ignored'),
                             ({**RESEND, 'DEFAULT_FROM_EMAIL': 'HandyConnect <onboarding@resend.dev>'}, 'only delivers to')):
            with self.subTest(text=text), override_settings(**values):
                self.assertIn(text, check())

    def test_sends_one_test_email(self):
        smtp = {'default': {'BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
                            'OPTIONS': {'host': 'smtp.gmail.com', 'port': 587, 'use_tls': True}}}
        with override_settings(**GMAIL, MAILERS=smtp), patch('accounts.management.commands.check_email.send_mail') as sent:
            out = check(to='you@example.com')
        self.assertIn('Backend: django.core.mail.backends.smtp.EmailBackend (smtp.gmail.com:587)', out)
        self.assertIn('Sent to you@example.com', out)
        self.assertEqual(sent.call_args.args[3], ['you@example.com'])
        with override_settings(**GMAIL):                                # the tests use the in-memory backend
            out = check(to='you@example.com')
        self.assertIn('No real email was sent', out)
        self.assertEqual([m.to for m in mail.outbox], [['you@example.com']])
        with self.assertRaisesMessage(CommandError, 'not a valid email address'):
            check(to='nobody')

    def test_common_failures_are_explained_and_no_secret_is_shown(self):
        failures = (
            (GMAIL, smtplib.SMTPAuthenticationError(535, b'bad abcdabcdabcdabcd'), 'Gmail refused the sign-in'),
            (RESEND, smtplib.SMTPAuthenticationError(535, b're_secret'), 'Resend refused the key'),
            (GMAIL, TimeoutError('timed out'), 'Port 587 may be blocked'),
            (GMAIL, socket.gaierror('x'), 'could not be found'),
            (RESEND, smtplib.SMTPSenderRefused(550, b'no', 'a@b.c'), 'a domain you verified'),
            (RESEND, smtplib.SMTPDataError(451, b'limit'), 'Try again later'),
            (RESEND, smtplib.SMTPRecipientsRefused({'a@b.c': (550, b'no')}), 'Check its spelling'),
            (GMAIL, ValueError('odd'), 'could not be sent'))
        for values, error, text in failures:
            with self.subTest(text=text), override_settings(**values), \
                    patch('accounts.management.commands.check_email.send_mail', side_effect=error):
                with self.assertRaises(CommandError) as caught:
                    check(to='you@example.com')
                self.assertIn(text, str(caught.exception))
                self.assertNotIn('abcdabcdabcdabcd', str(caught.exception))
                self.assertNotIn('re_secret', str(caught.exception))


class MailIsDownTests(TestCase):
    """Nobody waits for a code that was never sent, and nothing that was done is lost."""

    def setUp(self):
        cache.clear()
        self.addCleanup(patch.stopall)
        patch('accounts.verification.send_mail', side_effect=DOWN).start()
        self.open = patch('django.core.mail.backends.locmem.EmailBackend.open', create=True, side_effect=DOWN).start()
        self.logs = self.enterContext(self.assertLogs('accounts', 'ERROR'))

    def test_password_reset_says_so_and_gives_no_account_away(self):
        User.objects.create_user('rst', email='known@example.com', password='x')
        answers = []
        for email in ('known@example.com', 'unknown@example.com'):
            page = self.client.post(reverse('accounts:forgot_password'), {'email': email})
            self.assertContains(page, EMAIL_FAILED)
            self.assertNotContains(page, M.FORGOT_GENERIC)
            answers.append(page.content.decode().replace(email, ''))
        self.assertEqual(*[answer.split('csrfmiddlewaretoken')[0] for answer in answers])
        self.assertEqual(EmailVerification.objects.count(), 0)                  # so they can try again at once

    def test_the_next_try_works_at_once(self):
        User.objects.create_user('rst', email='known@example.com', password='x')
        url = reverse('accounts:forgot_password')
        self.client.post(url, {'email': 'known@example.com'})
        with patch('accounts.verification.send_mail'):
            self.assertContains(self.client.post(url, {'email': 'known@example.com'}), M.FORGOT_GENERIC)

    def test_first_administrator_login(self):
        User.objects.create_user('boss', email='boss@example.com', password='demo12345', role='admin', is_staff=True)
        page = self.client.post(reverse('accounts:admin_login'), {'email': 'boss@example.com', 'password': 'demo12345'})
        self.assertContains(page, EMAIL_FAILED)
        with patch('accounts.verification.send_mail'):
            page = self.client.post(reverse('accounts:admin_login'), {'email': 'boss@example.com', 'password': 'demo12345'})
        self.assertRedirects(page, reverse('accounts:admin_first_verify'), fetch_redirect_response=False)
        EmailVerification.objects.all().delete()
        self.assertContains(self.client.post(reverse('accounts:admin_first_verify'), {'action': 'resend'}), EMAIL_FAILED)

    def test_a_registration_decision_is_kept_and_the_administrator_is_told(self):
        admin = User.objects.create_user('boss', password='x', role='admin', is_staff=True)
        handyman = User.objects.create_user('hand', email='hand@example.com', password='x', role='handyman')
        profile = HandymanProfile.objects.create(user=handyman, status=HandymanProfile.STATUS_PENDING)
        self.client.force_login(admin)
        with patch('accounts.admin_verification.send_mail', side_effect=DOWN):
            page = self.client.post(reverse('accounts_admin:handyman_decide', args=[handyman.pk]),
                                    {'decision': 'reject', 'notes': 'Missing papers'}, follow=True)
        self.assertContains(page, 'The decision was saved, but the email to hand@example.com could not be sent.')
        profile.refresh_from_db()
        self.assertEqual(profile.status, HandymanProfile.STATUS_REJECTED)
