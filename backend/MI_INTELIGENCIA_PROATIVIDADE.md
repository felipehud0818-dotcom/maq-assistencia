# MI — memória, inteligência, proatividade e notificações (backend)

Contrato para a tela (fatia de frontend consome isto; nada aqui exige
mudança em `MiPage.js` para o backend funcionar — avisos já chegam
como mensagens na conversa **"Avisos da MI"**).

## Memória persistente

A MI tem memória entre conversas: regras, observações, preferências,
correções e fatos são injetados em **toda** resposta (inclusive
fast-path), com relevância e orçamento. Aprendizado automático no
chat ("anota aí…", "sempre faça X", "não faça Y", "prefiro…") salva
sem pedir duas vezes e confirma em uma frase. "Lista as regras e
observações que os usuários passaram" responde com a listagem real do
banco. Regra/observação/correção = escopo `company` (equipe);
preferência/fato = `user`. Admin enxerga tudo; dono edita/apaga o
seu, admin edita/apaga qualquer um.

| Método | Rota | Uso |
|---|---|---|
| GET | `/api/mi/memories?kind=regra&scope=company&q=texto` | listar (tela de memória) |
| GET | `/api/mi/memories/summary` | `{total, by_kind, listing}` |
| POST | `/api/mi/memories` | `{fact, kind, scope}` (aceita `fato/tipo/escopo`) |
| PUT | `/api/mi/memories/{id}` | editar `{fact?, kind?, scope?}` |
| DELETE | `/api/mi/memories/{id}` | apagar (dono/admin) |

Item: `{id, user_email, scope, kind, fact, source, created_at,
updated_at}` — `kind ∈ regra|correcao|observacao|preferencia|fato`,
`source ∈ auto|chat|tool|manual`.

## Proatividade (8h–19h America/Sao_Paulo, configurável)

Monitor no backend (agendador via `mi_schedules`, ciclo padrão
30 min): atualizações Telecontrol Hisense/HQ sincronizadas, ordem não
atendida em roteiro passado (lendo observações) e sincronização
parada. Só novo-importante, agrupado, com dedupe por destinatário
(registro em `mi_proactivity_alerts`). Destinatários: admins +
`MI_PROACTIVITY_RECIPIENTS` + técnico responsável do roteiro.
Entrega: mensagem na conversa "Avisos da MI" + push (se configurado) +
bloco **fixado e destacado no topo do chat** (coleção `mi_notices`,
também para avisos de WhatsApp Web/agendamentos via `notify_user`):
contador de novos, horário, ações recomendadas abaixo, recolhível com
estado lembrado por usuário, aviso novo reabre o bloco, dispensar/
concluir tira do bloco e marcar como lido persiste. Avisos antigos
(alerta ativo ou mensagem recente da conversa proativa) entram como
legado sem duplicar.

| Método | Rota | Uso |
|---|---|---|
| GET | `/api/mi/proactivity/status` | config, janela, último ciclo, destinatários, push |
| PUT | `/api/mi/proactivity/config` | admin: `{enabled, start_hour, end_hour, timezone, interval_minutes, recipients, stale_sync_hours, auto_browser}` |
| POST | `/api/mi/proactivity/run` | rodar agora (`{force:true}` ignora janela) |
| GET | `/api/mi/proactivity/alerts` | avisos do usuário |
| POST | `/api/mi/proactivity/alerts/{id}/read` | marcar lido |
| GET | `/api/mi/notices` | avisos fixados do usuário + contador + recolhido |
| POST | `/api/mi/notices/{id}/read` `/dismiss` `/done` | lido / dispensar / concluir (persiste por usuário) |
| POST | `/api/mi/notices/read-all` | marcar todos como lidos |
| PUT | `/api/mi/notices/prefs` | `{collapsed}` estado do bloco por usuário |

### Ações sugeridas (botões na tela)

Cada mensagem proativa traz `suggested_actions` (e o alerta também):

```json
{"id": "reagendar", "label": "Reagendar no próximo roteiro",
 "kind": "chat_prompt",
 "payload": {"prompt": "Reagende as OSs 2001 do roteiro de ..."}}
```

`kind`:
- `chat_prompt` — botão envia `payload.prompt` como mensagem do
  usuário na conversa (a MI executa com as aprovações normais).
- `mi_action` — `payload.action` é uma ação MI padrão
  (`{"type":"sync_orders"}` ou `{"type":"browser_task","task":"...",
  "domains":["posvenda.telecontrol.com.br"]}`); a tela pode criar o
  cartão de confirmação existente ou converter em `chat_prompt`.

## Notificações Web Push / PWA

| Método | Rota | Uso |
|---|---|---|
| GET | `/api/mi-notifications/status` | `{configured, public_key, problems, subscriptions, chat_fallback, hint}` |
| POST | `/api/mi-notifications/subscribe` | corpo = `PushSubscription.toJSON()` (ou `{subscription: ...}`) |
| POST/DELETE | `/api/mi-notifications/unsubscribe` | `{endpoint}` ou `{id}` |
| POST | `/api/mi-notifications/test` | push de teste + mensagem no chat |

Aliases equivalentes em `/api/mi/notifications/*`. Inscrição é do
usuário logado (dono); inscrições mortas (404/410) são apagadas no
envio. Payload do push (service worker, evento `push`):
`{title, body, icon, badge, tag, url, data:{url, alert_id,
conversation_id}, actions:[{action, title}]}` — abrir `data.url` no
`notificationclick`.

### O que o Felipe configura (uma vez)

```bash
cd backend && python -m mi_notifications generate-vapid
```

Cole a saída no env do backend (Railway) e **reinicie o backend**:

- `MI_VAPID_PUBLIC_KEY=...`
- `MI_VAPID_PRIVATE_KEY=...` ← segredo, nunca commitar
- `MI_VAPID_SUBJECT=mailto:seu-email@empresa.com.br`

Sem isso, `status` explica o que falta e os avisos continuam no chat
(fallback sempre). Não há infra de e-mail no projeto; e-mail não é
usado. Envs opcionais da proatividade: `MI_PROACTIVITY_ENABLED`,
`MI_PROACTIVITY_START_HOUR` (8), `MI_PROACTIVITY_END_HOUR` (19),
`MI_PROACTIVITY_TIMEZONE` (America/Sao_Paulo),
`MI_PROACTIVITY_INTERVAL_MINUTES` (30), `MI_PROACTIVITY_RECIPIENTS`,
`MI_PROACTIVITY_STALE_SYNC_HOURS` (6),
`MI_PROACTIVITY_AUTO_BROWSER` (false; true enfileira conferência
Telecontrol no navegador, somente leitura, quando a sync para).
