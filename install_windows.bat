@echo off
rem Registers remote_power.py (pc mode) to start automatically with Windows
rem and opens its port in Windows Firewall. Asks for administrator rights.
net session >nul 2>&1
if errorlevel 1 (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
cd /d "%~dp0"
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY where python >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python was not found. Install it from https://www.python.org/downloads/
  pause
  exit /b 1
)
%PY% remote_power.py install
pause
