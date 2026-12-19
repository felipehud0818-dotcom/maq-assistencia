; MI Local Agent — instalador único (Inno Setup 6)
; Gerado por ..\build_installer.ps1, que passa /DVersion e /DBackendUrl.
; Instalação por usuário (sem admin, sem terminal): programa em
; %LOCALAPPDATA%\Mastermaq\MI\app, dados/logs em %LOCALAPPDATA%\Mastermaq\MI,
; autostart no logon via tarefa agendada, ícone na bandeja, desinstalador
; em "Aplicativos instalados". O token fica no Gerenciador de Credenciais
; do Windows e NÃO é apagado na desinstalação (revogue no painel da MI).

#ifndef Version
  #define Version "2.1.0"
#endif
#ifndef BackendUrl
  #define BackendUrl "https://mastermaq-system.online"
#endif

#define AppName "Mastermaq MI Agent"
#define AppExe "mi-agent.exe"
#define TaskName "Mastermaq MI Agent"

[Setup]
AppId={{8F3B2C41-6D2A-4E7B-9C15-4D495F414745}
AppName={#AppName}
AppVersion={#Version}
AppPublisher=Mastermaq
DefaultDirName={localappdata}\Mastermaq\MI\app
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=yes
DisableReadyPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\dist
OutputBaseFilename=mi-agent-setup-{#Version}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
; Se o agente estiver rodando, o Windows pede para fechá-lo antes de
; trocar o .exe (mesmo mutex criado por mi_local_agent.py).
AppMutex=MastermaqMIAgent
CloseApplications=yes
RestartApplications=no
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\{#AppExe}

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Dirs]
Name: "{localappdata}\Mastermaq\MI"
Name: "{localappdata}\Mastermaq\MI\uploads"
Name: "{localappdata}\Mastermaq\MI\downloads"
Name: "{localappdata}\Mastermaq\MI\updates"

[Files]
Source: "..\dist\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\login.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{userprograms}\{#AppName} - logs"; Filename: "{localappdata}\Mastermaq\MI"

[Run]
; Autostart no logon (sem janela): tarefa agendada do usuário atual.
Filename: "{sys}\schtasks.exe"; \
  Parameters: "/Create /SC ONLOGON /TN ""{#TaskName}"" /TR ""\""{app}\{#AppExe}\"""" /F"; \
  Flags: runhidden waituntilterminated; StatusMsg: "Configurando inicialização automática..."
; Inicia o agente agora, em segundo plano (pareamento único na 1ª vez).
Filename: "{app}\{#AppExe}"; Flags: nowait runhidden; \
  Description: "Iniciar o agente MI em segundo plano"

[UninstallRun]
Filename: "{sys}\schtasks.exe"; \
  Parameters: "/Delete /TN ""{#TaskName}"" /F"; \
  Flags: runhidden waituntilterminated; RunOnceId: "RemoveMiAgentTask"

[UninstallDelete]
; Arquivos gerados em runtime na pasta do programa. Logs, perfil Chrome e
; token (Gerenciador de Credenciais) são preservados de propósito.
Type: files; Name: "{app}\mi-agent-config.json"
Type: files; Name: "{app}\mi-agent.prev.exe"
Type: files; Name: "{app}\mi-agent.exe.new"
Type: filesandordirs; Name: "{localappdata}\Mastermaq\MI\updates"

[Code]
procedure WriteConfigIfMissing;
var
  ConfigPath: string;
begin
  ConfigPath := ExpandConstant('{app}\mi-agent-config.json');
  if not FileExists(ConfigPath) then
    SaveStringToFile(ConfigPath,
      '{' + #13#10 +
      '  "backend_url": "{#BackendUrl}"' + #13#10 +
      '}' + #13#10, False);
end;

function ChromeInstalled: Boolean;
begin
  Result :=
    FileExists(ExpandConstant('{pf}\Google\Chrome\Application\chrome.exe')) or
    FileExists(ExpandConstant('{pf32}\Google\Chrome\Application\chrome.exe')) or
    FileExists(ExpandConstant('{localappdata}\Google\Chrome\Application\chrome.exe'));
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  if not ChromeInstalled then
    MsgBox('O Google Chrome não foi encontrado neste computador.' + #13#10 +
      'O agente MI usa o Chrome (perfil separado) para executar tarefas. ' +
      'Instale o Chrome ou use um instalador gerado com -BundleChromium. ' +
      'A instalação vai continuar.', mbInformation, MB_OK);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    WriteConfigIfMissing;
end;
