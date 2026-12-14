# MI Local Agent para Windows

Este agente permite que a MI controle uma janela Chrome dedicada, sem extensão.
A chave Meta Muse fica exclusivamente no backend. O token do dispositivo é guardado
no Gerenciador de Credenciais do Windows.

## Instalação

1. Baixe e extraia o ZIP pela seção **Agente local MI** na tela da MI.
2. Execute `setup.bat` uma vez.
3. Se precisar entrar nos sites, feche o agente e execute `login.bat`; faça login no perfil dedicado e feche o Chrome.
4. Execute `start.bat`.
5. Na MI, clique em **Gerar código de pareamento** e informe o código no terminal.
6. Mantenha o agente aberto enquanto quiser executar tarefas.

O Chrome será aberto com perfil separado em `%LOCALAPPDATA%\Mastermaq\MI\ChromeProfile`.
Faça login manualmente nos sites de trabalho nesse perfil. Não use o perfil pessoal.

## Segurança

- Conexões somente de saída HTTPS; nenhuma porta é aberta no Windows.
- Token guardado no Gerenciador de Credenciais do Windows.
- Só são aceitos domínios incluídos na tarefa autorizada.
- Páginas de manuais técnicos são bloqueadas antes do envio de screenshots à Meta.
- CAPTCHA, MFA ou domínio não autorizado interrompem a execução e devolvem o motivo à MI; verificações de segurança da Meta exigem aprovação no painel.
- O agente não executa shell, scripts ou downloads solicitados pelo modelo.
- Para desligar, feche a janela. Para revogar, remova o dispositivo na MI.

Windows 10/11, internet e Python 3.11+.
