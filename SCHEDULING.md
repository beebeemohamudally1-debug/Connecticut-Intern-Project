# Running the daily jobs

Several payment rules only work if something runs them every day: overdue invoice reminders, handyman subscription
invoices and reminders, "silence counts as confirmation" after a completed job, quotation expiry, and archiving
closed Help Centre tickets. Django does not run them by itself. One command does all of them:

    python manage.py run_daily_tasks

It is safe to run more than once a day: each task skips what it has already done. If one task fails, the others
still run and the command ends with an error naming the failed ones.

## Linux server (cron)

    0 6 * * *  cd /path/to/handyman-app && /path/to/venv/bin/python manage.py run_daily_tasks >> /var/log/handyconnect-daily.log 2>&1

## Windows (Task Scheduler), also fine for the demo machine

    Program:    C:\path\to\handyman-app\venv\Scripts\python.exe
    Arguments:  manage.py run_daily_tasks
    Start in:   C:\path\to\handyman-app
    Trigger:    daily, 06:00

## Hosting services

Use the host's scheduled job (Render cron job, Railway cron, Heroku Scheduler, a GitHub Actions `schedule`, ...)
with the same command.

## Settings that decide the daily jobs

These are open decisions in the specification, so nothing is on until the team decides.

| Where | Setting | What it does | Default |
| --- | --- | --- | --- |
| `config/settings.py` | `QUOTATION_VALID_DAYS` | days a sent quotation stays valid | `None`: no automatic expiry |
| `config/settings.py` | `QUOTATION_REQUIRE_HOURS` | hold a quotation that has no estimated hours | `False` (the form always asks) |
| Admin Settings page, Payments tab | Lowest and highest labour rate per hour | a quotation outside this range is held for the admin | empty: no check |

(`QUOTATION_MIN_HOURLY_RATE` and `QUOTATION_MAX_HOURLY_RATE` in `config/settings.py` are only a fallback while the Settings page is empty.)

To try it by hand: `python manage.py run_daily_tasks`.
