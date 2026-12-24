"""The daily subscription job (python manage.py run_subscriptions): who is invoiced, and that it is safe to schedule."""
import os
import subprocess
import sys
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.db import IntegrityError
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import HandymanProfile
from notifications.models import Notification

from .models import DocumentCounter, Invoice
from .subscriptions import HandymanSubscription, SubscriptionReminder, run_daily, why_not_invoiced
from .test_invoicing import PASSWORD, make_user
from .test_subscriptions import make_handyman

PENDING, REJECTED = HandymanProfile.STATUS_PENDING, HandymanProfile.STATUS_REJECTED


def run(*args):
    """The command's output."""
    out = StringIO()
    call_command('run_subscriptions', *args, stdout=out)
    return out.getvalue()


def blocked_handymen():
    """One handyman of every kind that must not be invoiced, and the reason shown."""
    suspended, deactivated = make_handyman('suspended'), make_handyman('deactivated')
    type(suspended).objects.filter(pk=suspended.pk).update(is_suspended=True)
    type(suspended).objects.filter(pk=deactivated.pk).update(is_active=False)
    rows = {make_handyman('pending', status=PENDING): 'still waiting for approval',
            make_handyman('rejected', status=REJECTED): 'was rejected', suspended: 'suspended',
            deactivated: 'deactivated', make_user('noprofile', 'handyman'): 'no handyman profile'}
    for user in rows:
        user.refresh_from_db()
    return rows


class Base(TestCase):
    def setUp(self):
        self.admin = make_user('adm', 'admin')
        self.today = timezone.localdate()

    def sub(self, days_left, username='kevin', **more):
        """A subscription whose paid period ends in this many days."""
        user = make_handyman(username, f'{username}@example.com', **more)
        return HandymanSubscription.objects.create(handyman=user, expires_on=self.today + timedelta(days=days_left))

    def reminders(self, sub):
        """Subjects of the expiry messages, oldest first (the message about the invoice is left out)."""
        return list(sub.reminders.exclude(kind__startswith='invoice:').order_by('pk').values_list('subject', flat=True))


class WhoIsInvoicedTests(Base):
    def test_only_approved_active_and_not_suspended_handymen(self):
        blocked, approved = blocked_handymen(), make_handyman('approved')
        result = run_daily()
        self.assertEqual((result['invoices_issued'], result['not_eligible'], result['failed']), (1, 5, 0))
        self.assertEqual([i.subscription.handyman for i in Invoice.objects.all()], [approved])
        self.assertFalse(HandymanSubscription.objects.exclude(handyman=approved).exists())
        self.assertFalse(Notification.objects.exclude(recipient=approved).exists())
        for user, reason in blocked.items():
            self.assertIn(reason, why_not_invoiced(user))

    def test_someone_approved_later_is_invoiced_on_the_next_run(self):
        user = make_handyman('late', status=PENDING)
        self.assertEqual(run_daily()['invoices_issued'], 0)
        HandymanProfile.objects.filter(user=user).update(status=HandymanProfile.STATUS_ACTIVE)
        self.assertEqual(run_daily()['invoices_issued'], 1)

    def test_a_suspended_handyman_keeps_the_old_invoice_and_gets_no_reminder(self):
        sub = self.sub(3)
        old = sub.issue_invoice()
        type(sub.handyman).objects.filter(pk=sub.handyman_id).update(is_suspended=True)
        run_daily()
        old.refresh_from_db()
        self.assertEqual((old.status, self.reminders(sub)), (Invoice.ISSUED, []))
        self.assertIn(f'has unpaid invoice {old.number}', run('--dry-run'))

    def test_the_admin_button_says_why_and_leaves_nothing_behind(self):
        blocked = blocked_handymen()
        self.client.login(username='adm', password=PASSWORD)
        for user, reason in blocked.items():
            with self.subTest(user=user.username):
                page = self.client.post(reverse('payments:subscription_issue_invoice', args=[user.pk]), follow=True)
                self.assertContains(page, 'No subscription invoice can be issued')
                self.assertContains(page, reason)
        self.assertFalse(Invoice.objects.exists() or HandymanSubscription.objects.exists())

    def test_a_pending_handyman_cannot_start_a_plan(self):
        user = make_handyman('pending', status=PENDING)
        sub = HandymanSubscription.for_handyman(user)
        with self.assertRaisesMessage(ValidationError, 'still waiting for approval'):
            sub.subscribe('yearly', by=user)
        sub.refresh_from_db()
        self.assertEqual((sub.plan, sub.invoices.count()), ('monthly', 0))


class ReminderTests(Base):
    def test_a_missed_day_still_sends_the_reminder_with_the_right_number(self):
        for days_left, sent in ((8, []), (7, ['in 7 days']), (6, ['in 6 days']), (4, ['in 4 days']), (2, ['in 2 days']),
                                (1, ['in 1 day']), (0, ['today'])):
            with self.subTest(days_left=days_left):
                sub = self.sub(days_left, f'h{days_left}')
                run_daily(), run_daily()
                self.assertEqual(self.reminders(sub), [f'Your HandyConnect subscription ends {when}' for when in sent])

    def test_each_stage_is_sent_once_when_it_runs_every_day(self):
        sub = self.sub(10)
        for day in range(20):
            run_daily(today=self.today + timedelta(days=day))
        start = 'Your HandyConnect subscription '
        self.assertEqual(self.reminders(sub), [start + 'ends in 7 days', start + 'ends in 3 days', start + 'ends in 1 day',
                                               start + 'ends today', start + 'needs a payment',
                                               'Last day to renew your HandyConnect subscription', start + 'has lapsed'])
        self.assertEqual(sub.invoices.count(), 1)

    def test_a_skipped_stage_is_not_sent_after_a_later_one(self):
        sub = self.sub(10)
        for day in (4, 8, 8, 9):                # 6, 2, 2 and 1 days left
            run_daily(today=self.today + timedelta(days=day))
        self.assertEqual([s.rsplit('ends ')[-1] for s in self.reminders(sub)], ['in 6 days', 'in 2 days', 'in 1 day'])

    def test_a_reminder_names_the_open_invoice(self):
        sub = self.sub(2)
        run_daily()
        self.assertIn(sub.open_invoice.number, sub.reminders.get(kind__startswith='expiring:3:').message)


class SafetyTests(Base):
    def test_one_failure_does_not_stop_the_others_and_saves_nothing_for_that_one(self):
        users = [make_handyman(name) for name in ('first', 'second', 'third')]
        real = HandymanSubscription.issue_invoice

        def broken(sub, **kwargs):
            invoice = real(sub, **kwargs)
            if sub.handyman == users[1]:
                raise RuntimeError('boom')      # after the invoice was made
            return invoice
        with patch.object(HandymanSubscription, 'issue_invoice', broken), self.assertLogs('payments', 'ERROR') as logs:
            with self.assertRaisesMessage(CommandError, '1 handyman account(s) could not be processed'):
                out = StringIO()
                call_command('run_subscriptions', stdout=out)
        self.assertIn('second: FAILED (RuntimeError)', out.getvalue())
        self.assertIn('invoices issued: 2', out.getvalue())
        self.assertIn('boom', logs.output[0])
        self.assertEqual({i.subscription.handyman for i in Invoice.objects.all()}, {users[0], users[2]})
        self.assertFalse(HandymanSubscription.objects.filter(handyman=users[1]).exists())
        self.assertFalse(Notification.objects.filter(recipient=users[1]).exists())
        self.assertIn('invoices issued: 1,', run())              # the next run repairs it
        self.assertEqual(sorted(i.number[-4:] for i in Invoice.objects.all()), ['0001', '0002', '0003'])   # no gap

    def test_losing_a_race_means_already_done(self):
        sub, real = self.sub(2), HandymanSubscription.issue_invoice
        calls = []

        def lost_once(subscription, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise IntegrityError('UNIQUE constraint failed: payments_invoice.subscription_id')
            return real(subscription, **kwargs)
        with patch.object(HandymanSubscription, 'issue_invoice', lost_once):
            self.assertEqual(run_daily()['failed'], 0)
        self.assertEqual(sub.invoices.count(), 1)

    def test_the_dry_run_changes_nothing_and_matches_the_real_run(self):
        blocked_handymen(), make_handyman('fresh')
        for days in (20, 7, 2, -3):
            self.sub(days, f'd{days}')
        self.sub(1, 'gone').cancel()
        before = self.everything()
        with self.captureOnCommitCallbacks(execute=True):
            text = run('--dry-run')
        self.assertEqual(self.everything(), before)
        self.assertEqual(mail.outbox, [])
        self.assertIn('DRY RUN', text)
        self.assertIn('fresh: would get an invoice of MUR 1,500.00', text)
        self.assertIn('d2: would get the reminder "Your HandyConnect subscription ends in 2 days"', text)
        self.assertIn('pending: skipped, the registration is still waiting for approval', text)
        self.assertNotIn('gone', text)
        plan, real = run_daily(dry_run=True), run_daily()
        for key in ('subscriptions_created', 'invoices_issued', 'messages_sent', 'not_eligible', 'failed'):
            self.assertEqual(plan[key], real[key], key)
        self.assertEqual((real['invoices_issued'], real['messages_sent']), (4, 7))
        after = run_daily(dry_run=True)          # nothing left to do today
        self.assertEqual((after['invoices_issued'], after['messages_sent'], after['subscriptions_created']), (0, 0, 0))

    def everything(self):
        return [list(model.objects.order_by('pk').values()) for model in
                (HandymanSubscription, SubscriptionReminder, Invoice, DocumentCounter, Notification)]

    def test_the_summary_of_a_quiet_day(self):
        self.assertIn('invoices issued: 0, messages sent: 0, not eligible: 0, emails not sent: 0, failed: 0', run())


class EmailTests(TransactionTestCase):
    """Emails leave when the invoice is really saved, so these tests need real transactions."""

    def test_the_email_is_sent_once(self):
        make_handyman('kevin', 'kevin@example.com')
        run_daily(), run_daily()
        self.assertEqual([(m.to, m.subject[:20]) for m in mail.outbox], [(['kevin@example.com'], 'Subscription invoice')])

    def test_a_mail_problem_is_logged_and_the_invoice_stays(self):
        for name in ('kevin', 'marc'):
            make_handyman(name, f'{name}@example.com')
        with patch('payments.subscriptions.send_mail', side_effect=OSError('mail server down')), \
                self.assertLogs('payments', 'ERROR') as logs:
            text = run()                         # no error code: the invoices are there and the bell shows them
        self.assertIn('invoices issued: 2, messages sent: 2, not eligible: 0, emails not sent: 2, failed: 0', text)
        self.assertIn('mail server down', logs.output[0])
        self.assertEqual((Invoice.objects.count(), Notification.objects.count()), (2, 2))


SETTINGS = '''
from config.settings import *
DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': %r}}
MAILERS = {'default': {'BACKEND': 'django.core.mail.backends.dummy.EmailBackend'}}
'''
PREPARE = '''
import django; django.setup()
from django.core.management import call_command; call_command('migrate', verbosity=0)
from accounts.models import HandymanProfile, User
for i in range(15):
    user = User.objects.create(username=f'h{i}', role='handyman')
    HandymanProfile.objects.create(user=user, status=HandymanProfile.STATUS_ACTIVE)
'''
COUNT = '''
import django; django.setup()
from payments.models import Invoice; from notifications.models import Notification
print(Invoice.objects.count(), Invoice.objects.values('subscription').distinct().count(), Notification.objects.count())
'''


class TwoRunsAtOnceTests(SimpleTestCase):
    def test_two_runs_at_the_same_moment_make_no_duplicates(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            Path(folder, 'race_settings.py').write_text(SETTINGS % str(Path(folder, 'race.sqlite3')))
            env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'race_settings', 'PYTHONIOENCODING': 'utf-8',
                   'PYTHONPATH': os.pathsep.join([folder, str(settings.BASE_DIR)])}
            options = {'env': env, 'cwd': settings.BASE_DIR, 'text': True}
            subprocess.run([sys.executable, '-c', PREPARE], check=True, **options)
            runs = [subprocess.Popen([sys.executable, 'manage.py', 'run_subscriptions'], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, **options) for _ in range(2)]
            text = [r.communicate(timeout=120)[0] for r in runs]
            self.assertEqual([r.returncode for r in runs], [0, 0], '\n'.join(text))
            count = subprocess.run([sys.executable, '-c', COUNT], check=True, capture_output=True, **options).stdout
            self.assertEqual(count.split(), ['15', '15', '15'], '\n'.join(text))
