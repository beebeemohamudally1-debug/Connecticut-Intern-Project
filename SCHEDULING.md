# Daily tasks

Run once a day (early morning is fine), from the project folder with the virtual environment active:

    python manage.py run_daily_tasks

It runs, in order, and carries on if one fails (it then exits with an error naming the failed ones):

| Task | What it does |
|---|---|
| `send_work_reminders` | Reminds the customer and the handyman before the work date (once per request and date) |
| `send_unanswered_reminders` | Reminds a handyman of a request he has not answered (after `UNANSWERED_REMINDER_HOURS`, default 12), then tells the customer to choose another once `HANDYMAN_RESPONSE_HOURS` (24) have passed. Each message is sent once per offer. Best run every hour (see below) |
| `send_overdue_reminders` | Reminds customers of invoices past their due date |
| `run_deadlines` | A handyman who accepted and sends no quotation: one reminder, then the customer can choose another (Settings, tab Time limits: 2 and 4 days) |
| `run_subscriptions` | Renews plans and sends their reminders |
| `confirm_completed_jobs` | Confirms completed jobs the customer has not confirmed in time |
| `expire_quotations` | Expires quotations the customer did not answer by their validity date (skipped where that command is not installed yet) |
| `archive_tickets` | Archives old help-centre tickets |

Each task is safe to run twice. The Archive pages also move old records on their own (`ARCHIVE_AUTOMATIC`), so
`archive_records` is not in this list.

## Settings

`WORK_REMINDER_DAYS_BEFORE` (default 1) is how many days before the work date the reminder goes out. The spec does not
give a lead time, so change it here once the team decides.

## Run every hour: `run_hourly_tasks`

The reminder (after `UNANSWERED_REMINDER_HOURS`) and the customer's notice (after `HANDYMAN_RESPONSE_HOURS`) are timed
from the moment the request was sent, so schedule this one **every hour** as well as in the daily run:

    python manage.py run_hourly_tasks

With only the daily run, a notice can come up to a day late. Nobody is skipped, though: an offer already past the expiry
still gets its reminder, worded for that case, with the customer's notice. Each message is sent once per offer, so running
it hourly and daily together sends nothing twice.

## Scheduling it

- Windows: Task Scheduler, a daily trigger, action `C:\path\to\venv\Scripts\python.exe` with arguments `manage.py run_daily_tasks` and "Start in" set to the project folder. Add a second task repeating every hour with arguments `manage.py run_hourly_tasks`.
- Linux: `0 6 * * * cd /path/to/project && venv/bin/python manage.py run_daily_tasks`
  and, every hour: `0 * * * * cd /path/to/project && venv/bin/python manage.py run_hourly_tasks`
