@echo off
setlocal
cd /d "%~dp0"
set "PYTHONDONTWRITEBYTECODE=1"

set "SYS_PYTHON="
where python >nul 2>&1
if not errorlevel 1 (
    for /f "delims=" %%I in ('where python 2^>nul') do (
        if not defined SYS_PYTHON set "SYS_PYTHON=%%I"
    )
)
if not defined SYS_PYTHON (
    for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do (
        if not defined SYS_PYTHON set "SYS_PYTHON=%%I"
    )
)
if not defined SYS_PYTHON if exist "C:\Program Files\Python312\python.exe" (
    set "SYS_PYTHON=C:\Program Files\Python312\python.exe"
)

set "VENV_DIR=%~dp0.venv"
if not exist "%VENV_DIR%\Scripts\python.exe" (
    if exist "%~dp0venv\Scripts\python.exe" (
        set "VENV_DIR=%~dp0venv"
    )
)

set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"

if not exist "%VENV_PYTHON%" (
    if not defined SYS_PYTHON (
        echo Python 3 was not found. Please install Python 3.12+ and try again.
        goto :fail
    )
    echo Creating virtual environment in "%VENV_DIR%"...
    "%SYS_PYTHON%" -m venv "%VENV_DIR%"
    if errorlevel 1 goto :fail

    echo Installing dependencies from requirements.txt...
    "%VENV_PYTHON%" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 goto :fail
) else (
    "%VENV_PYTHON%" -B -c "import fastapi, uvicorn, websockets, pyngrok, pydantic" >nul 2>&1
    if errorlevel 1 (
        echo Missing packages detected in "%VENV_DIR%". Installing...
        "%VENV_PYTHON%" -m pip install -r "%~dp0requirements.txt"
        if errorlevel 1 goto :fail
    )
)

echo Starting Connected Devices Dashboard Server...
"%VENV_PYTHON%" -B "%~dp0main.py" %*
if errorlevel 1 goto :fail
goto :eof

:fail
echo.
echo Server exited with an error.
pause
exit /b 1
