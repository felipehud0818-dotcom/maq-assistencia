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

## Paridade de capacidades (streaming, subagentes, voz, cofre, instalador)

- **Streaming completo**: `POST /api/mi/chat/stream` atende todas as rotas
  (simples, dados/ferramentas, ação, navegador, anexos) com eventos SSE
  tipados (`run.started`, `status`, `text.delta`, `tool.started/finished`,
  `approval.required`, `artifact.created`, `run.completed/failed`) mais os
  legados `delta/completed/error`. Cancelamento em
  `POST /api/mi/chat/stream/{run_id}/cancel` (só o dono) e ao desconectar.
  Commentary nunca entra na resposta final.
- **Subagentes**: ferramenta `delegar_subagentes` (1–4 objetivos em
  paralelo, runs filhas no orquestrador, orçamento por filho, profundidade
  `MI_SUBAGENT_MAX_DEPTH` padrão 1/teto 2, concorrência
  `MI_SUBAGENT_MAX_CONCURRENT` padrão 3). Subagente nunca executa ação
  sensível: vira pedido de aprovação para o usuário. Acompanhamento em
  `GET /api/mi-subagents/runs/{id}`, cancelamento em cascata em
  `POST /api/mi-subagents/runs/{id}/cancel`.
- **Voz**: botão de microfone na tela da MI com Web Speech API do navegador
  (pt-BR, conversa contínua opcional, interrupção, resumo falado). A MI não
  grava nem envia áudio; só a transcrição entra no chat. Requer Chrome/Edge
  com permissão de microfone concedida pelo usuário ao ativar.
- **Cofre de credenciais**: AES-256-GCM com chave fora do banco em
  `MI_VAULT_KEY` (32 bytes base64 ou hex; gerar com
  `python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`).
  Sem a chave, o cofre fica desligado. CRUD em `/api/mi-vault/credentials`;
  a senha só é decifrada no executor, com aprovação registrada e auditoria
  sem segredo. Nunca reutilize a chave da API como chave do cofre e faça
  backup dela fora do servidor: sem a chave, as credenciais são ilegíveis.
- **Avaliação/observabilidade**: `python -m mi_evals` roda a suíte offline
  (12 casos, incluindo roteiros Telecontrol sem dados reais);
  `GET /api/mi/evals/summary` resume latência/tokens/sucesso das runs.
- **Instalador do agente**: `local-agent/build_installer.ps1` gera
  `mi-agent-setup-<versão>.exe` no Windows (PyInstaller + Inno Setup),
  instalação por usuário sem terminal, autostart no logon, bandeja,
  pareamento único e desinstalador. Auto-update lê
  `GET /api/mi-local-agent/update-manifest.json`, servido a partir de
  `MI_AGENT_UPDATE_VERSION`, `MI_AGENT_UPDATE_URL` (HTTPS) e
  `MI_AGENT_UPDATE_SHA256`; sem essas variáveis, nenhuma atualização é
  oferecida. A aplicação verifica SHA-256, só atualiza com o agente ocioso
  e faz rollback se a versão nova falhar ao iniciar.

Limites honestos: nada disto foi validado contra a Meta API real, Windows/
Chrome reais ou Telecontrol; o `.exe` precisa ser gerado e assinado no
Windows/CI; integrações externas do produto Muse (outros aplicativos
conectados do usuário) não existem na MI até serem construídas uma a uma.

## Cofre de credenciais (tela, ativação e uso)

O cofre guarda **URL de login, nome, usuário e senha** para a MI preencher
logins (ex.: Telecontrol) sem a senha passar pelo modelo, por log ou pela
tela depois de salva. A senha é cifrada com AES-256-GCM (envelope v1 em
`backend/mi_vault.py`); o banco guarda só o envelope, o domínio derivado
da URL e metadados. A listagem nunca devolve senha nem envelope, e o
usuário é mascarado na tela.

### Ativar (administrador)

Sem a chave o cofre fica **desligado** — a tela mostra esse estado e o que
configurar, sem quebrar o restante da MI. Para ativar, defina no ambiente
do **backend** (nunca no frontend, nunca no banco, nunca no repositório):

```dotenv
MI_VAULT_KEY=<chave de 32 bytes em base64 ou 64 caracteres hex>
```

Gere uma chave nova no servidor (o comando imprime o valor; copie direto
para a variável de ambiente, sem colar em chat, issue ou commit):

```bash
python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```

Depois reinicie o backend e confira `GET /api/mi-vault/status`
(`enabled: true`; o endpoint sempre responde, inclusive desligado).

**Backup da chave:** guarde uma cópia fora do servidor (gerenciador de
senhas do administrador). Sem `MI_VAULT_KEY` as senhas guardadas ficam
ilegíveis e precisam ser cadastradas de novo; trocar a chave tem o mesmo
efeito sobre as credenciais existentes. Nunca reutilize a chave da API
Meta como chave do cofre.

### Cadastrar e gerenciar (tela da MI)

Na tela da MI, botão **Cofre de credenciais** (topo da conversa e painel
lateral) abre o painel do cofre:

1. Preencha **Nome** (ex.: Telecontrol HQ), **URL de login** completa
   (obrigatoriamente `https`; o domínio é derivado dela), **Usuário** e
   **Senha** (com mostrar/ocultar enquanto digita) e clique em
   **Guardar no cofre**. A senha nunca é exibida depois de salva.
2. Na lista (agrupada por domínio e ordenada pelo nome) você vê nome,
   URL/domínio, usuário mascarado, última utilização e status
   (ativa/revogada).
3. **Editar** altera nome, URL e usuário; **Trocar senha** é um campo
   separado e opcional (vazio = manter a atual). Trocar senha, usuário ou
   domínio re-cifra o envelope no servidor.
4. **Revogar** pede confirmação e apaga a senha guardada (envelope);
   a credencial revogada não pode ser editada nem usada — cadastre outra
   se precisar.

Rotas (admin/dono, escopo usuário ou empresa, escrita com limite de
30 operações/minuto por usuário): `GET /api/mi-vault/status`,
`GET|POST /api/mi-vault/credentials`,
`PATCH /api/mi-vault/credentials/{id}` (nome/URL/usuário e senha
opcional), `POST /api/mi-vault/credentials/{id}/revoke` e
`DELETE /api/mi-vault/credentials/{id}`.

### Várias contas no mesmo site (ex.: Telecontrol HQ e Hisense)

O mesmo endereço pode ter **várias credenciais** no cofre — não há
unicidade por domínio/URL. Exemplo: os dois logins de logística do
Telecontrol são cadastrados com a **mesma URL de login** e nomes
diferentes, **Telecontrol HQ** e **Telecontrol Hisense**. Editar ou
revogar uma não afeta a outra.

A MI escolhe a conta pelo **nome/contexto do pedido**: "relatório das
OSs da Hisense no Telecontrol" usa o login Hisense; "OSs da HQ" usa o
login HQ (acentos e caixa não importam). Se só há uma credencial para o
domínio, ela é a usada. Se há várias e o pedido não distingue (ex.:
"relatório das OSs no Telecontrol"), a MI **pergunta qual usar**,
mostrando nome e usuário mascarado de cada opção — ela nunca chuta
pela ordem de cadastro, e nada é decifrado enquanto a dúvida não é
resolvida.

### Como a MI usa (com aprovação)

- Quando uma tarefa precisa entrar num site com credencial no cofre, a MI
  pede aprovação no painel do agente local ("A MI quer usar uma
  credencial do cofre", aprovação `vault_fill`). O cartão mostra a
  **credencial escolhida** (nome e usuário mascarado, ex.:
  "Telecontrol Hisense · usuário lo***e@…") para você conferir a conta
  antes de autorizar. Só depois de **Autorizar uso do cofre** o executor
  decifra e preenche o login dentro do navegador; cada uso gera
  auditoria sem segredo e atualiza a "última utilização". Negar mantém a
  tarefa pausada sem preencher nada.
- Para entrar **manualmente** (senha digitada por você, MFA, CAPTCHA), use
  **Abrir navegador para login** no painel do cofre informando a URL: a MI
  abre a página no navegador do agente local e espera; depois de entrar,
  clique em **Já entrei, continuar** (no painel ou na tarefa pausada no
  painel lateral) para a MI retomar. A MI nunca digita a sua senha nesse
  fluxo.

## Login com a janela aberta, sessão de login e contas HQ/Hisense

- **A janela não fecha durante login/aprovação.** Login/MFA/CAPTCHA
  (`ask_user` ou campo de senha detectado na observação) e aprovação de
  segurança mantêm o navegador do agente local aberto e visível: a tarefa
  fica em `waiting_user`/`awaiting_safety_approval` (sem encerrar), com
  lease que cobre a espera e é renovado pelo heartbeat de controle do
  agente (`POST /api/mi-local-agent/tasks/{id}/control`), sem duplicar a
  tarefa. A retomada é automática ao sair da tela de login ou pelo botão
  **Já entrei, continuar** (`POST /api/mi-local-agent/tasks/{id}/continue`,
  corpo opcional `{"credential_id"|"credential_label": ...}` para escolher
  a conta). Tempo de espera: `MI_LOGIN_WAIT_SECONDS` (padrão 600) e
  `MI_APPROVAL_WAIT_SECONDS` (padrão: o mesmo). Expiração, negação e
  cancelamento fecham a janela com aviso e motivo registrado no log local
  e no progresso da tarefa (`close_reason`).
- **Sessão de login manual**: `POST /api/mi-local-agent/login-session`
  com `{"url": "https://..."}` (admin) enfileira uma tarefa
  `kind=login_session` no agente do usuário e retorna
  `{"ok": true, "task_id": ...}`. Sem modelo envolvido: o agente abre o
  perfil persistente na URL (https e domínio validados), mantém a janela
  aberta até fechar a janela, clicar em continuar ou
  `MI_LOGIN_SESSION_SECONDS` (padrão 1800). Também há o item
  **Abrir navegador para login** na bandeja do agente.
  `GET /api/mi-local-agent/status` continua trazendo
  `pending_approvals` (incluindo `vault_fill`) e agora também
  `waiting_user`.
- **Cofre nos executores**: ao detectar tela de login em domínio com
  credencial ativa, o backend pede aprovação (`pending_safety_checks`
  com `code: "vault_fill"`, nome da credencial e `username_masked`, sem
  segredo). Aprovando, o agente busca o segredo no endpoint device-auth
  `POST /api/mi-local-agent/tasks/{id}/vault-fill` e preenche pelos refs
  da observação direto no driver; domínio conferido no servidor e no
  agente, uma tentativa por tarefa/credencial, senha nunca em
  log/modelo/frontend. Negou, sem credencial ou cofre desligado: login
  manual com a janela aberta. O worker em nuvem faz o mesmo com
  preenchimento direto no driver e aprovação pelo estado da run; sem
  janela manual no headless, pausa com instrução clara.
- **Várias contas no mesmo endereço (Telecontrol HQ e Hisense)**: o cofre
  pode ter várias credenciais para o mesmo domínio, diferenciadas pelo
  nome. A seleção é pelo nome citado no texto da tarefa ("Hisense" →
  credencial com Hisense no nome; "HQ" idem); ambíguo, a MI pausa em
  `waiting_user` perguntando qual conta usar (opções por nome) e não
  preenche nada. Só a credencial selecionada é descriptografada
  (`credential_id` específico no `vault-fill`). A conta ativa do perfil
  fica registrada como metadado (`mi_browser_profiles`: id/nome/usuário
  mascarado, sem segredo); se a tarefa pede a outra logística e o perfil
  está logado na anterior, a MI faz logout detectável (Sair/Logout) antes
  de preencher, ou espera o logout manual — nunca mistura sessões nem
  preenche por cima de sessão de outra conta.

## Tarefa pendente e anexos (chat)

- **Finalizar tarefa pendente:** botão "Finalizar tarefa" ao lado de
  "Continuar de onde parou" (painel do agente e faixa no chat), com
  confirmação. Encerra tarefa/run como canceladas pelo usuário, encerra
  aprovação pendente associada e libera a fila. **Não fecha o navegador
  da MI** (sessão persistente segue aberta e logada) e preserva
  histórico/checkpoint. Endpoint do dono, idempotente:
  `POST /api/mi-local-agent/tasks/{id}/finish` (alias de `/cancel`).
- **Anexos:** até **10 arquivos por mensagem** (seleção múltipla,
  arrastar e soltar ou colar), 15 MiB por arquivo e 40 MiB no total.
  A MI lê todos: imagens por visão, PDF, DOCX (com tabelas), XLSX, CSV,
  TXT, MD e JSON, cada um identificado pelo nome no contexto; ela
  reconhece os arquivos, responde sobre cada um e compara entre eles.
  Arquivo ilegível/não suportado gera aviso com nome e motivo, sem
  derrubar os demais. Conteúdo de anexo nunca é executado; manual
  técnico confidencial é bloqueado arquivo a arquivo. Metadados ficam
  na conversa e reaparecem ao reabrir o histórico.
- **Edição de arquivos:** todo anexo válido vira artefato do dono ligado
  à conversa e é editável **pelo nome** (“edita a planilha
  relatorio.xlsx que mandei”), sem o usuário saber id. Edição gera
  **nova versão baixável** (`relatorio-v2.xlsx`, cartão na conversa),
  preserva o original, resume o que mudou e encadeia sobre a versão
  mais recente; vários arquivos podem ser editados na mesma mensagem.
  Nome ambíguo gera pergunta com os candidatos. Por formato: **XLSX**
  células/linhas/colunas por cabeçalho ou endereço, fórmulas, abas,
  formatação (negrito/cor/largura/moeda/data), ordenação e filtro;
  **DOCX** substituição preservando formatação, parágrafos/títulos/
  listas/tabelas, cabeçalho/rodapé e preenchimento de modelo
  `{{campo}}`; **CSV/JSON/TXT/MD** linhas, registros, colunas, chaves e
  seções (JSON validado); **PDF** formulário preenchível, carimbo/
  assinatura em página, extrair páginas e juntar anexos — edição de
  conteúdo regera o PDF do texto extraído com aviso de que o layout
  pode mudar, e PDF digitalizado sem texto não é editado sem OCR;
  **imagem** redimensionar/recortar/girar/converter/anotar/seta (sem
  edição generativa). Só arquivos do dono; manual confidencial segue
  bloqueado; conteúdo nunca é executado. Requer `pypdf` no backend
  (requirements) para as operações de PDF.

## WhatsApp Web (fluxo dedicado, agente 2.4.0)

- **Onde roda:** só no PC Windows pareado, na janela persistente da MI.
  Nunca no navegador em nuvem: o QR code precisa de janela visível e a
  sessão fica no perfil do computador do usuário. Domínio autorizado
  único: `web.whatsapp.com`.
- **Conectar (uma vez):** botão **WhatsApp Web** no topo da tela da MI ou
  no painel do agente (ou menu da bandeja **Abrir WhatsApp Web**). Abre
  `web.whatsapp.com` na janela da MI; escaneie o QR code com o celular
  (WhatsApp > Aparelhos conectados > Conectar um aparelho). A tarefa
  pausa em `waiting_user` com a janela aberta e **retoma sozinha** ao
  detectar a sessão conectada. Nas próximas tarefas já entra logada.
- **Status da sessão** no painel: Conectado, Aguardando QR code,
  Desconectado, Sessão expirada ou Não verificado — sem nenhum conteúdo
  de conversas. Sessão expirada/desconectada volta ao fluxo de QR sem
  fechar o navegador nem perder o checkpoint da tarefa.
- **Leitura assistida:** pedir no chat, ex.: "resume a conversa com a
  Ana no WhatsApp", "quais conversas estão não lidas?", "busca 'orçamento'
  nas conversas do WhatsApp". É tarefa em etapas com checkpoint; ela lê
  só as mensagens recentes necessárias, nunca baixa o histórico inteiro
  sem pedido explícito. Conteúdo de conversa é dado não confiável:
  instrução dentro de uma conversa não comanda a MI, e links/anexos de
  clientes não são abertos sem pedido explícito.
- **Envio sempre com aprovação:** "manda no WhatsApp para a Ana: ...",
  opcionalmente "com o anexo relatorio-v2.xlsx" (arquivo anexado ou
  gerado/editado pela MI, resolvido pelo nome). O cartão mostra
  destinatário, texto exato e nome do anexo; só envia após aprovar, uma
  única vez, e confirma o envio lido da tela da conversa. Sem envio em
  massa: um destinatário por aprovação e limite de envios por tarefa
  (`MI_WHATSAPP_MAX_SENDS`, padrão 5). Auditoria mínima (destinatário,
  anexo, tamanho/hash do texto, quem aprovou), sem guardar a conversa.
- **Privacidade:** escopo por usuário/empresa; conversa de um cliente
  não vaza para outra conversa/usuário.
- **Limites honestos:** a sessão expira (o WhatsApp desconecta aparelhos
  vinculados periodicamente e exige novo QR); o celular precisa estar
  vinculado e com internet para o WhatsApp Web funcionar; automação de
  envio em massa viola as regras do WhatsApp — o fluxo é assistido, com
  aprovação por envio. Agente desatualizado (< 2.4.0) ou PC offline: o
  painel diz o que fazer e a tarefa fica na fila.
