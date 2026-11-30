@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 selftest_windows.py
) else (
  python selftest_windows.py
)
echo.
echo Self-test finished. Result: %~dp0selftest_windows.txt
pause
