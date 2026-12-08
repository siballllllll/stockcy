@echo off
chcp 65001 >nul
title Stockcy Watchdog Register
echo ====================================================
echo   Stockcy Watchdog: auto-restart servers when down
echo   (every 3 min, hidden window, works on battery)
echo ====================================================
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0watchdog_register.ps1"
echo.
echo  * Intentional stop: use the Stop .bat (watchdog pauses).
echo  * Log: watchdog.log
timeout /t 5 >nul
