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

## Settings that decide the daily jobs (config/settings.py)

These are open decisions in the specification, so each is a plain setting and nothing is guessed:

| Setting | What it does | Default |
| --- | --- | --- |
| `QUOTATION_VALID_DAYS` | days a sent quotation stays valid | not set: no automatic expiry |
| `QUOTATION_REQUIRE_HOURS` | hold a quotation that has no estimated hours | `False` (the form always asks) |
| `QUOTATION_MIN_HOURLY_RATE`, `QUOTATION_MAX_HOURLY_RATE` | labour per hour must be in this range, else held | not set: no check |

To try it by hand: `python manage.py run_daily_tasks`.
