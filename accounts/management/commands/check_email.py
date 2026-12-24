"""Check that the website can send email, and explain in plain words why it cannot.

    python manage.py check_email                          which service and mail backend are used, and is anything
                                                          missing in .env
    python manage.py check_email --to you@example.com     the same, and send one test email

The password and the key are never shown. Setup steps: docs/EMAIL_SETUP.md
"""
import smtplib
import socket
import ssl

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import get_connection, send_mail
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email

GMAIL, RESEND, TERMINAL = 'Gmail', 'Resend', 'none'


def provider():
    """The service config/settings.py chose."""
    if settings.GMAIL_ADDRESS and settings.GMAIL_APP_PASSWORD:
        return GMAIL
    return RESEND if settings.RESEND_API_KEY else TERMINAL


# Mail backends that never deliver a real email, and where the message goes instead
NOT_SENT = {
    'console': 'printed in the terminal',
    'locmem': 'kept in memory (automated tests)',
    'filebased': 'written to a file',
    'dummy': 'thrown away',
}


def backend():
    """The mail backend Django really uses, whatever set it: (dotted path, where it delivers). The second part is
    'smtp.gmail.com:587' for SMTP, or a NOT_SENT text."""
    connection = get_connection()
    path = f'{type(connection).__module__}.{type(connection).__qualname__}'
    kind = type(connection).__module__.rsplit('.', 1)[-1]
    if kind == 'smtp':
        return path, f'{connection.host}:{connection.port}'
    return path, NOT_SENT.get(kind, 'a custom backend')


def is_real(where):
    """True when the backend sends over SMTP, so a real email leaves this computer."""
    return where not in NOT_SENT.values() and where != 'a custom backend'


def setup_problems():
    """Things in .env that look wrong, before anything is sent."""
    problems = []
    if settings.GMAIL_ADDRESS and not settings.GMAIL_APP_PASSWORD:
        problems.append('GMAIL_ADDRESS is set, but GMAIL_APP_PASSWORD is empty, so Gmail is not used.')
    if settings.GMAIL_APP_PASSWORD and not settings.GMAIL_ADDRESS:
        problems.append('GMAIL_APP_PASSWORD is set, but GMAIL_ADDRESS is empty, so Gmail is not used.')
    if provider() == GMAIL:
        if len(settings.GMAIL_APP_PASSWORD) != 16:
            problems.append('GMAIL_APP_PASSWORD should be the 16 letters of an app password, not your normal Gmail password.')
        if settings.RESEND_API_KEY:
            problems.append('Gmail and Resend are both set. Gmail is used, and RESEND_API_KEY is ignored.')
    path, where = backend()
    expected = {GMAIL: 'smtp.gmail.com', RESEND: 'smtp.resend.com'}.get(provider())
    if expected and not where.startswith(expected + ':'):
        problems.append(f'.env is set for {provider()}, but the website uses {path} ({where}). Something else sets the '
                        'mail backend, for example a development override in config/settings.py. No email goes to '
                        f'{provider()}.')
    if provider() == RESEND and 'onboarding@resend.dev' in settings.DEFAULT_FROM_EMAIL:
        problems.append('No verified sender is set (DEFAULT_FROM_EMAIL). Resend then only delivers to the email address of '
                        'your own Resend account.')
    return problems


def explain(error, service):
    """What went wrong and what to do, in plain words."""
    code = getattr(error, 'smtp_code', None)
    if isinstance(error, smtplib.SMTPRecipientsRefused) and error.recipients:
        code = next(iter(error.recipients.values()))[0]
    if isinstance(error, smtplib.SMTPAuthenticationError):
        if service == GMAIL:
            return ('Gmail refused the sign-in.',
                    'Create a new app password (2-Step Verification must be on) and put it in GMAIL_APP_PASSWORD. '
                    'Your normal Gmail password does not work here.')
        return 'Resend refused the key.', 'Create a new API key in Resend and put it in RESEND_API_KEY.'
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return ('The address in --to was refused.',
                'Check its spelling. With Resend and no verified domain, only your own Resend address is accepted.')
    if isinstance(error, (smtplib.SMTPSenderRefused, smtplib.SMTPDataError)):
        if code and 400 <= code < 500:
            return 'The service is refusing messages for now.', 'The daily limit may be reached. Try again later.'
        return ('The sender address was refused.',
                'DEFAULT_FROM_EMAIL must be an address on a domain you verified in Resend.' if service == RESEND else
                'Check GMAIL_ADDRESS. It must be the account that the app password belongs to.')
    if isinstance(error, socket.gaierror):
        return 'The mail server could not be found.', 'Check the internet connection of this computer or server.'
    if isinstance(error, (TimeoutError, ConnectionError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)):
        return ('The mail server did not answer.',
                'Port 587 may be blocked by a firewall, an antivirus, a school or office network, or the hosting plan. '
                'Try another network, or ask the host to open port 587.')
    if isinstance(error, ssl.SSLError):
        return 'The secure connection failed.', 'Check the date and time of this computer, and whether an antivirus scans email.'
    return 'The email could not be sent.', 'Read the technical line below.'


class Command(BaseCommand):
    help = 'Show which email service is used, send a test email and explain common problems. Never shows a password or key.'

    def add_arguments(self, parser):
        parser.add_argument('--to', metavar='ADDRESS', help='Send one test email to this address.')

    def handle(self, *args, **options):
        service, to = provider(), options['to']
        self.stdout.write({
            GMAIL: 'Service: Gmail (smtp.gmail.com, port 587)', RESEND: 'Service: Resend (smtp.resend.com, port 587)',
            TERMINAL: 'Service: none. Emails are only printed in the terminal.'}[service])
        path, where = backend()
        self.stdout.write(f'Backend: {path} ({where})')
        self.stdout.write(f'Sender:  {settings.DEFAULT_FROM_EMAIL}')
        for problem in setup_problems():
            self.stdout.write(self.style.WARNING(f'Check:   {problem}'))
        if service == TERMINAL:
            self.stdout.write('To send real emails, fill in .env. The steps are in docs/EMAIL_SETUP.md.')
        if not to:
            if is_real(where):
                self.stdout.write('Nothing was sent. Add --to with your own address to send a test.')
            return
        try:
            validate_email(to)
        except ValidationError:
            raise CommandError(f'"{to}" is not a valid email address.')
        try:
            send_mail('HandyConnect test email', 'This is a test. If you can read it, the website can send emails.', None, [to])
        except Exception as error:
            what, todo = explain(error, service)
            raise CommandError(f'{what}\nWhat to do: {todo}\nTechnical: {self._technical(error)}')
        if not is_real(where):
            self.stdout.write(self.style.WARNING(f'The test was {where}. No real email was sent.'))
        else:
            self.stdout.write(self.style.SUCCESS(f'Sent to {to}. Check the inbox, and the spam folder.'))

    @staticmethod
    def _technical(error):
        text = f'{type(error).__name__}: {error}'
        for secret in (settings.GMAIL_APP_PASSWORD, settings.RESEND_API_KEY):
            if secret:
                text = text.replace(secret, '***')
        return text[:400]
