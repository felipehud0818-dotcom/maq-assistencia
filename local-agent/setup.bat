@echo off
setlocal
cd /d "%~dp0"
py -3.11 -m venv .venv
if errorlevel 1 py -3 -m venv .venv
if not exist ".venv\Scripts\python.exe" (
  echo Nao foi possivel criar o ambiente Python. Instale Python 3.11+.
  pause
  exit /b 1
)
call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip
if errorlevel 1 (
  echo Falha ao preparar o Python.
  pause
  exit /b 1
)
pip install -r requirements.txt
if errorlevel 1 (
  echo Falha ao instalar as dependencias do agente.
  pause
  exit /b 1
)
python -m playwright install chromium
if errorlevel 1 (
  echo Falha ao instalar o Chromium do Playwright.
  pause
  exit /b 1
)
set "PYTHONW=%~dp0.venv\Scripts\pythonw.exe"
set "AGENT=%~dp0mi_local_agent.py"
schtasks /Create /SC ONLOGON /TN "Mastermaq MI Agent" /TR "\"%PYTHONW%\" \"%AGENT%\" " /F
if errorlevel 1 (
  echo Nao foi possivel configurar a inicializacao automatica.
  pause
  exit /b 1
)
start "" "%PYTHONW%" "%AGENT%"
echo.
echo Instalacao concluida. O agente foi iniciado e iniciara automaticamente no login do Windows.
echo O pareamento inicial sera solicitado em uma janela visual.
