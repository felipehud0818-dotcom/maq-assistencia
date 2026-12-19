<#
.SYNOPSIS
  Gera o instalador Windows do MI Local Agent (setup único, segundo plano).

.DESCRIPTION
  1. Cria .venv-build e instala requirements-build.txt (PyInstaller).
  2. Empacota mi_local_agent.py (+ mi_agent_update.py) como mi-agent.exe
     onefile/windowed (sem terminal) em dist\.
  3. Copia dist\mi-agent-<versão>.exe e gera dist\update-manifest.json
     (SHA-256) para o auto-update, se -UpdateBaseUrl for informado.
  4. Se o Inno Setup 6 estiver instalado, compila installer\mi-agent.iss
     -> dist\mi-agent-setup-<versão>.exe (autostart no logon, bandeja,
     desinstalador). Sem Inno, gera dist\mi-agent-portable.zip como
     fallback documentado e avisa (use -RequireInno para falhar).

  Rode no Windows 10/11 x64 com Python 3.11+:
    powershell -ExecutionPolicy Bypass -File .\build_installer.ps1 `
      -BackendUrl https://mastermaq-system.online `
      -UpdateBaseUrl https://mastermaq-system.online/downloads/mi-agent

  O agente usa o Google Chrome instalado (perfil separado). Para embutir o
  Chromium do Playwright no .exe (bem maior), use -BundleChromium.
#>
[CmdletBinding()]
param(
    [string]$BackendUrl = "https://mastermaq-system.online",
    [string]$UpdateBaseUrl = "",
    [string]$Python = "py",
    [switch]$BundleChromium,
    [switch]$RequireInno,
    [string]$SignThumbprint = ""
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Invoke-Step([string]$Name, [scriptblock]$Body) {
    Write-Host "`n== $Name ==" -ForegroundColor Cyan
    & $Body
    if ($LASTEXITCODE -ne 0) { throw "Passo falhou: $Name (exit $LASTEXITCODE)" }
}

# Versão é a fonte única em mi_local_agent.py (AGENT_VERSION).
$agentSource = Get-Content -Raw "mi_local_agent.py"
if ($agentSource -notmatch 'AGENT_VERSION\s*=\s*"([^"]+)"') {
    throw "AGENT_VERSION não encontrado em mi_local_agent.py"
}
$Version = $Matches[1]
Write-Host "MI Local Agent v$Version"

# --- Ambiente de build ------------------------------------------------------
# $Python pode ser o launcher "py" (padrão) ou o caminho de um python.exe.
if (-not (Test-Path ".venv-build\Scripts\python.exe")) {
    if ($Python -eq "py") {
        & py -3.11 -m venv .venv-build
        if (-not (Test-Path ".venv-build\Scripts\python.exe")) {
            Invoke-Step "Criando .venv-build (python padrão)" {
                & py -3 -m venv .venv-build
            }
        }
    } else {
        Invoke-Step "Criando .venv-build" { & $Python -m venv .venv-build }
    }
}
$BuildPython = ".venv-build\Scripts\python.exe"
Invoke-Step "Atualizando pip" { & $BuildPython -m pip install --upgrade pip }
Invoke-Step "Instalando dependências de build" {
    & $BuildPython -m pip install -r requirements-build.txt
}

New-Item -ItemType Directory -Force dist, build | Out-Null
& $BuildPython -m pip freeze | Out-File -Encoding utf8 "dist\build-versions.txt"

# --- Chromium embutido (opcional) -------------------------------------------
$extraArgs = @()
if ($BundleChromium) {
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $PSScriptRoot "ms-playwright"
    Invoke-Step "Baixando Chromium do Playwright" {
        & $BuildPython -m playwright install chromium
    }
    $extraArgs += @("--add-data", "ms-playwright;ms-playwright")
}

# --- PyInstaller: onefile, windowed (sem terminal) --------------------------
$pyInstallerArgs = @(
    "--noconfirm", "--clean",
    "--onefile", "--windowed",
    "--name", "mi-agent",
    "--distpath", "dist", "--workpath", "build", "--specpath", "build",
    "--collect-all", "playwright",
    "--collect-all", "keyring",
    "--hidden-import", "mi_agent_update",
    "--hidden-import", "pystray._win32",
    "--hidden-import", "keyring.backends.Windows"
) + $extraArgs + @("mi_local_agent.py")

Invoke-Step "PyInstaller (mi-agent.exe)" {
    & $BuildPython -m PyInstaller @pyInstallerArgs
}
if (-not (Test-Path "dist\mi-agent.exe")) { throw "dist\mi-agent.exe não foi gerado" }

# Assinatura opcional (recomendado para evitar alerta do SmartScreen).
if ($SignThumbprint) {
    $signtool = Get-Command signtool.exe -ErrorAction SilentlyContinue
    if (-not $signtool) { throw "signtool.exe não encontrado (instale o Windows SDK)" }
    Invoke-Step "Assinando mi-agent.exe" {
        & signtool.exe sign /sha1 $SignThumbprint /fd SHA256 `
            /tr http://timestamp.digicert.com /td SHA256 "dist\mi-agent.exe"
    }
} else {
    Write-Warning "Executável sem assinatura digital: o SmartScreen pode alertar na primeira instalação."
}

# --- Artefato versionado + manifesto de auto-update -------------------------
$versionedExe = "dist\mi-agent-$Version.exe"
Copy-Item "dist\mi-agent.exe" $versionedExe -Force
$sha256 = (Get-FileHash $versionedExe -Algorithm SHA256).Hash.ToLower()
Write-Host "SHA-256 ($versionedExe): $sha256"
if ($UpdateBaseUrl) {
    $manifest = [ordered]@{
        version = $Version
        url     = "$($UpdateBaseUrl.TrimEnd('/'))/mi-agent-$Version.exe"
        sha256  = $sha256
        notes   = "MI Local Agent $Version"
    }
    $manifest | ConvertTo-Json | Out-File -Encoding utf8 "dist\update-manifest.json"
    Write-Host "Manifesto: dist\update-manifest.json"
    Write-Host "Publique o .exe versionado e sirva o manifesto em /api/mi-local-agent/update-manifest.json (ou aponte MI_AGENT_UPDATE_MANIFEST_URL para ele)."
}

# --- Inno Setup (setup único) ou fallback portátil ---------------------------
$isccCandidates = @(
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
)
$iscc = $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) {
    $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($cmd) { $iscc = $cmd.Source }
}

if ($iscc) {
    Invoke-Step "Inno Setup (mi-agent-setup-$Version.exe)" {
        & $iscc "/DVersion=$Version" "/DBackendUrl=$BackendUrl" "installer\mi-agent.iss"
    }
    if ($SignThumbprint) {
        Invoke-Step "Assinando instalador" {
            & signtool.exe sign /sha1 $SignThumbprint /fd SHA256 `
                /tr http://timestamp.digicert.com /td SHA256 `
                "dist\mi-agent-setup-$Version.exe"
        }
    }
    Write-Host "`nInstalador pronto: dist\mi-agent-setup-$Version.exe" -ForegroundColor Green
} else {
    $message = "Inno Setup 6 não encontrado. Instale de https://jrsoftware.org/isinfo.php e rode de novo para gerar o setup único."
    if ($RequireInno) { throw $message }
    Write-Warning $message
    # Fallback documentado: zip portátil com o .exe + config + login/README.
    # Sem autostart/desinstalador automáticos; o usuário roda mi-agent.exe
    # uma vez e cria a tarefa de logon manualmente (ver README).
    $portableDir = "build\portable"
    if (Test-Path $portableDir) { Remove-Item $portableDir -Recurse -Force }
    New-Item -ItemType Directory -Force $portableDir | Out-Null
    Copy-Item "dist\mi-agent.exe", "login.bat", "README.md" $portableDir
    @{ backend_url = $BackendUrl } | ConvertTo-Json |
        Out-File -Encoding utf8 "$portableDir\mi-agent-config.json"
    Compress-Archive -Path "$portableDir\*" `
        -DestinationPath "dist\mi-agent-portable-$Version.zip" -Force
    Write-Host "Fallback portátil: dist\mi-agent-portable-$Version.zip" -ForegroundColor Yellow
}
