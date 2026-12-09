@echo off
cd /d "%~dp0"
if exist "LibSeat.exe" (
  start "" "LibSeat.exe"
  exit /b 0
)
py -I server.py
if errorlevel 1 pause
