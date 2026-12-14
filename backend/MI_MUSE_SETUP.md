# Configuração da MI com Meta Muse

A MI continua usando GPT para conversa, planejamento e ferramentas internas.
O Meta Muse é usado somente no executor visual de computador.

Configure estas variáveis no ambiente do backend (não no frontend e não no PC Windows):

```dotenv
META_MUSE_API_KEY=LLM|SEU_ID|SEU_SEGREDO
META_MUSE_MODEL=muse-spark-1.3
META_MUSE_BASE_URL=https://api.meta.ai/v1
```

A chave deve ser criada no painel oficial da Meta Model API. Nunca commite a chave
neste repositório. Não reutilize `MI_LLM_KEY`, `MI_LLM_KEYS` ou
`EMERGENT_LLM_KEY`: a rotação GPT da MI permanece independente.

## Publicação e primeiro pareamento

1. Publique esta branch em um ambiente de homologação.
2. Abra a página da MI e baixe o pacote **Agente local MI**.
3. No Windows, extraia o ZIP e execute `setup.bat`; depois `start.bat`.
4. Gere um código de pareamento na MI e informe-o no terminal do agente.
5. Confirme que o painel mostra o computador como conectado.
6. Faça primeiro uma tarefa de leitura em um domínio de homologação autorizado.

## Arquitetura e limites

- Backend guarda a chave Meta e chama `POST /v1/responses` com o computer tool nativo.
- Agente Windows faz polling HTTPS de saída; não abre porta e não instala extensão.
- Token do dispositivo é guardado no Gerenciador de Credenciais do Windows.
- Screenshots só são enviados quando a URL pertence a um domínio autorizado.
- Caminhos de manuais técnicos são bloqueados no backend e no agente.
- Safety checks da Meta exigem decisão do administrador na MI.
- A extensão MI Edge antiga permanece no backend como contingência, mas deixa de ser
  oferecida na interface desta branch.

## Limitações antes de produção

A integração ainda exige teste real com uma chave Meta habilitada, Windows 10/11,
Chrome/Chromium e os domínios autorizados. Verifique as ações e o resultado visual
em homologação antes de liberar operações reais no Telecontrol ou Financeiro.
