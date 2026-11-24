@echo off
REM WorkBuddy Manager - restart the panel (frontend + backend, :7864) AND every
REM upstream instance (default :7863, wx :7873, plus any group added later).
REM
REM Use this after editing .env or any group's config.json: "one-click start"
REM only starts what is NOT running (it skips instances whose /healthz already
REM answers), so a config change never takes effect until the process is
REM actually restarted.
REM
REM Order: the panel is stopped first, then each upstream; upstreams are started
REM again first and the panel last, so the page opens against a ready pool.
REM
REM Optional args are passed through, e.g.:
REM   -Only wx         panel + the wx group only (also: wechat, wx)
REM   -Only default    panel + the default group only
REM   -SkipUpstream    panel only (frontend + backend)
REM   -SkipPanel       upstream instances only
REM   -DryRun          show the plan, touch nothing
REM
REM KEEP THIS FILE ASCII-ONLY: cmd.exe parses batch files with the system ANSI
REM codepage (936/GBK on Chinese Windows) until "chcp 65001" runs, so UTF-8 text
REM above that line would be mangled.
chcp 65001 >nul
cd /d "%~dp0"

echo Restarting panel + upstream instances ...
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0restart-services.ps1" %*
set RC=%ERRORLEVEL%
echo.
if not "%RC%"=="0" echo Some services failed. Check data\manager.err.log and each group's data\server.err.log.
pause
exit /b %RC%
