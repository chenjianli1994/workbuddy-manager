@echo off
REM WorkBuddy Manager - double-click to start (Windows).
REM Starts upstream workbuddy2api (:7863) + this panel (:7864), then opens the browser.
REM
REM KEEP THIS FILE ASCII-ONLY: cmd.exe parses batch files using the system ANSI
REM codepage (936/GBK on Chinese Windows), so UTF-8 comments get mangled and the
REM mangled fragments are executed as commands.
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-panel.ps1"
echo.
pause
