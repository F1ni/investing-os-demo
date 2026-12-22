@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 goto use_python
py -3 -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
if errorlevel 1 goto use_python
py -3 start.py --demo %*
goto done

:use_python
where python >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.12 or later from https://www.python.org/downloads/
    pause
    exit /b 1
)
python start.py --demo %*

:done
if errorlevel 1 (
    echo.
    pause
    exit /b 1
)