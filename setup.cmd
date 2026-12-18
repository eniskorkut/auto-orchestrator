@echo off
rem Windows launcher for the Auto-Orchestrator setup wizard (double-click or run from cmd).
rem Runs setup.ps1 with ExecutionPolicy Bypass for this one process only; no system setting changes.
rem Usage: setup.cmd [--dry-run] [--yes] [--root "C:\path\to\project"]
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
exit /b %ERRORLEVEL%
