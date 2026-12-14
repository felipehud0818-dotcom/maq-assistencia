@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Execute setup.bat primeiro.
  pause
  exit /b 1
)
call ".venv\Scripts\activate.bat"
if not defined MI_BACKEND_URL set MI_BACKEND_URL=https://mastermaq-system.online
python mi_local_agent.py
pause
