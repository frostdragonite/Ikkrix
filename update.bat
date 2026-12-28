@echo off
rem Auto-update: if GitHub has new commits on master, pull them and rebuild the bot.
rem Schedule it once with Task Scheduler (see DEPLOY.md).
cd /d "%~dp0"
git fetch -q origin master || exit /b 1
for /f %%i in ('git rev-parse HEAD') do set OLD=%%i
for /f %%i in ('git rev-parse origin/master') do set NEW=%%i
if "%OLD%"=="%NEW%" exit /b 0
rem Keep this on one line: the pull may replace this file while it is running.
git pull --ff-only origin master && docker compose up -d --build & exit /b
