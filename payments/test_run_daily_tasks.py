from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from payments.management.commands import run_daily_tasks as runner


class DailyRunnerTests(TestCase):
    def run_with(self, fail=(), known=None):
        calls = []

        def fake(name, *args, **kwargs):
            calls.append(name)
            if name in fail:
                raise RuntimeError(f'{name} broke')

        names = {n for n, _ in runner.TASKS} if known is None else known
        out, err = StringIO(), StringIO()
        with mock.patch.object(runner, 'call_command', side_effect=fake), \
                mock.patch.object(runner, 'get_commands', return_value={n: 'x' for n in names}):
            try:
                call_command('run_daily_tasks', stdout=out, stderr=err)
                error = None
            except CommandError as e:
                error = e
        return calls, error, out.getvalue(), err.getvalue()

    def test_every_task_runs_in_order(self):
        calls, error, *_ = self.run_with()
        self.assertIsNone(error)
        self.assertEqual(calls, [n for n, _ in runner.TASKS])

    def test_work_reminders_and_quotation_expiry_are_in_the_list(self):
        names = [n for n, _ in runner.TASKS]
        for expected in ('send_work_reminders', 'send_overdue_reminders', 'run_subscriptions',
                         'confirm_completed_jobs', 'expire_quotations', 'archive_tickets'):
            self.assertIn(expected, names)

    def test_one_failing_task_does_not_stop_the_rest(self):
        for broken in [n for n, _ in runner.TASKS]:
            calls, error, _, err = self.run_with(fail={broken})
            self.assertEqual(calls, [n for n, _ in runner.TASKS], broken)       # all were still attempted
            self.assertIsNotNone(error, broken)
            self.assertIn(broken, str(error))
            self.assertIn(f'{broken} failed', err)

    def test_several_failures_are_all_named(self):
        calls, error, *_ = self.run_with(fail={'run_subscriptions', 'archive_tickets'})
        self.assertEqual(len(calls), len(runner.TASKS))
        self.assertIn('run_subscriptions', str(error))
        self.assertIn('archive_tickets', str(error))
        self.assertNotIn('send_work_reminders', str(error))

    def test_optional_task_missing_is_skipped_not_a_failure(self):
        known = {n for n, _ in runner.TASKS} - {'expire_quotations'}
        calls, error, out, _ = self.run_with(known=known)
        self.assertIsNone(error)
        self.assertNotIn('expire_quotations', calls)
        self.assertIn('expire_quotations is not installed here, skipped', out)

    def test_required_task_is_never_skipped(self):
        calls, error, *_ = self.run_with(known=set())
        self.assertIsNone(error)
        self.assertIn('send_work_reminders', calls)

    def test_real_run_twice_is_harmless(self):
        call_command('run_daily_tasks', stdout=StringIO(), stderr=StringIO())
        call_command('run_daily_tasks', stdout=StringIO(), stderr=StringIO())
