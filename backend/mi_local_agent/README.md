# MI Local Agent (Windows)

Este diretório documenta o agente local independente da extensão MI Edge.

## Objetivo

Executar ações de Computer Use no Chrome do computador autorizado, sem extensão.
O agente inicia conexões HTTPS de saída para o backend; não abre portas públicas.

## Regras obrigatórias

- A chave META_MUSE_API_KEY permanece somente no backend.
- O agente recebe apenas tarefas atribuídas ao dispositivo pareado e escopadas.
- O agente não recebe tokens de sessão do Mastermaq nem credenciais de terceiros.
- O perfil de navegador deve ser dedicado à MI; não reutilizar o perfil pessoal do usuário.
- Capturas de tela não devem ser gravadas em disco por padrão. Memória temporária e limpeza após envio.
- Não capturar telas de manuais técnicos confidenciais nem encaminhar seu conteúdo ao Muse.
- Pausar quando houver captcha, MFA, login, mudança inesperada de domínio ou dúvida.
- Não executar chamadas de shell, scripts arbitrários, downloads ou execução de arquivos.
- Ações destrutivas, financeiras, envio de mensagens e fechamento de OS exigem aprovação do backend.
- Validar o resultado na interface após cada gravação; nunca considerar o clique no botão Salvar como prova.
- Suportar pausa, cancelamento e retomada pelo operador.

## Próxima etapa

Implementar o serviço Windows em Python com Playwright, pareamento por código de uso único,
credencial de dispositivo rotacionável e polling autenticado de tarefas. A API de tarefas
deve ser criada no backend antes de habilitar a execução no cliente.
