# MI — navegador em nuvem: deploy (frentes 2 e 3)

Tarefa pedida pelo celular e site público executam **no navegador da MI
no servidor** por padrão, sem depender do PC do usuário. O PC local só
entra quando a tarefa precisa da sessão logada dele:

| Caso | Onde executa |
|---|---|
| Celular / site público (padrão) | Navegador da MI (nuvem) |
| WhatsApp Web | Sempre o PC do usuário (QR code + sessão), mesmo com a nuvem ligada |
| Telecontrol sem autorização de sessão em nuvem | PC do usuário |
| Telecontrol com opt-in ativo (Ferramentas → Navegador da MI) | Navegador da MI, perfil guardado |
| Telecontrol forçado nuvem sem opt-in | Nuvem com perfil efêmero; pausa pedindo login/autorização, nada fica guardado |
| Pedido explícito ("no meu PC") | PC do usuário |

O cartão da tarefa e a confirmação dizem onde executa ("executando no
navegador da MI" / "executando no seu PC"). PC offline não bloqueia
tarefa de nuvem. Se o worker estiver desligado/indisponível, a tarefa
**fica enfileirada para a nuvem com aviso na tela do que falta
configurar** e roda sozinha quando o worker subir — nunca falha em
silêncio e nunca cai para o navegador/celular do usuário nem para o PC
sem avisar.

## Arquitetura

- **Backend web** (serviço atual): decide o roteamento
  (`backend/mi_cloud.py`), enfileira a tarefa no Mongo
  (`mi_edge_tasks` + run `browser_cloud` do orquestrador) e mostra
  status/opt-in. Chromium **nunca** roda no tier web.
- **Worker** (`backend/mi_cloud_worker.py`): serviço separado, consome
  as runs `browser_cloud`, dirige o Chromium headless, pausa para
  aprovação/login/MFA/CAPTCHA com checkpoint, registra downloads como
  artefatos e devolve o resultado no chat + push. Publica heartbeat no
  Mongo (`mi_cloud_worker_status`) a cada ~15s e consome os comandos
  de "encerrar sessões/apagar perfil" (`mi_cloud_profile_commands`).
- **Perfil**: sem opt-in, perfil efêmero dentro do diretório de
  trabalho da tarefa, apagado ao final. Com opt-in por usuário, perfil
  persistente em `MI_CLOUD_PROFILE_DIR/<hash-do-email>`, isolado por
  usuário, apagável a qualquer momento pela tela.
- **Senha**: nunca passa pelo modelo. Credencial só pelo cofre
  (`MI_VAULT_KEY`), preenchida dentro do executor após aprovação do
  usuário e conferência de domínio; contas do mesmo domínio (ex.:
  Telecontrol HQ x Hisense) são escolhidas pelo nome e, se ambíguo, a
  MI pergunta.

## Variáveis

### Backend web

| Variável | Valor | Para quê |
|---|---|---|
| `MI_CLOUD_BROWSER_ENABLED` | `true` | Liga o roteamento para a nuvem. Sem ela, tarefa de nuvem enfileira com aviso. |
| `MI_CLOUD_MAX_CONCURRENT` | `2` (padrão) | Só exibição/status no backend; o limite que vale é o do worker. |
| `MI_CLOUD_MAX_QUEUED_PER_USER` | `10` (padrão) | Teto de tarefas de nuvem ativas por usuário (custo/fila). |
| `MI_CLOUD_WORKER_HEARTBEAT_MAX_AGE` | `90` (padrão, segundos) | Idade máxima do heartbeat para considerar o worker online. |
| `MI_VAULT_KEY` | 64 hex ou base64 de 32 bytes | Cofre de credenciais (mesma chave no worker). |
| `MI_MAX_PARALLEL_TASKS` | `3` (padrão) | Tarefas de chat simultâneas por usuário (frente 1). |

### Worker (serviço separado)

| Variável | Valor | Para quê |
|---|---|---|
| `MI_CLOUD_BROWSER_ENABLED` | `true` (obrigatório; sem ela o worker não inicia) | Liga o worker. |
| `MONGO_URL` / `DB_NAME` | mesmos do backend | Fila, heartbeat, perfis (opt-in), artefatos. |
| `META_MUSE_API_KEY` / `META_MUSE_MODEL` | chave do provedor / modelo | Decisões do navegador. Nunca embutir no código/compose — só variável de ambiente do serviço. |
| `MI_VAULT_KEY` | mesma do backend | Preencher login do cofre no executor. |
| `MI_CLOUD_PROFILE_DIR` | `/data/mi-cloud-profiles` (volume persistente) | Perfis de quem autorizou sessão em nuvem. |
| `MI_CLOUD_WORK_DIR` | `/data/mi-cloud-work` (volume) | Trabalho/downloads/perfil efêmero por tarefa. |
| `MI_CLOUD_MAX_CONCURRENT` | `2` (padrão, máx. 8) | Navegadores simultâneos. Cada um consome RAM (~0,5–1 GB); dimensione o serviço (compose usa `mem_limit: 2g`, `cpus: 1.0`). |
| `MI_CLOUD_SESSION_TIMEOUT` | `1800` (padrão, segundos) | Tempo máximo de uma sessão/tarefa em nuvem antes de pausar com checkpoint. |
| `MI_LOGIN_WAIT_SECONDS` | `600` (padrão) | Espera por login/MFA antes de pausar. |

## Passo a passo do que o Felipe precisa ligar no deploy

1. **Backend web**: definir `MI_CLOUD_BROWSER_ENABLED=true` (e
   `MI_VAULT_KEY` se ainda não estiver) e **reiniciar/republicar** o
   backend — variável nova só vale após restart.
2. **Subir o worker como serviço separado** (nunca dentro do web):
   - Docker/compose (raiz do repo):
     `docker compose -f docker-compose.mi-cloud.yml up -d --build`
     com `MONGO_URL`, `DB_NAME`, `META_MUSE_API_KEY` (e
     `MI_VAULT_KEY`) no ambiente/`.env` — o compose já monta os
     volumes `mi-cloud-profiles` e `mi-cloud-work` e limita
     memória/CPU. A imagem é `backend/Dockerfile.mi-cloud-worker`
     (Playwright/Chromium já incluídos, healthcheck embutido).
   - Plataforma de deploy (ex.: serviço novo a partir do mesmo repo):
     criar um serviço **worker** (sem porta HTTP) com Dockerfile
     `backend/Dockerfile.mi-cloud-worker`, as variáveis da tabela
     acima, **volume persistente montado em `/data`** (ou nos dois
     diretórios) e pelo menos ~2 GB de RAM. Sem volume, o perfil de
     quem autorizou some a cada restart do serviço (a MI pede login
     de novo; nada quebra, mas a sessão não persiste).
3. **Conferir que subiu** (nesta ordem):
   - `GET /api/version` → `mi_cloud_browser_enabled: true`.
   - Na tela da MI: **Ferramentas → Navegador da MI (nuvem)** →
     "Worker online". Se mostrar "Worker sem sinal", o worker não
     está de pé ou não alcança o mesmo Mongo do backend.
   - `GET /api/mi/cloud-profile` (autenticado) →
     `cloud_enabled: true`, `worker_online: true`,
     `session_opt_in: false` (padrão) e `profile_mode: "ephemeral"`.
   - Teste real: pelo celular, com o PC desligado, pedir uma consulta
     em site público; o cartão deve dizer "executando no navegador
     da MI" e o resultado chegar no chat/push.
4. **Sessão Telecontrol em nuvem (opcional, por usuário)**: na tela da
   MI, Ferramentas → Navegador da MI → **Autorizar sessão em nuvem**.
   A partir daí o Telecontrol roda na nuvem com perfil guardado;
   **Encerrar sessões e apagar perfil** apaga o perfil (mantém a
   autorização) e **Revogar autorização** desliga o opt-in e apaga o
   perfil. Sem autorização, nada muda: Telecontrol segue no PC e
   tarefa de nuvem usa perfil temporário apagado ao final.

## Limites e custo

- Concorrência: `MI_CLOUD_MAX_CONCURRENT` navegadores ao mesmo tempo
  no worker (padrão 2); acima disso as tarefas esperam na fila com
  status visível. Subir a concorrência exige mais RAM/CPU no serviço.
- Fila por usuário: `MI_CLOUD_MAX_QUEUED_PER_USER` (padrão 10) tarefas
  de nuvem ativas; ao atingir, a MI avisa em vez de enfileirar sem fim.
- Tempo: `MI_CLOUD_SESSION_TIMEOUT` por tarefa (pausa com checkpoint,
  continua de onde parou) e orçamento de passos por tarefa.
- Custo de modelo: cada passo do navegador é uma chamada ao provedor;
  tarefas longas custam proporcionalmente aos passos. Não há teto
  mensal embutido — se quiser, definir limite de custo é decisão
  pendente do Felipe.
- O worker roda 24h como serviço; o custo fixo é o do serviço
  (RAM/CPU) + volume dos perfis.

## Problemas comuns

- **"Navegador da MI desligado no servidor"**: falta
  `MI_CLOUD_BROWSER_ENABLED=true` no backend **ou** o backend não foi
  reiniciado depois de definir.
- **"Worker sem sinal"**: serviço do worker parado, sem
  `MI_CLOUD_BROWSER_ENABLED=true`, ou apontando para outro
  `MONGO_URL`/`DB_NAME` que o backend. Tarefas enfileiradas rodam
  sozinhas quando ele voltar.
- **Telecontrol pede login toda vez na nuvem**: opt-in desligado
  (perfil efêmero, por desenho) ou volume `/data` não persistente.
- **"Apagar perfil solicitado" pendente**: o comando espera o worker;
  conclui quando ele estiver de pé.

> Nada disto foi validado em ambiente real (deploy, Windows/Chrome,
> Telecontrol, WhatsApp) nesta entrega — testes automatizados com
> fakes apenas. A homologação é o teste do passo 3/4 acima.
