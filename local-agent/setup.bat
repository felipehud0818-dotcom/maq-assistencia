@echo off
setlocal EnableExtensions
rem Instalacao POR USUARIO, sem administrador: tudo vai para
rem %LOCALAPPDATA%\Mastermaq\MI\app (perfil do usuario logado).
rem Nao execute como administrador: nesse caso o perfil e o do admin,
rem o agente fica invisivel para o seu usuario e o WhatsApp nunca abre.
net session >nul 2>&1
if not errorlevel 1 (
  echo [ERRO] Este instalador nao deve ser executado como administrador.
  echo Feche esta janela e clique duas vezes em setup.bat normalmente,
  echo sem "Executar como administrador". A instalacao e no seu perfil
  echo e nao precisa de permissao especial.
  pause
  exit /b 1
)
set "SRC=%~dp0"
set "APP=%LOCALAPPDATA%\Mastermaq\MI\app"
set "LOG=%LOCALAPPDATA%\Mastermaq\MI\install.log"
if not exist "%LOCALAPPDATA%\Mastermaq\MI" mkdir "%LOCALAPPDATA%\Mastermaq\MI"
if not exist "%APP%" mkdir "%APP%"
echo Instalando o agente MI em "%APP%" > "%LOG%"

rem Desbloqueia arquivos vindos do ZIP (marca da internet) e copia.
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem -LiteralPath '%SRC%' -Recurse -File | Unblock-File -ErrorAction SilentlyContinue" >> "%LOG%" 2>&1
for %%F in (mi_local_agent.py mi_agent_update.py requirements.txt start.bat login.bat README.md mi-agent-config.json) do (
  if exist "%SRC%%%F" copy /Y "%SRC%%%F" "%APP%\%%F" >> "%LOG%" 2>&1
)
if not exist "%APP%\mi_local_agent.py" goto :falha_copia

cd /d "%APP%"
py -3.11 -m venv .venv >> "%LOG%" 2>&1
if errorlevel 1 py -3 -m venv .venv >> "%LOG%" 2>&1
if not exist ".venv\Scripts\python.exe" goto :falha_python

set "PLAYWRIGHT_BROWSERS_PATH=%LOCALAPPDATA%\Mastermaq\MI\browsers"
".venv\Scripts\python.exe" -m pip install --upgrade pip >> "%LOG%" 2>&1
if errorlevel 1 goto :falha_pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt >> "%LOG%" 2>&1
if errorlevel 1 goto :falha_pip
".venv\Scripts\python.exe" -m playwright install chromium >> "%LOG%" 2>&1
if errorlevel 1 goto :falha_chromium

rem Inicializacao automatica no logon, tarefa do usuario atual, sem admin.
schtasks /Create /SC ONLOGON /RL LIMITED /TN "Mastermaq MI Agent" /TR "\"%APP%\.venv\Scripts\pythonw.exe\" \"%APP%\mi_local_agent.py\"" /F >> "%LOG%" 2>&1
if errorlevel 1 goto :falha_tarefa

start "" "%APP%\.venv\Scripts\pythonw.exe" "%APP%\mi_local_agent.py"
echo.
echo Instalacao concluida em "%APP%".
echo O agente foi iniciado e iniciara sozinho no login do Windows.
echo Se for a primeira vez, o pareamento sera solicitado em uma janela.
echo Log da instalacao: "%LOG%"
pause
exit /b 0

:falha_copia
echo [ERRO] Etapa: copiar arquivos para "%APP%".
echo Verifique se o antivirus nao bloqueou a pasta. Detalhes em "%LOG%".
pause
exit /b 1
:falha_python
echo [ERRO] Etapa: criar ambiente Python em "%APP%\.venv".
echo Instale o Python 3.11+ marcando "Add python.exe to PATH" e tente de novo.
echo Detalhes em "%LOG%".
pause
exit /b 1
:falha_pip
echo [ERRO] Etapa: instalar dependencias do agente.
echo Verifique a internet e o antivirus. Detalhes em "%LOG%".
pause
exit /b 1
:falha_chromium
echo [ERRO] Etapa: baixar o Chromium em "%PLAYWRIGHT_BROWSERS_PATH%".
echo Verifique a internet e o antivirus. Detalhes em "%LOG%".
pause
exit /b 1
:falha_tarefa
echo [ERRO] Etapa: criar a tarefa de inicializacao automatica.
echo O agente foi instalado, mas nao iniciara sozinho no logon.
echo Detalhes em "%LOG%".
pause
exit /b 1
