@echo off
rem UniSlicer printers -> the lab dashboard (read only). Serves http://127.0.0.1:8787/printers
rem The dashboard account's password is set once with:  setx DASH_PASSWORD "..."   (never written in this file)
cd /d "%~dp0"
if "%DASH_PASSWORD%"=="" (
  echo DASH_PASSWORD is not set. Run once:  setx DASH_PASSWORD "the dashboard password"  then open a new window.
  pause
  exit /b 1
)
:again
python feed.py
echo feed stopped - starting again in 30 seconds
timeout /t 30 /nobreak >nul
goto again
