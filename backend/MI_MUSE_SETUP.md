# Configuração da MI com Meta Muse

A MI usa o Meta Muse como provedor único: conversa, ferramentas internas e
executor visual de computador. Não há fallback para GPT ou Ollama.

Configure estas variáveis no ambiente do backend (não no frontend e não no PC Windows):

```dotenv
META_MUSE_API_KEY=LLM|SEU_ID|SEU_SEGREDO
META_MUSE_MODEL=muse-spark-1.3
META_MUSE_BASE_URL=https://api.meta.ai/v1
```

A chave deve ser criada no painel oficial da Meta Model API. Nunca commite a chave
neste repositório. Não reutilize `MI_LLM_KEY`, `MI_LLM_KEYS` ou `EMERGENT_LLM_KEY`.

## Publicação e primeiro pareamento

1. Publique esta branch em um ambiente de homologação.
2. Abra a página da MI e baixe o pacote **Agente local MI**.
3. No Windows, extraia o ZIP e execute `setup.bat`; depois `start.bat`.
4. Gere um código de pareamento na MI e informe-o na janela do agente.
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

## Latência e conexão (correções)

- Perguntas simples usam caminho rápido com streaming (SSE), raciocínio
  mínimo, sem pré-carga de contexto e sem ferramentas. Perguntas de dados
  usam raciocínio baixo e ferramentas de leitura em paralelo. O executor
  visual usa raciocínio médio.
- A interface mostra só “Pensando…” enquanto aguarda; os detalhes de
  progresso ficam recolhidos.
- `GET /api/version` informa commit, branch, provedor/modelo da MI e se as
  rotas do agente local estão ativas (sem segredos), para provar o que está
  publicado.
- O pacote do agente baixado pela MI já traz `mi-agent-config.json` com o
  endereço do servidor de onde foi baixado. A variável `MI_BACKEND_URL`, se
  definida no PC, tem precedência sobre o arquivo.
- O agente envia heartbeat a cada 15s em thread própria, tem trava de
  instância única e espera até 300s pela resposta de cada captura. Tarefas
  têm lease (padrão 360s, `MI_LOCAL_AGENT_LEASE_SECONDS`): se o agente cair
  no meio, a tarefa é retomada com nova captura antes de qualquer ação.

## Orquestrador durável e executor híbrido

- Toda tarefa do agente local cria uma **run** no orquestrador
  (`backend/mi_orchestrator.py`): máquina de estados
  (queued/running/waiting_approval/waiting_user/completed/failed/cancelled),
  orçamento de passos/tempo/tokens, checkpoint, steps e eventos
  append-only, aprovações registradas, lease com retomada de run órfã,
  chaves de idempotência por ação, retry com classificação de erro
  (transitório/permanente/ambíguo — ambíguo nunca repete sem verificação),
  cancelamento e detecção de loop.
- A persistência fica atrás de uma interface de store. Hoje roda no Mongo
  existente (`mi_runs`, `mi_run_steps`, `mi_run_events`, `mi_approvals`,
  `mi_run_actions`); a migração para Postgres/Supabase está pronta em
  `backend/migrations/mi_orchestrator_postgres.sql` e não é requisito para
  funcionar. Recomenda-se índice único `(run_id, key)` em `mi_run_actions`.
- Consulta e cancelamento pelo dono/admin:
  `GET /api/mi-local-agent/runs/{run_id}` e
  `POST /api/mi-local-agent/runs/{run_id}/cancel`
  (ou `POST /api/mi-local-agent/tasks/{task_id}/cancel`).
- **Executor híbrido**: agentes novos declaram capacidades no pareamento e
  no heartbeat e negociam o modo híbrido; agentes antigos continuam no
  modo visual (Computer Use). No modo híbrido o modelo recebe observação
  estruturada da página (elementos com referência, texto resumido, tabelas,
  abas) e decide por ferramentas de navegador (`open`, `click`, `type`,
  `select`, `press`, `scroll`, `wait_for`, `extract_table`, `download`,
  `upload`, `tabs`, `screenshot`, `ask_user`, `finish`).
- O backend valida cada ação antes de chegar ao PC: domínio autorizado,
  bloqueio de manuais confidenciais, senha nunca digitada pelo modelo,
  aprovação humana para ações sensíveis (enviar/pagar/confirmar/excluir/
  upload), orçamento de passos (padrão `MI_LOCAL_AGENT_MAX_STEPS`, teto 200
  para tarefas longas) e detecção de loop. Conteúdo de página é dado não
  confiável, nunca instrução.
- Downloads vão para `%LOCALAPPDATA%\Mastermaq\MI\downloads` (máx. 25 MiB);
  uploads só de arquivos colocados pelo usuário em
  `%LOCALAPPDATA%\Mastermaq\MI\uploads` (máx. 10 MiB, tipos permitidos).
- A migração efetiva do estado para Postgres continua pendente (schema
  pronto); o worker separado chegou na fase seguinte, abaixo.

## Navegador em nuvem e novas capacidades

- **Worker separado** (`backend/mi_cloud_worker.py`): consome runs
  `browser_cloud` do orquestrador com lease/heartbeat, retomada de órfãs,
  cancelamento, orçamento e checkpoint; Chromium headless com o mesmo
  protocolo híbrido do agente Windows. Nunca roda dentro do tier web.
  Deploy: `backend/Dockerfile.mi-cloud-worker` +
  `docker-compose.mi-cloud.yml` (≥2GB de RAM, volume de perfis).
- Ativação é opt-in: `MI_CLOUD_BROWSER_ENABLED=true` no backend **e** no
  worker. Variáveis: `MI_CLOUD_PROFILE_DIR`, `MI_CLOUD_WORK_DIR`,
  `MI_CLOUD_MAX_CONCURRENT` (padrão 2), `MI_CLOUD_SESSION_TIMEOUT`
  (padrão 1800s), além de `MONGO_URL`, `DB_NAME`, `META_MUSE_API_KEY`.
- **Escolha de executor**: integração/API > nuvem > PC local > usuário.
  Tarefa mira `auto` (padrão), `cloud` ou `local`; com o PC desligado,
  `auto` cai para a nuvem quando ela está ativa.
- **Sessão logada em nuvem é opt-in por usuário** (decisão do Felipe ainda
  aberta; padrão seguro = não guardar). Sem opt-in, cada run usa perfil
  efêmero apagado ao final. Com opt-in, o perfil persiste isolado por
  usuário. Endpoints: `GET/PUT /api/mi/cloud-profile` e
  `DELETE /api/mi/cloud-profile/session` (encerrar sessões e apagar perfil).
- Login/MFA/CAPTCHA pausam em `waiting_user` com instruções; nada é
  contornado. Credenciais nunca passam pelo modelo e não são armazenadas:
  o cofre é só interface documentada (`mi_cloud.CredentialVault`), sem
  implementação — senha em claro nunca é gravada.
- Downloads da nuvem viram **artefatos** do dono
  (`GET /api/mi/artifacts`, `GET /api/mi/artifacts/{id}/download`);
  uploads só de artefatos autorizados na tarefa, com limites de tamanho.
- **Ferramentas por grupo** (`backend/mi_capabilities.py`), carregadas por
  intenção para o prompt inicial continuar enxuto: `mastermaq`, `web`
  (busca nativa da Responses API com fontes citadas + leitura de URL/PDF
  com bloqueio de rede interna), `arquivos` (criar/ler/editar CSV, XLSX,
  DOCX, PDF como artefatos), `codigo` (sandbox Python **desligado por
  padrão**; ligue com `MI_CODE_SANDBOX_ENABLED=true` apenas em servidor
  isolado — processo separado, sem rede, sem segredos, timeout e limites),
  `memoria` (fatos por usuário/empresa, recusa segredos, só o relevante
  entra no contexto), `agendamento` (recorrências `daily 08:00`,
  `every 2h`, `weekly mon 08:00`, cron; disparam runs sem duplicar por
  janela e avisam no chat) e `navegador` (propõe tarefa com alvo
  auto/cloud/local, ainda com cartão de confirmação).
- Pesquisa em paralelo (`pesquisar_em_paralelo`) roda consultas web
  independentes ao mesmo tempo; subagentes completos com ferramentas
  próprias ficam para uma fase posterior.
- Status: `GET /api/mi/capabilities`. Agendamentos também por
  `GET/POST /api/mi/schedules` e `DELETE /api/mi/schedules/{id}`.
