@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -c "import tkinter, PIL.ImageTk; from spiderman.agent.people import People; People()" 2>nul
if errorlevel 1 (
    echo Run .venv\Scripts\python.exe -m pip install -r requirements-watch.txt first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m spiderman.app.watch_window
if errorlevel 1 pause
