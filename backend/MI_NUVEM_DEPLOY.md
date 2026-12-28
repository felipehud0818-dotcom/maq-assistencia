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
  artefatos e devolve o resultado no chat + push. Heartbeat a cada
  ~15s e comandos de "encerrar sessões/apagar perfil" incluídos.
- **Modelo (cérebro central)**: no modo API o worker **não chama a
  Meta direto nem guarda a chave** — pede ao backend
  (`POST /api/mi/cloud-worker/model`, mesmo token), que chama com a
  chave/modelo dele e devolve a resposta. Motivo provado em
  27/12/2026: mesma chave/modelo/URL no Railway retornava 404
  `model_not_found` (chave restrita ao ambiente do Emergent) enquanto
  o chat funcionava. Apagar `META_MUSE_API_KEY`, `META_MUSE_MODEL` e
  `META_MUSE_BASE_URL` do Railway. Modo direto só com
  `MI_CLOUD_MODEL_DIRECT=true` explícito (ou modo Mongo direto).
- **Como o worker fala com o backend (opção 2, padrão no Railway)**:
  por HTTPS autenticado (`/api/mi/cloud-worker/*`, segredo
  `MI_CLOUD_WORKER_TOKEN` igual nos dois lados), **sem acessar o
  Mongo direto** — o cluster do Emergent bloqueia IPs externos, então
  quem acessa o banco é só o backend. Nenhum dado muda de lugar: o
  banco principal (Supabase) e o estado da MI (Mongo) ficam onde
  estão. O modo Mongo direto continua existindo para deploy com banco
  acessível (sem `MI_CLOUD_BACKEND_URL`/`MI_CLOUD_WORKER_TOKEN`, o
  worker usa `MONGO_URL`/`DB_NAME` como antes).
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
| `MI_VAULT_KEY` | 64 hex ou base64 de 32 bytes | Cofre de credenciais. No modo API fica **só no backend** (ele decifra após aprovação e entrega ao executor). |
| `MI_CLOUD_WORKER_TOKEN` | segredo longo aleatório (ex.: `openssl rand -hex 32`) | Autentica o worker na API interna. Sem ele, os endpoints do worker recusam tudo. Nunca vai para o frontend. |
| `MI_MAX_PARALLEL_TASKS` | `3` (padrão) | Tarefas de chat simultâneas por usuário (frente 1). |

### Worker (serviço separado)

| Variável | Valor | Para quê |
|---|---|---|
| `MI_CLOUD_BROWSER_ENABLED` | `true` (obrigatório; sem ela o worker não inicia) | Liga o worker. |
| `MI_CLOUD_BACKEND_URL` | URL pública do backend (ex.: `https://mastermaq-system.online`) | Modo API (opção 2): fila, heartbeat, checkpoint, aprovações, artefatos, perfil, agendamentos e cofre por HTTPS. |
| `MI_CLOUD_WORKER_TOKEN` | **o mesmo** do backend | Autenticação do worker. Cole direto nos painéis, nunca pelo chat. |
| `MONGO_URL` / `DB_NAME` | — | **Não definir no modo API.** Só no modo Mongo direto (banco acessível ao worker). |
| `META_MUSE_API_KEY` / `META_MUSE_MODEL` / `META_MUSE_BASE_URL` | — | **Não definir no modo API** (proxy pelo backend; apagar do Railway). Só no modo Mongo direto ou com `MI_CLOUD_MODEL_DIRECT=true`. |
| `MI_CLOUD_MODEL_DIRECT` | — | Não definir (padrão: proxy). `true` força chamada direta à Meta com chave no worker. |
| `MI_VAULT_KEY` | — | **Não definir no modo API** (fica só no backend). Só no modo Mongo direto. |
| `MI_CLOUD_PROFILE_DIR` | `/data/mi-cloud-profiles` (volume persistente) | Perfis de quem autorizou sessão em nuvem. |
| `MI_CLOUD_WORK_DIR` | `/data/mi-cloud-work` (volume) | Trabalho/downloads/perfil efêmero por tarefa. |
| `MI_CLOUD_MAX_CONCURRENT` | `2` (padrão, máx. 8) | Navegadores simultâneos. Cada um consome RAM (~0,5–1 GB); dimensione o serviço (compose usa `mem_limit: 2g`, `cpus: 1.0`). |
| `MI_CLOUD_SESSION_TIMEOUT` | `1800` (padrão, segundos) | Tempo máximo de uma sessão/tarefa em nuvem antes de pausar com checkpoint. |
| `MI_LOGIN_WAIT_SECONDS` | `600` (padrão) | Espera por login/MFA antes de pausar. |
| `MI_CLOUD_EGRESS_IP` | — | Opcional: IP de saída fixo do worker (ex.: IP estático do Railway) para o diagnóstico de 403/WAF. Sem ele, o worker consulta `MI_CLOUD_EGRESS_IP_URL`. |
| `MI_CLOUD_EGRESS_IP_URL` | ipify | Serviço de consulta do IP de saída para o diagnóstico de 403; `off` desliga a consulta. |
| `MI_CLOUD_REGION` | — | Opcional: região declarada do worker, exibida no diagnóstico de 403 (Railway expõe `RAILWAY_REGION`). |
| `MI_CLOUD_PROXY_URL` | — | Opcional: proxy de saída do navegador em nuvem, ex. `http://usuario:senha@host:porta` (http/https/socks5). Credencial só nesta variável, nunca no código/chat; log mostra só host/porta. |
| `MI_CLOUD_PROXY_DOMAINS` | `posvenda.telecontrol.com.br` | Domínios que saem pelo proxy; o resto sai direto. |

## Passo a passo do que o Felipe precisa ligar no deploy

1. **Backend web (Emergent)**: definir `MI_CLOUD_BROWSER_ENABLED=true`,
   `MI_CLOUD_WORKER_TOKEN=<segredo longo aleatório>` (e `MI_VAULT_KEY`
   se ainda não estiver) nos Secrets do ambiente que a tela usa
   (test/Live) e **republicar** — variável nova só vale após
   republicar. Conferir em `GET /api/version`:
   `mi_cloud_browser_enabled: true` e
   `mi_cloud_worker_api_configured: true`.
2. **Subir o worker como serviço separado** (nunca dentro do web):
   - Docker/compose (raiz do repo):
     `docker compose -f docker-compose.mi-cloud.yml up -d --build`
     com `MONGO_URL`, `DB_NAME`, `META_MUSE_API_KEY` (e
     `MI_VAULT_KEY`) no ambiente/`.env` — o compose já monta os
     volumes `mi-cloud-profiles` e `mi-cloud-work` e limita
     memória/CPU. A imagem é `backend/Dockerfile.mi-cloud-worker`
     (Playwright/Chromium já incluídos, healthcheck embutido).
   - **Railway (opção 2)**: serviço a partir do mesmo repo/branch,
     Dockerfile `backend/Dockerfile.mi-cloud-worker`, **sem domínio nem
     porta**, volume persistente em `/data`, pelo menos ~2 GB de RAM e
     as variáveis: `MI_CLOUD_BROWSER_ENABLED=true`,
     `MI_CLOUD_BACKEND_URL=https://<backend publicado>`,
     `MI_CLOUD_WORKER_TOKEN=<o mesmo do Emergent>`,
     `MI_CLOUD_PROFILE_DIR=/data/mi-cloud-profiles`,
     `MI_CLOUD_WORK_DIR=/data/mi-cloud-work`,
     `MI_CLOUD_MAX_CONCURRENT=2`. **Apagar** `MONGO_URL`, `DB_NAME`,
     `MI_VAULT_KEY` e `META_MUSE_API_KEY`/`META_MUSE_MODEL`/
     `META_MUSE_BASE_URL` do Railway se estiverem lá (modelo via
     proxy do backend, sem chave da Meta no worker). Sem volume, o perfil
     de quem autorizou some a cada restart (a MI pede login de novo;
     nada quebra). Ordem: republicar o backend primeiro, depois
     redeployar o worker — nos logs deve aparecer
     "Worker em modo API" e "Modelo via proxy do backend (sem chave da
     Meta neste ambiente)".
3. **Conferir que subiu** (nesta ordem):
   - `GET /api/version` → `mi_cloud_browser_enabled: true`.
   - Na tela da MI (mesmo ambiente do backend configurado):
     **Ferramentas → Navegador da MI (nuvem)** → "Worker online" em
     menos de um minuto após o redeploy do worker. Se mostrar
     "Worker sem sinal", ver "Problemas comuns" abaixo.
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
- **"Worker sem sinal"** (modo API): worker parado; token diferente
  entre Railway e Emergent (logs do worker mostram 401); backend sem
  `MI_CLOUD_WORKER_TOKEN` ou sem republicar depois de definir (logs
  mostram 503); `MI_CLOUD_BACKEND_URL` apontando para outro ambiente
  (o sinal aparece na tela daquele ambiente, não neste). No modo
  Mongo direto: `MONGO_URL`/`DB_NAME` diferentes do backend ou banco
  bloqueando o IP do worker (timeout nos logs). Tarefas enfileiradas
  rodam sozinhas quando ele voltar.
- **Telecontrol pede login toda vez na nuvem**: opt-in desligado
  (perfil efêmero, por desenho) ou volume `/data` não persistente.
- **"Apagar perfil solicitado" pendente**: o comando espera o worker;
  conclui quando ele estiver de pé.

> Nada disto foi validado em ambiente real (deploy, Windows/Chrome,
> Telecontrol, WhatsApp) nesta entrega — testes automatizados com
> fakes apenas. A homologação é o teste do passo 3/4 acima.


## Assumir o navegador em nuvem (takeover) e proxy de saída

Quando a tarefa em nuvem pausa em login/MFA/CAPTCHA, o cartão mostra
**Assumir navegador em nuvem**: o dono vê a janela ao vivo, toca/clica
na imagem, digita no campo abaixo dela e clica em **Já entrei,
continuar**; a MI retoma do checkpoint na mesma janela. Token de
controle curto (10 min, só o hash guardado), só o dono da tarefa,
auditoria sem conteúdo digitado; o que é digitado nunca passa pelo
modelo nem fica registrado (eventos são apagados ao aplicar). Com
opt-in de sessão, o login fica salvo no perfil autorizado e reusado
nas próximas tarefas (status por domínio em Ferramentas → Navegador
da MI; encerrar/apagar perfil continua valendo). Sem opt-in, o login
vale só para aquela tarefa e a tela avisa.

Takeover **não** resolve bloqueio de borda/WAF por IP (403 do
Telecontrol): assumir a janela não muda o IP de saída, então 403
continua reencaminhando ao PC com diagnóstico. Quem passa da borda é
o **proxy de saída**: contratar 1 IP ISP estático brasileiro (ex.:
IPRoyal, produto ISP/static residential, país Brasil) e definir no
worker (Railway → Variables, colando direto no painel):

```bash
MI_CLOUD_PROXY_URL=http://<usuario-do-proxy>:<senha-do-proxy>@<host>:<porta>
MI_CLOUD_PROXY_DOMAINS=posvenda.telecontrol.com.br
```

Redeployar o worker; no boot/log aparece `proxy de saída
http://<host>:<porta>` sem credencial. Só os domínios listados saem
pelo proxy. Se o proxy falhar, a tarefa reencaminha ao PC com
diagnóstico, igual ao 403. Combinado: proxy passa da borda, takeover
inicia a sessão uma vez, perfil autorizado guarda para reusar.
