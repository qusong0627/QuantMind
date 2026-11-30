@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set OUT=trade_test_windows.txt
echo === %date% %time% === > "%OUT%"
where py >nul 2>nul
if %errorlevel%==0 (set PY=py -3) else (set PY=python)

echo ============================================================
echo TDX 200-share hotkey test: F9 buy -^> F11 cancel -^> F10 sell
echo Account must be the SIMULATION account. Price cage may reject
echo F9/F10 in continuous trading; a rejection still proves the key.
echo Press Ctrl+C to abort, or any key to start...
pause >nul

echo. >> "%OUT%"
echo --- STEP 1: open 600000 + F9 buy 200 shares --- >> "%OUT%"
%PY% tdx_keybot.py --open-code 600000 --key F9 --yes --allow-outside-auction >> "%OUT%" 2>&1
type "%OUT%"
echo.
echo Look at TDX: did a 200-share BUY order / fill / rejection appear?
echo Press any key to send F11 (cancel all), or Ctrl+C to stop...
pause >nul

echo. >> "%OUT%"
echo --- STEP 2: F11 cancel all --- >> "%OUT%"
%PY% tdx_keybot.py --key F11 --yes >> "%OUT%" 2>&1
type "%OUT%"
echo.
echo Look at TDX: was the buy order cancelled (or "no orders")?
echo Press any key to send F10 (sell 200 shares), or Ctrl+C to stop...
pause >nul

echo. >> "%OUT%"
echo --- STEP 3: F10 sell 200 shares --- >> "%OUT%"
%PY% tdx_keybot.py --key F10 --name 浦发银行 --yes --allow-outside-auction >> "%OUT%" 2>&1
type "%OUT%"
echo.
echo Look at TDX: did a 200-share SELL order / fill / rejection appear?
echo Test finished. Result: %~dp0trade_test_windows.txt
pause
