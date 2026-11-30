@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set OUT=f12_probe_windows.txt
echo === %date% %time% === > "%OUT%"
where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)

echo --- windows BEFORE F12 --- >> "%OUT%"
%PY% tdx_keybot.py --list --window-class= >> "%OUT%" 2>&1
echo. >> "%OUT%"
echo --- F12 --- >> "%OUT%"
%PY% tdx_keybot.py --key F12 --yes >> "%OUT%" 2>&1
timeout /t 2 >nul
echo. >> "%OUT%"
echo --- windows AFTER F12 --- >> "%OUT%"
%PY% tdx_keybot.py --list --window-class= >> "%OUT%" 2>&1
type "%OUT%"
echo.
echo F12 probe finished (no F11, no F9/F10). Result: %~dp0f12_probe_windows.txt
pause
