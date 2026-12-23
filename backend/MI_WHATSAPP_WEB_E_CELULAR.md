# MI — WhatsApp Web de verdade + tarefas pelo celular (backend, fatia 2)

Contrato para a tela (fatia 3 consome isto; nada aqui exige mudança em
`MiPage.js` para o backend funcionar — avisos chegam no chat
**"Avisos da MI"** + push, e aprovações nos cartões existentes).

## WhatsApp: Web, nunca API (padrão)

A API oficial (Meta Graph) está **desativada por padrão**. Só volta com
opt-in explícito no env do backend + reinício:

```bash
MI_WHATSAPP_API_ENABLED=true
WA_PERMANENT_TOKEN=...   # ou WA_APP_PERMANENT_TOKEN
WA_PHONE_NUMBER_ID=...
```

Sem opt-in: `/api/whatsapp/send`, `send-menu`, `templates`,
`phone-info`, `webhook` e salvar config respondem **403** com a
explicação; `send_text`/`send_route_schedule` levantam
`WhatsAppApiDisabled`. Nenhum fluxo some em silêncio — todos roteiam
para o WhatsApp Web na sessão persistente do PC local:

| Fluxo | Sem opt-in (padrão) |
|---|---|
| Ação `send_whatsapp` da MI | Tarefa WhatsApp Web; aprovação com texto exato |
| Agendamento de roteiro novo | 1 tarefa WhatsApp Web por OS + aviso p/ aprovar |
| Cópia da OS em PDF (`/whatsapp/send-copy`) | PDF vira artefato; tarefa com anexo + aprovação |
| Aviso interno (OS do site) | Chat "Avisos da MI" + push dos admins |
| Leitura `mensagens_whatsapp` / contexto | Registros do monitor (não o log da API) |
| Menu automático/webhook da API | Desativados; primeiro contato é do monitor |

`GET /api/whatsapp/config` e `webhook-status` trazem
`{api_enabled, channel: "whatsapp_web"|"api", message}` para a tela
mostrar o canal real.

## Monitor + primeiro contato (agente 2.5.0)

O agente Windows lê a lista de conversas da sessão residente a cada
`MI_WHATSAPP_POLL_SECONDS` (60) quando ocioso, sem fechar a janela e
sem roubar a aba atual, e reporta em
`POST /api/mi-local-agent/whatsapp/chats` (auth do dispositivo).
Primeira leitura = baseline (não saúda backlog antigo). Depois:

- **Primeiro contato** (número sem histórico/OS anterior): saudação
  automática **"Olá! Como posso te ajudar?"** + formulário de OS —
  link de `MI_WHATSAPP_OS_FORM_URL` se configurado, senão perguntas
  estruturadas uma a uma (nome, endereço, bairro, cidade, CEP,
  produto, marca, modelo, defeito, garantia). Coleta validada →
  **OS criada** no Mastermaq (mesma criação da MI) → confirmação ao
  cliente com o número da OS → aviso ao usuário no chat + push.
  Envio automático **só** nesse fluxo; os demais aprovam como antes.
- **Cliente conhecido** (tem OS) ou contato salvo sem número visível:
  não responde; avisa o usuário no chat + push.
- **Grupo**: nunca responde automaticamente; só avisa.
- **Horário**: padrão **8h–19h America/Sao_Paulo**; fora dele registra
  e responde na abertura (flush automático), avisando o usuário.
- **Opt-out**: cliente responde "parar" → encerra o automático daquele
  número (confirmação única se estava no meio da coleta).
- **Ambiguidade**: resposta inválida 2x → pausa a conversa, chama
  atendente no WhatsApp e avisa o usuário; OS não é criada no chute.
- **Sessão desconectada/QR ou PC offline**: envios ficam no outbox +
  fila do agente, usuário avisado uma vez, retoma ao reconectar.
  Tarefa de envio que morre é reenfileirada (até 3 tentativas).
- **Auditoria** completa em `mi_whatsapp_audit`.

### APIs para a tela

| Método | Rota | Uso |
|---|---|---|
| GET | `/api/mi/whatsapp/auto/status` | canal, config, janela, sessão, conversas, fila |
| PUT | `/api/mi/whatsapp/auto/config` | `{enabled, paused, start_hour, end_hour, timezone, form_url, greeting, recipients, poll_seconds}` |
| POST | `/api/mi/whatsapp/auto/pause` | `{paused: true|false}` pausa/retoma o automático (empresa) |
| POST | `/api/mi/whatsapp/auto/conversations/{phone}/pause` | pausa uma conversa |
| GET | `/api/mi/whatsapp/auto/conversations` | conversas + estado + OS criada |
| GET | `/api/mi/whatsapp/auto/audit` | auditoria |
| POST | `/api/mi/whatsapp/auto/flush` | força retomar a fila agora |

`GET /api/mi-local-agent/status` → `whatsapp.monitor_supported`
(agente ≥ 2.5.0) e `monitor_min_agent_version: "2.5.0"`.
Estados da conversa: `new|pending_hours|collecting|awaiting_form|done|
known|needs_user|opted_out`.

### Configuração (Felipe, uma vez)

- Atualizar o agente do PC para **2.5.0** e conectar o WhatsApp Web
  uma vez (QR no painel/bandeja). Depois disso o monitor reabre a
  sessão sozinho; antes da primeira conexão ele não abre janela.
- Opcional: `MI_WHATSAPP_OS_FORM_URL=https://...` se existir formulário
  público de OS para mandar o link em vez das perguntas (hoje não há
  link público no sistema — o formulário do site entra por API com
  chave; por isso o padrão são as perguntas no próprio WhatsApp).
- Opcional: `MI_WHATSAPP_START_HOUR`/`END_HOUR`/`TIMEZONE`,
  `MI_WHATSAPP_NOTIFY_RECIPIENTS` (e-mails além dos admins),
  `MI_WHATSAPP_AUTO_ENABLED=false` desliga o automático,
  `MI_WHATSAPP_MONITOR=0` no PC desliga a leitura do agente.
- Push: chaves VAPID da fatia 1 (`MI_VAPID_*`); sem elas, chat sempre.

## Tarefas pelo celular em segundo plano

- **Fechar a aba/app não cancela** mais: o streaming desacopla e a
  execução continua no servidor; resposta gravada no chat + **push**
  ao concluir, falhar ou pedir aprovação. Cancelar só explícito:
  `POST /api/mi/chat/stream/{run_id}/cancel`.
- `POST /api/mi/chat/background` (ou `background: true` em
  `/api/mi/chat` e `/stream`): responde na hora
  `{run_id, status:"running", progress_url, task_url}` e executa sem
  tela aberta e sem .bat no celular — servidor/nuvem ou PC pareado.
- Tarefa de navegador: alvo `auto` usa **nuvem** quando
  `MI_CLOUD_BROWSER_ENABLED` está ligado (mesmo com PC desligado);
  se exige PC local offline, fica **na fila com aviso**
  (`queued_reason`) e retoma quando o PC conectar. WhatsApp Web é
  sempre PC local (QR/sessão), também com fila + aviso.
- **Status consultável por id** (tela mobile):
  `GET /api/mi/tasks/{id}` (tarefa de navegador ou run de chat) e
  `GET /api/mi/tasks` (ativas/recentes), espelhados em
  `GET /api/mi-local-agent/tasks` e `/tasks/{id}` (agora inclui
  nuvem). Campos: `status, summary, executor, target, events, plan,
  checkpoint, needs_approval, waiting_user, pause_reason, resumable,
  actions{approve,deny,continue,finish}`.
- **Aprovações pelo celular**: cartão de ação
  `POST /api/mi/actions/{aid}/confirm|cancel`; aprovação de segurança
  `POST /api/mi-local-agent/tasks/{id}/safety-decision?decision=approve|deny`;
  continuar `POST .../tasks/{id}/continue`; finalizar
  `POST .../tasks/{id}/finish`. Push avisa quando aprovação/intervenção
  é necessária e quando a tarefa conclui (dedupe por tarefa).
