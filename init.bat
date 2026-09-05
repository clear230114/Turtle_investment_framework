@echo off
REM ============================================================
REM  init.bat - Turtle Investment Framework setup (Windows)
REM  Usage:  init.bat              first run / normal run
REM          init.bat --force-install   reinstall dependencies
REM ============================================================
setlocal EnableDelayedExpansion
chcp 65001 >nul 2>&1

set "PROJECT_ROOT=%~dp0"
if "%PROJECT_ROOT:~-1%"=="\" set "PROJECT_ROOT=%PROJECT_ROOT:~0,-1%"
cd /d "%PROJECT_ROOT%"

echo === Turtle Investment Framework - Environment Setup ===
echo Project root: %PROJECT_ROOT%
echo.

REM ---- 1. Locate Python 3.10+ -------------------------------
echo [1/5] Setting up Python environment...
set "PYTHON_SYS="
for %%C in (py python python3) do (
    if not defined PYTHON_SYS (
        where %%C >nul 2>&1
        if !errorlevel! equ 0 (
            %%C -c "import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)" >nul 2>&1
            if !errorlevel! equ 0 set "PYTHON_SYS=%%C"
        )
    )
)
if not defined PYTHON_SYS (
    echo   ERROR: No Python ^>= 3.10 found on PATH.
    echo   Install from https://www.python.org/downloads/windows/
    echo   and tick "Add python.exe to PATH" during setup.
    exit /b 1
)

set "VENV_DIR=%PROJECT_ROOT%\.venv"
set "PYTHON_BIN=%VENV_DIR%\Scripts\python.exe"
set "VENV_JUST_CREATED=0"
if not exist "%PYTHON_BIN%" (
    echo   Creating venv at %VENV_DIR% ...
    %PYTHON_SYS% -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo   ERROR: venv creation failed.
        exit /b 1
    )
    set "VENV_JUST_CREATED=1"
)
for /f "delims=" %%V in ('"%PYTHON_BIN%" --version') do echo   Python: %%V
echo   Using: %PYTHON_BIN%

REM ---- 2. Dependencies --------------------------------------
echo [2/5] Installing Python dependencies...
if "%VENV_JUST_CREATED%"=="1" goto :do_install
if /i "%~1"=="--force-install" goto :do_install
echo   Skipped (venv exists). Use "init.bat --force-install" to reinstall.
goto :after_install
:do_install
"%PYTHON_BIN%" -m pip install -q --upgrade pip
"%PYTHON_BIN%" -m pip install -q -r requirements.txt
if errorlevel 1 (
    echo   ERROR: pip install failed. Check your network / proxy settings.
    exit /b 1
)
echo   Dependencies installed.
:after_install

REM ---- 3. API key -------------------------------------------
echo [3/5] Checking HiThink/fuyao API key...
if exist "%PROJECT_ROOT%\.env" (
    echo   Found .env ^(read by scripts/config.py at runtime^)
) else (
    echo   NOTE: no .env file. Create one with:  copy .env.sample .env
)
"%PYTHON_BIN%" -c "import sys; sys.path.insert(0,'scripts'); from config import get_api_key, get_risk_free_rate; k=get_api_key(); print('  HITHINK_FINANCE_API_KEY: set (%%d chars)'%%len(k)); r,c=get_risk_free_rate(); print('  FUYAO_RISK_FREE_RATE: %%.4f%%%% (%%s)'%%(r,'configured' if c else 'PROJECT DEFAULT - an assumption, not data'))" 2>nul
if errorlevel 1 (
    echo   WARNING: HITHINK_FINANCE_API_KEY not set.
    echo   Option 1: copy .env.sample .env   then edit .env
    echo   Option 2: set HITHINK_FINANCE_API_KEY=your_key
    echo   Apply at https://fuyao.aicubes.cn/ . Live-API checks will be skipped.
)

REM ---- 4. Output dir ----------------------------------------
echo [4/5] Ensuring output directory...
if not exist "%PROJECT_ROOT%\output" mkdir "%PROJECT_ROOT%\output"

REM ---- 5. Tests ---------------------------------------------
echo [5/5] Running verification tests (offline, mocked)...
"%PYTHON_BIN%" -m pytest tests/ -x -q --tb=short

echo.
echo === Setup complete ===
echo Next: .venv\Scripts\python scripts\fuyao_selfcheck.py --code 600519.SH
echo Then: .venv\Scripts\python scripts\tushare_collector.py --code 600887.SH --output output\data_pack_market.md
endlocal
