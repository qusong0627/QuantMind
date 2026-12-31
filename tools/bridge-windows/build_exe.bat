@echo off
title TDXBridge - Build EXE
echo ============================================
echo  TDX Trading Bridge - Build EXE Package
echo  (Source code will be compiled to binary)
echo ============================================
echo.

cd /d "%~dp0"

set PY=python
where python >nul 2>nul || set PY=py
echo [1/4] Checking Python: %PY%
%PY% --version
if errorlevel 1 (
    echo [ERROR] Python not found. Please install Python 3.9+
    pause
    exit /b 1
)

set "PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple/"
set "PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn"
echo [2/4] Installing PyInstaller (Tsinghua PyPI mirror)...
%PY% -m pip install --quiet pyinstaller -i %PIP_INDEX_URL% --trusted-host %PIP_TRUSTED_HOST%
if errorlevel 1 (
    echo [ERROR] PyInstaller install failed
    pause
    exit /b 1
)

echo [2.5/4] Installing runtime deps (aiohttp/pyyaml)...
%PY% -m pip install --quiet -r requirements.txt -i %PIP_INDEX_URL% --trusted-host %PIP_TRUSTED_HOST%

echo [3/4] Building EXE (onefile, windowed)...
%PY% -m PyInstaller ^
    --onefile ^
    --windowed ^
    --name "TDXBridge" ^
    --add-data "src\static\ui.html;static" ^
    --hidden-import aiohttp ^
    --hidden-import yaml ^
    --collect-all aiohttp ^
    --noconfirm ^
    --clean ^
    main.py

if errorlevel 1 (
    echo [ERROR] Build failed
    pause
    exit /b 1
)

echo [4/4] Build complete!
echo.
echo ============================================
echo  EXE generated: dist\TDXBridge.exe
echo  Double-click to run, auto-opens web console
echo  Source compiled to binary, no source leak
echo ============================================
pause
