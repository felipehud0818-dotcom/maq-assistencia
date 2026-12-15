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
- O agente não executa shell, scripts ou downloads solicitados pelo modelo.

## Controle

- Ícone na bandeja: mostra que o agente está ativo.
- Menu **Encerrar agente**: encerra a execução até o próximo login do Windows.
- Para remover a inicialização automática: execute `schtasks /Delete /TN "Mastermaq MI Agent" /F` no Prompt de Comando.
- Para revogar o dispositivo, use a opção **Revogar** no painel MI.

Windows 10/11, internet, Python 3.11+ para a instalação inicial e Chrome ou Chromium.
