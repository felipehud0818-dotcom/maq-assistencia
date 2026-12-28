@echo off
setlocal
set "APP=%LOCALAPPDATA%\Mastermaq\MI\app"
if not exist "%APP%\.venv\Scripts\pythonw.exe" (
  echo Agente nao instalado neste usuario. Execute setup.bat uma unica vez,
  echo sem "Executar como administrador".
  pause
  exit /b 1
)
start "" "%APP%\.venv\Scripts\pythonw.exe" "%APP%\mi_local_agent.py"
