@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Please follow the Windows setup in README.md first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -c "import tkinter, PIL.ImageTk" 2>nul
if errorlevel 1 (
    echo Please install requirements-camera.txt in the project virtual environment.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m spiderman.app.desk_window
if errorlevel 1 pause
