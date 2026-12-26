@echo off
rem Quark Pan web UI.   quark.bat [run^|fonts^|check^|help]   (default: run)
rem Settings come from the environment: PYTHON, PORT, DOWNLOAD_DIR, ARIA2C.
setlocal
cd /d "%~dp0"
if not defined PYTHON set "PYTHON=python"
if not defined PORT set "PORT=18792"

set "TASK=%~1"
if not defined TASK set "TASK=run"
for %%t in (run fonts check help) do if /i "%TASK%"=="%%t" goto %%t
echo Unknown task "%TASK%".
goto help

:run
"%PYTHON%" server.py
exit /b %errorlevel%

:fonts
echo Downloading IBM Plex into fonts\ ...
"%PYTHON%" -I fonts.py
exit /b %errorlevel%

:check
"%PYTHON%" -m py_compile server.py aria2.py cdn.py integrity.py fonts.py && echo OK
exit /b %errorlevel%

:help
echo Usage: quark.bat [task]
echo   run       start the server on http://127.0.0.1:%PORT% and open it (default)
echo   fonts     optional: download IBM Plex into fonts\ for the page (system fonts otherwise)
echo   check     byte-compile the Python files to catch syntax errors
exit /b 0
