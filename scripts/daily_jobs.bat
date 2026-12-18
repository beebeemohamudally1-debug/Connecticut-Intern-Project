@echo off
rem The daily jobs, for Windows Task Scheduler. It works from any folder. Setup: docs/DAILY_JOBS.md
rem To add a job, add its command name to JOBS, for example:
rem   set JOBS=run_subscriptions send_overdue_reminders confirm_completed_jobs archive_tickets
setlocal
set JOBS=run_subscriptions

cd /d "%~dp0.." || exit /b 1
if not defined PYTHON set "PYTHON=.venv\Scripts\python.exe"
if not exist logs mkdir logs
set FAILED=0
for %%J in (%JOBS%) do call :run %%J
exit /b %FAILED%

:run
echo === %DATE% %TIME% %1>> "logs\daily_jobs.log"
"%PYTHON%" manage.py %1 >> "logs\daily_jobs.log" 2>&1
if errorlevel 1 (
  echo --- %1 FAILED>> "logs\daily_jobs.log"
  set FAILED=1
) else (
  echo --- %1 finished>> "logs\daily_jobs.log"
)
goto :eof
