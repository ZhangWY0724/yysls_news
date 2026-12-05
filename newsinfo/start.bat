@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto RUN

echo [First Run] Creating virtualenv .venv ...
python -m venv .venv
if errorlevel 1 goto VENV_ERR

echo [First Run] Installing dependencies ...
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto PIP_ERR

:RUN
.venv\Scripts\python.exe run.py
pause
exit /b 0

:VENV_ERR
echo [Error] Failed to create .venv. Please install Python 3.10+ and add to PATH.
pause
exit /b 1

:PIP_ERR
echo [Error] pip install failed. Please check network and retry.
pause
exit /b 1
