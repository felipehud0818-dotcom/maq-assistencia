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
pip install -r requirements.txt
python -m playwright install chromium
if errorlevel 1 (
  echo Falha ao instalar o Chromium do Playwright.
  pause
  exit /b 1
)
echo Instalacao concluida. Execute start.bat.
pause
