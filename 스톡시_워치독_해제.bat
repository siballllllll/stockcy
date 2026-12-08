@echo off
chcp 65001 >nul
title Stockcy Watchdog Unregister
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0watchdog_register.ps1" -Remove
timeout /t 3 >nul
