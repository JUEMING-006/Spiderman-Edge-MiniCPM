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
    echo Please install the optional camera dependencies with:
    echo .venv\Scripts\python.exe -m pip install -r requirements-camera.txt
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m spiderman.app.camera_debug
if errorlevel 1 pause
