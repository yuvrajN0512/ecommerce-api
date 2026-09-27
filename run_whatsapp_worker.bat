@echo off
REM Drains the WhatsApp notification queue so order confirmations send by themselves.
REM
REM Run it directly (a window stays open), or register it with Task Scheduler to
REM start at logon:
REM
REM   schtasks /create /tn "3DEvolution WhatsApp" /tr "\"%~f0\"" /sc onlogon /rl limited
REM
REM It is safe to start before Meta credentials exist: each pass reports that
REM WhatsApp is not configured and leaves the queue untouched.

cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo Could not find .venv\Scripts\python.exe next to this script.
  exit /b 1
)

echo Starting the WhatsApp worker. Close this window to stop it.
".venv\Scripts\python.exe" -u manage.py send_whatsapp --send --watch --interval 60
