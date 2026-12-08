@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=18080"

set "PYTHON=.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=python-runtime\python.exe"

if not exist "%PYTHON%" (
  echo Python runtime not found. Create .venv or use the installed package.
  pause
  exit /b 1
)

echo Starting Prisma centralized multi-user service on port %PORT% ...
echo The initial admin password is printed once on first start.
echo Press Ctrl+C to stop.
echo.

"%PYTHON%" -m api.server --host 0.0.0.0 --port %PORT% --multiuser

echo.
echo Service stopped.
pause
