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
if not errorlevel 1 goto run

REM Task missing: register it (windows\services-task.ps1 register) instead of
REM falling back to a console-attached run. register is idempotent and always
REM rewrites the action through wscript + run-hidden.vbs, so it also repairs a
REM task whose action was edited to call powershell.exe directly - that variant
REM flashes a console window on every trigger.
echo Scheduled task wb-services is missing - registering it ...
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0windows\services-task.ps1" register
schtasks /query /tn wb-services >nul 2>&1
if errorlevel 1 goto direct

:run
echo Starting via scheduled task wb-services ...
schtasks /run /tn wb-services >nul 2>&1
goto wait

:direct
echo Could not register the scheduled task - starting directly instead.
echo WARNING: the panel now lives in THIS console; closing this window or
echo          restarting dsh will take it down with it.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-panel.ps1"
echo.
pause
exit /b

:wait
REM Wait for the panel inside ONE powershell (not one per retry: each spawn is a
REM console program, and spawning 30 of them looks like a flicker storm).
powershell -NoProfile -Command "$u='http://127.0.0.1:7864/api/healthz'; for($i=0;$i -lt 40;$i++){ try { if((Invoke-WebRequest $u -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200){ exit 0 } } catch { }; Start-Sleep -Seconds 2 }; exit 1"
if not errorlevel 1 goto up
goto timeout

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
