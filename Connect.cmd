@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
title Spiderman Edge - PC
if not exist ".venv\Scripts\python.exe" (
    echo Please prepare the project environment first. See docs/security-feishu-center.md
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -X utf8 -m spiderman.security.lan.connect
if errorlevel 1 pause
