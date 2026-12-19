# MI Local Agent para Windows

O agente fica em segundo plano, com ícone na bandeja do Windows. Não é necessário manter a aba do Mastermaq aberta.

## Instalação única (setup)

Forma recomendada: execute **`mi-agent-setup-<versão>.exe`** uma única vez.

- Instala por usuário, sem administrador e sem terminal visível, em
  `%LOCALAPPDATA%\Mastermaq\MI\app` (dados e logs em
  `%LOCALAPPDATA%\Mastermaq\MI`).
- Configura a inicialização automática no login do Windows (tarefa
  agendada "Mastermaq MI Agent") e já inicia o agente em segundo plano.
- Se ainda não houver pareamento, uma janela solicitará o código gerado na
  tela da MI. Esse passo é feito apenas uma vez por computador; o token
  fica no Gerenciador de Credenciais do Windows.
- O ícone **Mastermaq MI** aparecerá perto do relógio do Windows.
- Para desinstalar: **Configurações → Aplicativos → Mastermaq MI Agent**.
  A desinstalação remove o programa e a inicialização automática, mas
  preserva logs, o perfil Chrome separado e o token; para revogar o
  computador, use **Revogar** no painel da MI.

Depois disso, não é necessário executar nada novamente. O agente reconecta
automaticamente após quedas de rede e volta a iniciar no próximo login do
Windows. Requer Windows 10/11 x64, internet e Google Chrome (o instalador
avisa se ele não for encontrado).

### Instalação antiga (pacote .zip)

O pacote baixado pela tela da MI continua funcionando: extraia e execute
`setup.bat` uma única vez (requer Python 3.11+). Nesse modo não há
desinstalador nem auto-update do executável — prefira o setup.

## Gerar o instalador (Windows/CI)

Não há `.exe` gerado no Linux; o build é reproduzível no Windows:

```powershell
cd local-agent
powershell -ExecutionPolicy Bypass -File .\build_installer.ps1 `
  -BackendUrl https://mastermaq-system.online `
  -UpdateBaseUrl https://mastermaq-system.online/downloads/mi-agent
```

O script cria `.venv-build`, instala `requirements-build.txt`, empacota o
agente com PyInstaller (`--onefile --windowed`, sem terminal) em
`dist\mi-agent.exe`, gera `dist\mi-agent-<versão>.exe` +
`dist\update-manifest.json` (SHA-256) e, se o
[Inno Setup 6](https://jrsoftware.org/isinfo.php) estiver instalado,
compila `installer\mi-agent.iss` → `dist\mi-agent-setup-<versão>.exe`.
Sem Inno Setup, gera `dist\mi-agent-portable-<versão>.zip` como fallback
(sem autostart/desinstalador automáticos) e avisa; use `-RequireInno` no
CI para falhar nesse caso. Opções: `-BundleChromium` embute o Chromium do
Playwright no `.exe` (bem maior; dispensa o Chrome instalado) e
`-SignThumbprint <thumbprint>` assina executável e instalador (recomendado
para evitar alerta do SmartScreen). As versões exatas do build ficam em
`dist\build-versions.txt`.

## Atualização automática

Com o setup instalado, o agente verifica periodicamente (padrão: a cada
6 h, primeira checagem 2 min após iniciar) um manifesto JSON:

```json
{
  "version": "2.2.0",
  "url": "https://mastermaq-system.online/downloads/mi-agent/mi-agent-2.2.0.exe",
  "sha256": "<sha256 do executável>",
  "notes": "opcional"
}
```

- Manifesto padrão: `<backend>/api/mi-local-agent/update-manifest.json`.
  Para apontar outro: variável `MI_AGENT_UPDATE_MANIFEST_URL` ou
  `update_manifest_url` no `mi-agent-config.json` ao lado do `.exe`.
- Só HTTPS (http apenas em localhost, para desenvolvimento) e o download
  só é usado se o **SHA-256 conferir**; caso contrário é descartado.
- A troca só acontece com o agente ocioso (nunca no meio de uma tarefa):
  o executável novo espera o atual sair, guarda a versão anterior como
  `mi-agent.prev.exe`, troca e relança. Se a versão nova encerrar na
  largada, a anterior é restaurada automaticamente (rollback).
- Modos via `MI_AGENT_AUTO_UPDATE`: `apply` (padrão), `notify` (baixa e
  avisa, não aplica) ou `off`. Intervalo via
  `MI_AGENT_UPDATE_CHECK_HOURS` (1 h a 7 dias).
- Rollback manual: menu da bandeja → **Restaurar versão anterior**
  (quando houver `mi-agent.prev.exe`). Se nem isso abrir, feche o agente,
  renomeie `mi-agent.prev.exe` por cima de `mi-agent.exe` na pasta
  `%LOCALAPPDATA%\Mastermaq\MI\app` e inicie de novo.
- O auto-update não toca no token (Gerenciador de Credenciais), no
  pareamento, no perfil Chrome nem nos logs.

## Login nos sites

O agente usa um perfil Chrome separado em `%LOCALAPPDATA%\Mastermaq\MI\ChromeProfile`. Para autenticar em um site pela primeira vez, feche temporariamente o agente e execute `login.bat`; faça login nesse perfil e feche o Chrome. Não use seu perfil pessoal.

## Segurança e consumo

- Comunicação somente de saída HTTPS; nenhuma porta é aberta no Windows.
- Token do dispositivo guardado no Gerenciador de Credenciais do Windows.
- O agente consulta a fila do backend, mas **não chama o Meta Muse enquanto está ocioso**.
- O Muse só é chamado quando existe uma tarefa visual em execução.
- Só são aceitos domínios incluídos na tarefa autorizada.
- Páginas de manuais técnicos são bloqueadas antes do envio de screenshots à Meta.
- CAPTCHA, MFA e domínios não autorizados interrompem a execução.
- Aprovações de segurança continuam sendo feitas no painel MI.
- O agente não executa shell nem scripts solicitados pelo modelo. Downloads
  só dentro da tarefa autorizada e para a pasta controlada da MI.

## Controle e diagnóstico (bandeja)

Clique com o botão direito no ícone **Mastermaq MI** perto do relógio:

- **Status**: versão e estado atual (conectado, executando tarefa,
  reconectando…).
- **Abrir pasta de logs** / **Abrir arquivo de log**: logs em
  `%LOCALAPPDATA%\Mastermaq\MI\agent.log`.
- **Verificar atualização**: checa o manifesto agora e avisa o resultado.
- **Restaurar versão anterior**: rollback manual, quando disponível.
- **Encerrar agente**: encerra a execução até o próximo login do Windows.
- Para remover só a inicialização automática: execute
  `schtasks /Delete /TN "Mastermaq MI Agent" /F` no Prompt de Comando.
- Para revogar o dispositivo, use a opção **Revogar** no painel MI.

## Conexão e retomada

- O pacote baixado pela tela da MI já vem configurado com o endereço do
  servidor (`mi-agent-config.json`). Para apontar para outro servidor,
  defina a variável de ambiente `MI_BACKEND_URL` no Windows (ela tem
  precedência sobre o arquivo).
- Só uma instância do agente roda por vez; abrir de novo não duplica o agente.
- O agente envia heartbeat a cada 15 segundos, então o painel continua
  mostrando “Conectado” mesmo durante tarefas longas.
- Se o computador reiniciar ou a conexão cair no meio de uma tarefa, ela é
  retomada automaticamente com uma nova captura de tela antes de qualquer
  ação — sem repetir a etapa anterior às cegas.

## Executor híbrido (agente 2.0)

- O agente declara capacidades ao backend e passa a executar tarefas no
  modo híbrido: ele envia uma observação estruturada da página (elementos,
  texto, tabelas e abas) e executa ações estruturadas (abrir, clicar,
  digitar, selecionar, rolar, esperar, extrair tabela, baixar, enviar
  arquivo, trocar de aba, screenshot). O modo visual antigo continua como
  reserva para agentes desatualizados.
- Downloads solicitados pela tarefa são salvos em
  `%LOCALAPPDATA%\Mastermaq\MI\downloads` (máximo 25 MiB).
- Uploads só são possíveis com arquivos que você colocar manualmente em
  `%LOCALAPPDATA%\Mastermaq\MI\uploads` (máximo 10 MiB); a MI não acessa
  outras pastas do computador.
- A MI nunca digita senhas. Login, MFA e CAPTCHA pausam a tarefa e pedem
  sua intervenção. Ações sensíveis (enviar, pagar, confirmar, excluir)
  continuam exigindo aprovação no painel.
- Diálogos do navegador não são confirmados automaticamente; eles são
  registrados e mostrados à MI na próxima observação.
