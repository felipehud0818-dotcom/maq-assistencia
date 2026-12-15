@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Execute setup.bat uma unica vez primeiro.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "%~dp0mi_local_agent.py"
