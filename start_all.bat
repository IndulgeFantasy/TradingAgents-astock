@echo off
setlocal

REM TradingAgents-Astock launcher
REM Start: Chrome + playwright_service + tradingagents-web
REM Stop: Ctrl+C or close window, all services auto-killed

set "ProjectRoot=E:\PycharmProject\TradingAgents-astock"
set "ChromeExe=C:\Program Files\Google\Chrome\Application\chrome.exe"
set "ChromeProfile=E:\ChromeAutomationProfile"
set "CondaActivate=E:\Anaconda\Scripts\activate.bat"
set "PwEnv=worktrade2"
set "MainEnv=worktrade"
set "LogsDir=%ProjectRoot%\logs"
if not exist "%LogsDir%" mkdir "%LogsDir%"

REM --- [1/3] Chrome CDP ---
echo [1/3] Starting Chrome (CDP :9222)
if not exist "%ChromeProfile%" mkdir "%ChromeProfile%"
del /f /q "%ChromeProfile%\SingletonLock" 2>nul
del /f /q "%ChromeProfile%\SingletonCookie" 2>nul
del /f /q "%ChromeProfile%\SingletonSocket" 2>nul
start "" "%ChromeExe%" --remote-debugging-port=9222 --user-data-dir="%ChromeProfile%" --no-first-run --no-default-browser-check
echo     Chrome started

REM --- [2/3] playwright_service ---
echo [2/3] Starting playwright_service (port :8765)
start "playwright_service" cmd /c "call "%CondaActivate%" %PwEnv% && cd /d "%ProjectRoot%" && python playwright_service\server.py --port 8765 >> "%LogsDir%\playwright_service_console.log" 2>&1"
echo     playwright_service started (log: %LogsDir%\playwright_service.log)

REM --- [3/3] tradingagents-web ---
echo [3/3] Starting tradingagents-web
start "tradingagents-web" cmd /c "call "%CondaActivate%" %MainEnv% && cd /d "%ProjectRoot%" && tradingagents-web >> "%LogsDir%\tradingagents_web_console.log" 2>&1"
echo     tradingagents-web started (log: %LogsDir%\tradingagents_web.log)

echo.
echo Waiting for services to become healthy...
set "HealthOk=1"
call :wait_http "Chrome CDP" "http://127.0.0.1:9222/json/version" 20
if errorlevel 1 set "HealthOk=0"
call :wait_http "Playwright Service" "http://127.0.0.1:8765/api/health" 40
if errorlevel 1 set "HealthOk=0"
call :wait_http "Web UI" "http://127.0.0.1:8501" 40
if errorlevel 1 set "HealthOk=0"

echo.
if "%HealthOk%"=="1" (
  echo All services healthy.
) else (
  echo [WARN] One or more services failed their health check. See logs in %LogsDir%
)
echo All services started:
echo   Chrome CDP        : http://127.0.0.1:9222
echo   Playwright Service: http://127.0.0.1:8765/api/health
echo   Web UI            : http://localhost:8501
echo.
echo Logs:
echo   playwright_service : %LogsDir%\playwright_service.log
echo   tradingagents-web  : %LogsDir%\tradingagents_web.log
echo   analysis workers   : %LogsDir%\tradingagents_web_worker.log
echo   console output     : %LogsDir%\*_console.log
echo.
echo Close this window to stop all services.
echo ----------------------------------------------------

REM Keep alive - wait until user closes window
pause >nul
exit /b 0

:wait_http
set "Name=%~1"
set "Url=%~2"
set "Tries=%~3"
powershell -NoProfile -Command "for($i=0;$i -lt %Tries%;$i++){ try { $r=Invoke-WebRequest -UseBasicParsing -Uri '%Url%' -TimeoutSec 2; if($r.StatusCode -ge 200 -and $r.StatusCode -lt 500){ exit 0 } } catch {}; Start-Sleep -Milliseconds 1000 }; exit 1"
if errorlevel 1 (
  echo     [FAIL] %Name% health check failed: %Url%
  exit /b 1
)
echo     [OK] %Name%: %Url%
exit /b 0
