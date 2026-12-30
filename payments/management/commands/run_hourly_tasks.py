"""Run every hourly task with one command: requests nobody answered, and customers who wait for a handyman.

    python manage.py run_hourly_tasks

These tasks are also in run_daily_tasks, so nothing is lost where only the daily job is scheduled: the messages then go
out once a day. Both can be scheduled together, because each task ignores work it has done. Add a new hourly task to TASKS.
"""
from .run_daily_tasks import Command as RunTasks

TASKS = [
    ('send_unanswered_reminders', False),
    ('notify_waiting_customers', False),
]


class Command(RunTasks):
    help = 'Run the hourly tasks: unanswered-request reminders, and telling customers that a handyman is available.'
    tasks, name = TASKS, 'hourly'
