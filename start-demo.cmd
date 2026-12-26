@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "SC_PYTHON="
if defined VIRTUAL_ENV call :probe "%VIRTUAL_ENV%\Scripts\python.exe"
call :probe "%~dp0.venv\Scripts\python.exe"
for /d %%D in ("%LocalAppData%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do call :probe "%%~fD\python.exe"
if not defined SC_PYTHON for /f "delims=" %%P in ('where.exe python.exe 2^>nul') do call :probe "%%~fP"
if not defined SC_PYTHON (
  echo SmartCar needs Python 3.11+ and the gateway dependencies.
  echo Set up .venv as described in QUICKSTART.txt or README.md, then try again.
  if "%~1"=="" pause
  exit /b 1
)
"%SC_PYTHON%" -B -X utf8 "%~dp0examples\demo_host.py" %*
set "SC_RESULT=%ERRORLEVEL%"
if not "%SC_RESULT%"=="0" if "%~1"=="" pause
exit /b %SC_RESULT%

:probe
if defined SC_PYTHON exit /b 0
if not exist "%~1" exit /b 0
if /i "%~dp1"=="%LocalAppData%\Microsoft\WindowsApps\" exit /b 0
"%~1" -B -X utf8 -P -c "import sys, fastapi, uvicorn, websockets, serial, elftools, httpx; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
if not errorlevel 1 set "SC_PYTHON=%~1"
exit /b 0
