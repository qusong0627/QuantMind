@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set OUT=realtest_windows.txt
echo === %date% %time% === > "%OUT%"
echo WARNING: send F12 (open trade UI), then F11 (cancel all).
echo This does NOT send F9/F10. Confirm the TDX account is the simulation account
echo and there are NO pending orders before continuing.
echo.
echo Press Ctrl+C to abort, or any key to continue...
pause >nul

where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)

echo --- F12 --- >> "%OUT%"
%PY% tdx_keybot.py --key F12 --yes >> "%OUT%" 2>&1
type "%OUT%"
echo.
echo Check the TDX window: did the trade interface open?
echo Press any key to send F11 (cancel all), or Ctrl+C to stop here...
pause >nul

echo --- F11 --- >> "%OUT%"
%PY% tdx_keybot.py --key F11 --yes >> "%OUT%" 2>&1
type "%OUT%"
echo.
echo Real-key test finished. Result: %~dp0realtest_windows.txt
pause
