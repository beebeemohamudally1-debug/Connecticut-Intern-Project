# Daily jobs

One command has to run once a day: `run_daily_tasks`. A second one, `run_hourly_tasks`, should run every hour (see below). It runs every daily task in turn, and one task that fails does not
stop the others:

| Task | What it does |
|---|---|
| `send_work_reminders` | Reminds the customer and the handyman before the work date |
| `send_overdue_reminders` | Reminds customers of invoices past their due date |
| `send_unanswered_reminders` | Reminds a handyman of a request he has not answered, then gives it back to the customer |
| `notify_waiting_customers` | Tells customers who asked for it that a handyman can take their request now |
| `run_deadlines` | Reminds a handyman who accepted a request and sent no quotation, then gives it to somebody else (Settings, tab Time limits) |
| `run_subscriptions` | Sends handymen their subscription invoices and the reminders before and after the paid period ends |
| `confirm_completed_jobs` | Confirms completed jobs the customer did not answer in time |
| `expire_quotations` | Closes quotations past their validity, where that work is installed |
| `archive_tickets` | Archives closed Help Centre tickets |

It is safe to run more than once a day: nothing is sent or invoiced twice. If a day is missed, the next run catches up.
A new daily task is added to the list in `payments/management/commands/run_daily_tasks.py`, not to the scripts.

**When:** 06:00 in Mauritius, which is **02:00 UTC**. Mauritius has no summer time, so this never changes.
Most servers use UTC. Check yours before you type the hour.


## Every hour: `run_hourly_tasks`

It runs `send_unanswered_reminders` and `notify_waiting_customers`, so people hear within the hour instead of the next
morning. Both are also in the daily command: without the hourly job nothing is lost, it only goes out once a day.

Linux (`crontab -e`, with your own path):

```
0 * * * * cd /home/handyconnect/Connecticut-Intern-Project && .venv/bin/python manage.py run_hourly_tasks >> logs/hourly_jobs.log 2>&1
```

Windows (PowerShell, with your own path):

```powershell
schtasks /Create /TN "HandyConnect hourly jobs" /SC HOURLY /TR "cmd /c cd /d C:\Users\Khoss\Connecticut-Intern-Project && .venv\Scripts\python.exe manage.py run_hourly_tasks"
```


## The scripts

`scripts/daily_jobs.sh` (Linux) and `scripts/daily_jobs.bat` (Windows) go to the project folder themselves, use the
virtual environment in `.venv`, write to `logs/daily_jobs.log`, and end with an error code when a job failed.
A virtual environment in another place: set `PYTHON` to its Python program first.

Try it by hand from another folder before you schedule it. To see what the subscription task would do without changing anything:

```
python manage.py run_subscriptions --dry-run
```

## Linux server (cron)

1. Run `crontab -e` as the user that runs the website.
2. Add this line, with your own path. The hour is in the server's time zone; 2 is right for UTC:

   ```
   0 2 * * * /home/handyconnect/Connecticut-Intern-Project/scripts/daily_jobs.sh
   ```

3. Run `crontab -l` to check that the line is there.

## Windows (Task Scheduler)

Run this once in PowerShell, with your own path:

```powershell
schtasks /Create /TN "HandyConnect daily jobs" /SC DAILY /ST 06:00 /TR "C:\Users\Khoss\Connecticut-Intern-Project\scripts\daily_jobs.bat"
```

Run it now to test it, and see its last result (0 means it worked):

```powershell
schtasks /Run /TN "HandyConnect daily jobs"
schtasks /Query /TN "HandyConnect daily jobs" /V /FO LIST
```

Remove it: `schtasks /Delete /TN "HandyConnect daily jobs"`

The computer has to be on at 06:00, and you have to be signed in. For the live website, schedule it on the server.
Put the path between extra quotes (`\"C:\My folder\...\"`) if it contains a space.

## A hosting service

The host is not chosen yet. Most have a page called Scheduled Tasks, Cron Jobs or Scheduler. Fill in:

- **Command:** the full path of the Python in your virtual environment, then the full path of `manage.py`, then `run_daily_tasks`
- **Time:** 02:00 if the page uses UTC, 06:00 if it uses Mauritius time
- **Environment:** the job needs the same `.env` or secrets and the same database as the website

## Did it run?

1. Open `logs/daily_jobs.log`. Each run starts with `===` and the date, and ends with `finished` or `FAILED`.
2. The last line of the job counts the invoices and messages, for example
   `invoices issued: 2, messages sent: 4, ... failed: 0`.
3. When it says FAILED, the reason is just above. Fix it and run the script again: work that was done is not repeated.
