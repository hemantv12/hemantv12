@echo off
setlocal
cd /d "%~dp0"
if not exist .venv (
  echo Creating Python virtual environment...
  python -m venv .venv
  if errorlevel 1 goto :error
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 goto :error
if not exist .env copy .env.example .env >nul
echo.
echo EARNORA is starting at http://127.0.0.1:8000
if not exist data mkdir data
python -m uvicorn earnora.main:app --host 127.0.0.1 --port 8000 --env-file .env
if errorlevel 1 goto :error
goto :eof
:error
echo Setup failed. Check that Python 3.11+ is installed and try again.
pause
