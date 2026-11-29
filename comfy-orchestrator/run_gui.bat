@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"

rem Prefer the same interpreter as the documented "python -m" launch.
set "PY_CMD=python"
%PY_CMD% -c "import sys, tkinter; sys.exit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
if not errorlevel 1 goto launch
set "PY_CMD=py -3"
%PY_CMD% -c "import sys, tkinter; sys.exit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
if errorlevel 1 goto failed

:launch
%PY_CMD% -m comfy_orchestrator.launcher %*
set "RESULT=%ERRORLEVEL%"
if "%RESULT%"=="0" exit /b 0
if not "%~1"=="" exit /b %RESULT%
echo.
echo GUI launcher failed. See the messages above.
pause
exit /b %RESULT%

:failed
echo.
echo Python 3.11+ with tkinter was not found.
pause
exit /b 1
