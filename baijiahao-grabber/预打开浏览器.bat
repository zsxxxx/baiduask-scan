@echo off
setlocal

REM Launch Chrome with CDP port 9222 so the grabber can take over existing tabs
REM WITHOUT closing/restarting the browser. Login state is kept in User Data.
REM NOTE: this script closes currently open Chrome first (one-time setup).

set "CHROME_EXE=C:\Users\Administrator\AppData\Local\Google\Chrome\Bin\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
set "USER_DATA=%LOCALAPPDATA%\Google\Chrome\User Data"
set "GRAB_URL=https://zhidao.baidu.com/pages/consult/index/grabbing-orders?role=consultor&"
set "CDP_PORT=9222"
set "STATUS_FILE=%TEMP%\bjh_cdp_status.txt"

echo.
echo [1/3] Closing existing Chrome (login state is kept)...
taskkill /IM "Google Chrome.exe" /T /F >nul 2>&1
taskkill /IM "chrome.exe" /T /F >nul 2>&1
timeout /t 3 /nobreak >nul

echo [2/3] Starting Chrome with debug port %CDP_PORT%...
start "" "%CHROME_EXE%" --user-data-dir="%USER_DATA%" --remote-debugging-port=%CDP_PORT% --start-maximized --force-device-scale-factor=1 --disable-session-crashed-bubble --no-first-run --no-default-browser-check --autoplay-policy=no-user-gesture-required "%GRAB_URL%"

echo [3/3] Waiting for debug port...
:wait
timeout /t 1 /nobreak >nul
powershell -NoProfile -NonInteractive -Command "try { (Invoke-WebRequest -Uri 'http://127.0.0.1:%CDP_PORT%/json/version' -TimeoutSec 1 -UseBasicParsing).StatusCode } catch { 0 }" > "%STATUS_FILE%" 2>nul
findstr /x "200" "%STATUS_FILE%" >nul
if errorlevel 1 goto wait

echo.
echo DONE. Chrome is open on the grab page with debug port %CDP_PORT%.
echo Make sure the page is logged in, then run the grabber.
echo The grabber will take over this browser and will NOT close it.
echo.
timeout /t 5
endlocal
