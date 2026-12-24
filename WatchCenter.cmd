@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -m spiderman.app.center
if errorlevel 1 pause
