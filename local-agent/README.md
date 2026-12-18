# MI Local Agent para Windows

O agente fica em segundo plano, com ícone na bandeja do Windows. Não é necessário manter a aba do Mastermaq aberta.

## Instalação única

1. Baixe e extraia o pacote pela seção **Agente local MI** na tela da MI.
2. Execute `setup.bat` uma única vez.
3. O instalador configura a inicialização automática no login do Windows e inicia o agente.
4. Se ainda não houver pareamento, uma janela solicitará o código gerado na tela da MI. Esse passo é feito apenas uma vez por computador.
5. O ícone **Mastermaq MI** aparecerá perto do relógio do Windows.

Depois disso, não é necessário executar `start.bat` novamente. O agente reconecta automaticamente após quedas de rede e volta a iniciar no próximo login do Windows.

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

## Controle

- Ícone na bandeja: mostra que o agente está ativo.
- Menu **Encerrar agente**: encerra a execução até o próximo login do Windows.
- Para remover a inicialização automática: execute `schtasks /Delete /TN "Mastermaq MI Agent" /F` no Prompt de Comando.
- Para revogar o dispositivo, use a opção **Revogar** no painel MI.

Windows 10/11, internet, Python 3.11+ para a instalação inicial e Chrome ou Chromium.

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
