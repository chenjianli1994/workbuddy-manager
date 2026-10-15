@echo off
REM WorkBuddy Manager - double-click to stop (Windows).
REM Stops this panel (:7864) and upstream workbuddy2api (:7863).
REM
REM KEEP THIS FILE ASCII-ONLY (see start script for the reason).
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop-panel.ps1"
echo.
pause
