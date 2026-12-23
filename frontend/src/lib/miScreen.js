// Lógica pura da tela da MI (sem React/DOM): ações sugeridas da
// proatividade, memória, tarefas em segundo plano, WhatsApp automático
// e Web Push. A tela (MiPage) só renderiza e chama as APIs; aqui ficam
// as decisões testáveis (ver backend/tests/test_mi_screen_ui.py).

// --- Ações sugeridas (mensagens proativas) --------------------------------
// Contrato (MI_INTELIGENCIA_PROATIVIDADE.md): cada mensagem proativa traz
// suggested_actions [{id, label, kind, payload}]; kind=chat_prompt envia
// payload.prompt como mensagem do usuário; kind=mi_action traz
// payload.action (sync_orders | browser_task) e a tela pode converter em
// chat_prompt — é o que fazemos: a MI executa com as aprovações normais.

export function suggestedActionPrompt(action) {
  if (!action) return '';
  const payload = action.payload || {};
  if (action.kind === 'mi_action') {
    const inner = payload.action || {};
    if (inner.type === 'sync_orders') {
      return 'Sincronize as ordens de serviço do Telecontrol agora e me diga o que mudou.';
    }
    if (inner.type === 'browser_task' && inner.task) return String(inner.task);
    if (payload.prompt) return String(payload.prompt);
    return action.label ? String(action.label) : '';
  }
  // chat_prompt (padrão) e qualquer kind desconhecido com prompt.
  return String(payload.prompt || action.prompt || '');
}

export function normalizeSuggestedActions(message) {
  const rows = Array.isArray(message?.suggested_actions)
    ? message.suggested_actions : [];
  return rows
    .map((action, index) => {
      const prompt = suggestedActionPrompt(action);
      const label = String(action?.label || '').trim();
      if (!label || !prompt) return null;
      return {
        id: String(action.id || `sugerida-${index}`),
        label,
        kind: action.kind || 'chat_prompt',
        prompt,
      };
    })
    .filter(Boolean);
}

// --- Memória ----------------------------------------------------------------

export const MEMORY_KINDS = [
  { kind: 'regra', label: 'Regras', singular: 'Regra' },
  { kind: 'correcao', label: 'Correções', singular: 'Correção' },
  { kind: 'observacao', label: 'Observações', singular: 'Observação' },
  { kind: 'preferencia', label: 'Preferências', singular: 'Preferência' },
  { kind: 'fato', label: 'Fatos', singular: 'Fato' },
];

export const memoryKindLabel = (kind) =>
  MEMORY_KINDS.find(k => k.kind === kind)?.label
  || String(kind || 'fato');

export const memoryScopeLabel = (scope) =>
  scope === 'company' ? 'Toda a equipe' : 'Só você';

export function groupMemories(rows) {
  const list = Array.isArray(rows) ? rows : [];
  return MEMORY_KINDS
    .map(({ kind, label }) => ({
      kind, label,
      items: list.filter(row => (row.kind || 'fato') === kind),
    }))
    .filter(group => group.items.length > 0);
}

// Cartão "a MI aprendeu": a resposta do chat traz ação type=remember
// quando algo foi guardado (memory_id/kind/scope no backend).
export function learnedMemoriesFromMessage(message) {
  return (message?.actions || [])
    .filter(a => a && a.type === 'remember')
    .map(a => ({
      id: a.memory_id || a.id,
      summary: a.summary || a.result || 'Guardado na memória.',
      kind: a.kind || 'fato',
      scope: a.scope || 'user',
    }));
}

// --- Tarefas em segundo plano (celular) -------------------------------------
// GET /api/mi/tasks: status durável; fechar a tela não cancela.

const TASK_STATUS_LABEL = {
  queued: 'Na fila',
  running: 'Rodando em segundo plano',
  executing: 'Rodando em segundo plano',
  awaiting_safety_approval: 'Aguardando sua aprovação',
  awaiting_approval: 'Aguardando sua aprovação',
  waiting_user: 'Aguardando você (login/QR)',
  paused: 'Pausada — progresso salvo',
  done: 'Concluída',
  completed: 'Concluída',
  error: 'Interrompida com erro',
  cancelled: 'Finalizada',
  canceled: 'Finalizada',
};

export const taskStatusLabel = (task) =>
  TASK_STATUS_LABEL[String(task?.status || '').toLowerCase()]
  || String(task?.status || '—');

export function taskNeedsUser(task) {
  const status = String(task?.status || '').toLowerCase();
  return Boolean(task?.needs_approval || task?.waiting_user
    || ['awaiting_safety_approval', 'awaiting_approval', 'waiting_user',
      'paused'].includes(status));
}

export function isActiveTask(task) {
  const status = String(task?.status || '').toLowerCase();
  return ['queued', 'running', 'executing', 'awaiting_safety_approval',
    'awaiting_approval', 'waiting_user', 'paused'].includes(status);
}

export function summarizeTasks(tasks) {
  const list = Array.isArray(tasks) ? tasks : [];
  const active = list.filter(isActiveTask);
  return {
    total: list.length,
    active: active.length,
    needsUser: active.filter(taskNeedsUser).length,
    running: active.filter(t => !taskNeedsUser(t)).length,
    activeTasks: active,
  };
}

// Quais botões a tarefa mostra na tela (aprovar/continuar/finalizar).
export function taskButtons(task) {
  const status = String(task?.status || '').toLowerCase();
  const needsApproval = Boolean(task?.needs_approval)
    || status === 'awaiting_safety_approval' || status === 'awaiting_approval';
  const waiting = Boolean(task?.waiting_user) || status === 'waiting_user'
    || status === 'paused' || Boolean(task?.resumable);
  return {
    approve: needsApproval,
    deny: needsApproval,
    continue: waiting && !needsApproval,
    finish: isActiveTask(task),
  };
}

// --- WhatsApp automático (Web, nunca API) -----------------------------------

export const WHATSAPP_CONV_STATE_LABEL = {
  new: 'Novo contato',
  pending_hours: 'Aguardando horário de atendimento',
  collecting: 'Coletando dados da OS',
  awaiting_form: 'Aguardando formulário',
  done: 'OS criada',
  known: 'Cliente conhecido — com você',
  needs_user: 'Precisa de você',
  opted_out: 'Cliente pediu para parar',
};

export function whatsappAutoState(status) {
  const config = status?.config || {};
  const enabled = config.enabled !== false;
  const paused = Boolean(config.paused);
  const conversations = Array.isArray(status?.conversations)
    ? status.conversations : [];
  const inAttendance = conversations.filter(c =>
    ['new', 'pending_hours', 'collecting', 'awaiting_form'].includes(c.state));
  return {
    channel: status?.channel || 'whatsapp_web',
    apiEnabled: Boolean(status?.api_enabled),
    enabled,
    paused,
    active: enabled && !paused,
    label: !enabled ? 'Desligado'
      : paused ? 'Pausado por você'
        : status?.in_window_now === false ? 'Fora do horário (8h–19h)'
          : 'Atendendo automaticamente',
    startHour: config.start_hour ?? 8,
    endHour: config.end_hour ?? 19,
    inWindowNow: status?.in_window_now !== false,
    sessionState: status?.session_state || 'unknown',
    conversations,
    inAttendance: inAttendance.length,
    queued: Array.isArray(status?.queued_outbox)
      ? status.queued_outbox.length : 0,
    hint: status?.hint || '',
  };
}

// --- Web Push -----------------------------------------------------------------

// applicationServerKey do PushManager: base64url -> Uint8Array.
export function urlBase64ToUint8Array(base64String) {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = typeof atob === 'function'
    ? atob(base64)
    : Buffer.from(base64, 'base64').toString('binary');
  const output = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) output[i] = raw.charCodeAt(i);
  return output;
}

export function pushSupport(win) {
  if (!win) return { supported: false, reason: 'sem-janela' };
  const supported = 'serviceWorker' in (win.navigator || {})
    && 'PushManager' in win && 'Notification' in win;
  return {
    supported,
    permission: supported ? win.Notification.permission : 'unsupported',
    standalone: Boolean(win.matchMedia
      && win.matchMedia('(display-mode: standalone)').matches)
      || win.navigator?.standalone === true,
  };
}

// Estado legível do push para a tela: servidor configurado? permissão?
// inscrição neste aparelho?
export function pushState({ status, permission, subscribed, supported }) {
  if (!supported) {
    return { mode: 'unsupported', canEnable: false,
      label: 'Este navegador não suporta notificações push. No iPhone, instale o Mastermaq na tela inicial (Compartilhar → Adicionar à Tela de Início) e ative por lá. Os avisos continuam chegando no chat "Avisos da MI".' };
  }
  if (status && status.configured === false) {
    return { mode: 'not-configured', canEnable: false,
      label: 'Push ainda não configurado no servidor (chaves VAPID). Os avisos chegam no chat "Avisos da MI"; assim que o servidor for configurado, ative aqui neste aparelho.' };
  }
  if (permission === 'denied') {
    return { mode: 'denied', canEnable: false,
      label: 'Notificações bloqueadas para este site neste aparelho. Libere nas configurações do navegador/app e volte aqui.' };
  }
  if (subscribed && permission === 'granted') {
    return { mode: 'on', canEnable: false,
      label: 'Notificações ativadas neste aparelho: avisos da MI, tarefas concluídas e pedidos de aprovação chegam mesmo com a tela fechada.' };
  }
  return { mode: 'off', canEnable: true,
    label: 'Ative para receber avisos da MI neste aparelho mesmo com a tela fechada (desktop e celular).' };
}
