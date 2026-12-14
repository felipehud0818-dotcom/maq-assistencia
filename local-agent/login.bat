@echo off
setlocal
set "PROFILE=%LOCALAPPDATA%\Mastermaq\MI\ChromeProfile"
set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" (
  echo Google Chrome nao encontrado. Instale o Chrome ou use o agente com Chromium.
  pause
  exit /b 1
)
echo Feche o agente MI antes de abrir esta janela.
start "" "%CHROME%" --user-data-dir="%PROFILE%" --no-first-run
