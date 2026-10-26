@echo off
REM WorkBuddy Manager - double-click to start (Windows).
REM Starts upstream workbuddy2api (:7863) + the wx group instance (:7873) + this
REM panel (:7864), then opens the browser.
REM
REM KEEP THIS FILE ASCII-ONLY: cmd.exe parses batch files using the system ANSI
REM codepage (936/GBK on Chinese Windows), so UTF-8 comments get mangled and the
REM mangled fragments are executed as commands.
chcp 65001 >nul
cd /d "%~dp0"

REM Start through the scheduled task when it exists.
REM
REM Why: processes started from a console share that console. Close the terminal,
REM press Ctrl+C in it, or restart whatever ran there (e.g. dsh) and every process
REM attached to it dies with it - that is why the reverse proxy used to go down
REM together with dsh. A task-launched process belongs to Task Scheduler (its
REM parent is taskhostw), with its own session and job: closing a terminal cannot
REM reach it.
schtasks /query /tn wb-services >nul 2>&1
if errorlevel 1 goto direct

echo Starting via scheduled task wb-services ...
schtasks /run /tn wb-services >nul 2>&1
goto wait

:direct
echo Scheduled task not found - starting directly (this window must stay open).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-panel.ps1"
echo.
pause
exit /b

:wait
REM Poll the panel health endpoint. start-panel.ps1 is idempotent, so this is
REM just "wait until it is actually up".
set /a tries=0
:loop
set /a tries+=1
powershell -NoProfile -Command "try { $r = Invoke-WebRequest 'http://127.0.0.1:7864/api/healthz' -UseBasicParsing -TimeoutSec 3; if ($r.StatusCode -eq 200) { exit 0 } } catch { }; exit 1" >nul 2>&1
if not errorlevel 1 goto up
if %tries% geq 30 goto timeout
timeout /t 2 /nobreak >nul
goto loop

:up
echo Panel is up: http://127.0.0.1:7864
start "" "http://127.0.0.1:7864"
timeout /t 2 /nobreak >nul
exit /b

:timeout
echo Panel did not answer within 60s. Check data\manager.err.log for details.
echo.
pause
exit /b 1
