@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -m spiderman.app.media_demo
if errorlevel 1 pause
