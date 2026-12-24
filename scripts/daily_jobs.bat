@echo off
rem The daily jobs, for Windows Task Scheduler. It works from any folder. Setup: docs/DAILY_JOBS.md
rem It runs run_daily_tasks, the central daily runner (payments/management/commands/run_daily_tasks.py).
rem A new daily task is added there, not here.
setlocal
set JOBS=run_daily_tasks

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
