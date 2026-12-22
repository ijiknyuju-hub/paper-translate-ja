@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
if %errorlevel% neq 0 (
    echo.
    echo [ERROR] Setup failed with exit code %errorlevel%.
    exit /b %errorlevel%
)
