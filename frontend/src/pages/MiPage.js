import React, { useEffect, useRef, useState, useCallback } from 'react';
import axios from 'axios';
import { toast } from 'sonner';
import { Plus, Send, Trash2, MessageSquare, Loader2, Sparkles, Paperclip, X, FileText, Check, Brain, Camera, Download, AlertCircle, Mic, Volume2, KeyRound, Eye, EyeOff, Pencil, LogIn, MessageCircle, Bell, BellRing, Pause, Play, RefreshCw, SlidersHorizontal, PanelLeft, Clock, Cloud, Pin, ChevronDown, ChevronUp, CheckCheck, Activity } from 'lucide-react';
import DashboardLayout from '../components/DashboardLayout';
import SyncProgress from '../components/SyncProgress';
import { useAuth } from '../context/AuthContext';
import { useMiCall } from '../context/MiCallContext';
import { VOICE_STATUS, VOICE_STATUS_LABEL } from '../lib/miVoice';
import { MiAvatar } from '../components/mi/MiAvatar';
import {
  normalizeSuggestedActions, MEMORY_KINDS, memoryKindLabel, memoryScopeLabel,
  groupMemories, learnedMemoriesFromMessage, taskStatusLabel, summarizeTasks,
  WHATSAPP_CONV_STATE_LABEL, whatsappAutoState,
  urlBase64ToUint8Array, pushSupport, pushState,
  composerEnabled, taskCardButtons, taskCardMeta, cloudSessionState,
  taskApprovals, noticesSummary, shouldReopenNotices, noticeTimeLabel,
  NOTICE_SEVERITY_DOT,
} from '../lib/miScreen';

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;
const NAVY = '#1b2a8f';
const RED = '#c8102e';
const SUGGESTIONS = [
  'Quantas OSs Hisense estão aguardando peças?',
  'Liste todas as OSs próximas do bairro Renascença',
  'Como fazer o diagnóstico de um defeito segundo o manual?',
];

// Markdown mínimo estilo ChatGPT: **negrito**, títulos, listas '-'/'1.'; descarta tabelas/separadores se vierem.
const Inline = ({ text }) => text.split(/(\*\*[^*]+\*\*|https?:\/\/\S+)/g).map((p, i) =>
  p.startsWith('**') && p.endsWith('**') ? <strong key={i}>{p.slice(2, -2)}</strong>
    : /^https?:\/\//.test(p) ? <a key={i} href={p} target="_blank" rel="noreferrer" className="underline break-all" style={{ color: NAVY }}>{p.includes('google.com/maps') ? 'Abrir no Google Maps' : p}</a>
    : <React.Fragment key={i}>{p}</React.Fragment>);

const cleanLine = (line) => {
  if (/^\s*(\|?\s*:?-{2,}:?\s*)+\|?\s*$/.test(line) || /^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line) || /^\s*```/.test(line)) return null;
  let l = line.replace(/^\s*>\s?/, '');
  if (/^\s*\|.*\|\s*$/.test(l)) l = l.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim()).filter(Boolean).join(' — ');
  return l;
};

const MessageBody = ({ content, compact = false }) => (
  <div className={`space-y-1.5 leading-relaxed break-words ${compact ? 'text-sm' : 'text-[15px]'}`}>
    {content.split('\n').map(cleanLine).filter(l => l !== null).map((line, i) => {
      const h = line.match(/^#{1,4}\s+(.*)/);
      if (h) return <p key={i} className="font-semibold pt-2" style={{ color: NAVY }}><Inline text={h[1]} /></p>;
      const b = line.match(/^(\s*)[-*•]\s+(.*)/);
      if (b) return <div key={i} className="flex gap-2" style={{ paddingLeft: b[1].length ? 16 : 4 }}><span className="text-gray-400">•</span><span><Inline text={b[2]} /></span></div>;
      const n = line.match(/^\s*(\d+)[.)]\s+(.*)/);
      if (n) return <div key={i} className="flex gap-2 pl-1"><span className="font-medium text-gray-500 min-w-[1.25rem]">{n[1]}.</span><span><Inline text={n[2]} /></span></div>;
      return line.trim() ? <p key={i} className="whitespace-pre-wrap"><Inline text={line} /></p> : <div key={i} className="h-1" />;
    })}
  </div>
);

const ACTION_STATUS = { pending: 'Aguardando confirmação', executing: 'Em execução', done: 'Feito', canceled: 'Cancelada', error: 'Erro' };


const downloadArtifact = async (a) => {
  try {
    const res = await axios.get(`${process.env.REACT_APP_BACKEND_URL}${a.url}`, {
      headers: { Authorization: `Bearer ${localStorage.getItem('token')}` },
      responseType: 'blob',
    });
    const url = URL.createObjectURL(res.data);
    const link = document.createElement('a');
    link.href = url;
    link.download = (a.summary || 'arquivo').replace('Arquivo gerado: ', '');
    link.click();
    URL.revokeObjectURL(url);
  } catch { toast.error('Erro ao baixar arquivo'); }
};

const ActionCard = ({ a, onDecide }) => (
  <div className="mt-2 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-xs" data-testid={`mi-action-${a.id}`}>
    <div className="flex items-start gap-2">
      {a.type === 'remember' ? <Brain size={14} className="mt-0.5 text-gray-500" /> : <FileText size={14} className="mt-0.5 text-gray-500" />}
      <div className="flex-1">
        <p className="text-gray-800">{a.summary}</p>
        {a.task_title && (
          <p className="text-gray-500 mt-0.5" data-testid={`mi-action-task-${a.id}`}>
            Tarefa: {a.task_title}
          </p>
        )}
        <p className="text-gray-500 mt-0.5">{a.result || ACTION_STATUS[a.status]}</p>
        {a.artifact_id
          ? <button onClick={() => downloadArtifact(a)} className="font-medium underline" style={{ color: NAVY }} data-testid="mi-artifact-download">Baixar arquivo</button>
          : a.url && <a href={`${process.env.REACT_APP_BACKEND_URL}${a.url}`} target="_blank" rel="noreferrer" className="font-medium underline" style={{ color: NAVY }} data-testid="mi-pdf-link">Abrir arquivo</a>}
        {a.url2 && <a href={`${process.env.REACT_APP_BACKEND_URL}${a.url2}`} target="_blank" rel="noreferrer" className="ml-3 font-medium underline" style={{ color: NAVY }} data-testid="mi-docx-link">Baixar DOCX</a>}
        {a.task_progress && <ProgressTimeline progress={{ status: a.task_progress.status === "done" ? "completed" : a.task_progress.status, events: (a.task_progress.events || []).map(e => ({ label: e.text, detail: e.kind === "approval" ? "Etapa de segurança" : "", at: e.at })) }} compact />}
      </div>
    </div>
    {a.status === 'pending' && (
      <div className="flex gap-2 mt-2">
        <button onClick={() => onDecide(a.id, 'confirm')} className="flex items-center gap-1 px-3 py-1 rounded-md text-white" style={{ background: NAVY }} data-testid={`mi-action-confirm-${a.id}`}><Check size={12} /> Confirmar</button>
        <button onClick={() => onDecide(a.id, 'cancel')} className="px-3 py-1 rounded-md border border-gray-300 text-gray-600" data-testid={`mi-action-cancel-${a.id}`}>Cancelar</button>
      </div>
    )}
  </div>
);

const ProgressTimeline = ({ progress, compact = false, collapsed = false }) => {
  const events = progress?.events || [];
  if (!events.length) return null;
  const failed = progress.status === "error";
  const completed = progress.status === "completed";
  const waiting = ["queued", "awaiting_safety_approval", "paused", "awaiting_approval"].includes(progress.status);
  return (
    <div className={"mt-3 rounded-xl border px-3 py-3 " + (compact ? "bg-gray-50 border-gray-100" : "bg-white border-gray-200 shadow-sm")} data-testid="mi-progress-timeline">
      <div className="flex items-center gap-2 mb-2">
        {failed ? <AlertCircle size={15} className="text-red-600" /> : waiting ? <AlertCircle size={15} className="text-amber-600" /> : completed ? <Check size={15} className="text-green-600" /> : <Loader2 size={15} className="animate-spin" style={{ color: RED }} />}
        <span className="text-xs font-semibold text-gray-800">{failed ? "Etapa interrompida" : completed ? "Etapas concluídas" : progress.status === "awaiting_safety_approval" ? "Aguardando sua aprovação" : progress.status === "queued" ? "Aguardando o computador Windows" : progress.status === "paused" ? "Tarefa pausada" : "A MI está trabalhando"}</span>
        <span className="ml-auto text-[10px] text-gray-400">{events.length} etapa(s)</span>
      </div>
      {collapsed ? (
        <details>
          <summary className="text-[11px] text-gray-400 cursor-pointer select-none">Detalhes</summary>
          <ol className="space-y-2 mt-2">
        {events.map((event, index) => {
          const current = !completed && !failed && !waiting && index === events.length - 1;
          return (
            <li key={index} className="flex items-start gap-2.5">
              <span className="mt-0.5 shrink-0">{failed && index === events.length - 1 ? <AlertCircle size={13} className="text-red-600" /> : waiting && index === events.length - 1 ? <AlertCircle size={13} className="text-amber-600" /> : current ? <Loader2 size={13} className="animate-spin" style={{ color: RED }} /> : <Check size={13} className="text-green-600" />}</span>
              <span className="min-w-0"><span className="block text-xs font-medium text-gray-700">{event.label}</span>{event.detail && <span className="block text-[11px] text-gray-500 mt-0.5">{event.detail}</span>}</span>
            </li>
          );
        })}
          </ol>
        </details>
      ) : (
        <ol className="space-y-2">
          {events.map((event, index) => {
            const current = !completed && !failed && !waiting && index === events.length - 1;
            return (
              <li key={index} className="flex items-start gap-2.5">
                <span className="mt-0.5 shrink-0">{failed && index === events.length - 1 ? <AlertCircle size={13} className="text-red-600" /> : waiting && index === events.length - 1 ? <AlertCircle size={13} className="text-amber-600" /> : current ? <Loader2 size={13} className="animate-spin" style={{ color: RED }} /> : <Check size={13} className="text-green-600" />}</span>
                <span className="min-w-0"><span className="block text-xs font-medium text-gray-700">{event.label}</span>{event.detail && <span className="block text-[11px] text-gray-500 mt-0.5">{event.detail}</span>}</span>
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
};

// Botões de ação sugerida abaixo da mensagem proativa: chat_prompt envia
// o prompt como mensagem do usuário; mi_action é convertido em prompt
// (a MI executa com as aprovações normais). Ver lib/miScreen.js.
const SuggestedActions = ({ message, onPick, disabled }) => {
  const actions = normalizeSuggestedActions(message);
  if (!actions.length) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-2" data-testid="mi-suggested-actions">
      {actions.map(action => (
        <button key={action.id} type="button" disabled={disabled}
          onClick={() => onPick(action.prompt)}
          className="rounded-full border px-3 py-1.5 text-xs font-medium transition-colors disabled:opacity-50 hover:bg-gray-50"
          style={{ borderColor: NAVY, color: NAVY }}
          data-testid={`mi-suggested-action-${action.id}`}>
          {action.label}
        </button>
      ))}
    </div>
  );
};

// Avisos da MI fixados no topo do chat: proatividade (Telecontrol,
// roteiro, ordem não atendida) e WhatsApp destacados acima do histórico,
// sem se perder no meio da conversa. Recolhível pelo cabeçalho (estado
// lembrado por usuário no backend), contador de novos, ações recomendadas
// abaixo de cada aviso e dispensar/concluir tira do bloco. Sem avisos
// ativos o bloco some e não rouba espaço do histórico/composer.
const PinnedNotices = ({ notices, collapsed, onToggle, onRead, onDismiss,
                         onDone, onReadAll, onSuggested }) => {
  const summary = noticesSummary(notices);
  if (!summary.total) return null;
  return (
    <div className="mx-3 mt-2 shrink-0 rounded-xl border border-gray-200 bg-white shadow-sm overflow-hidden"
      style={{ borderLeft: `4px solid ${NAVY}` }}
      data-testid="mi-pinned-notices" aria-label="Avisos da MI fixados">
      <div className="flex items-center gap-2 px-3 py-2">
        <button type="button" onClick={onToggle} aria-expanded={!collapsed}
          className="flex flex-1 min-w-0 items-center gap-2 text-left"
          data-testid="mi-pinned-notices-toggle">
          <Pin size={14} style={{ color: NAVY }} className="shrink-0" />
          <span className="text-xs font-semibold text-gray-900">Avisos da MI</span>
          {summary.unread > 0 && (
            <span className="rounded-full px-1.5 py-0.5 text-[10px] font-bold text-white shrink-0"
              style={{ background: RED }} data-testid="mi-pinned-notices-unread">
              {summary.unread} novo(s)
            </span>
          )}
          <span className="text-[11px] text-gray-400 truncate">
            {summary.total} fixado(s) no topo do chat
          </span>
          {collapsed
            ? <ChevronDown size={14} className="ml-auto text-gray-400 shrink-0" />
            : <ChevronUp size={14} className="ml-auto text-gray-400 shrink-0" />}
        </button>
        {!collapsed && summary.unread > 0 && (
          <button type="button" onClick={onReadAll}
            className="flex items-center gap-1 text-[11px] font-medium shrink-0"
            style={{ color: NAVY }} data-testid="mi-pinned-notices-read-all">
            <CheckCheck size={13} /> Marcar todos como lidos
          </button>
        )}
      </div>
      {!collapsed && (
        <div className="max-h-[34dvh] overflow-y-auto border-t border-gray-100 px-3 py-2 space-y-3"
          data-testid="mi-pinned-notices-list">
          {notices.map(notice => (
            <article key={notice.id}
              className={`rounded-lg border px-3 py-2 ${notice.unread ? 'border-gray-300 bg-gray-50' : 'border-gray-100 bg-white'}`}
              data-testid={`mi-pinned-notice-${notice.id}`}>
              <div className="flex items-center gap-2 text-[11px] text-gray-500">
                <span className="h-2 w-2 rounded-full shrink-0"
                  style={{ background: NOTICE_SEVERITY_DOT[notice.severity] || NOTICE_SEVERITY_DOT.media }}
                  aria-hidden="true" />
                <span className="flex items-center gap-1">
                  <Clock size={11} /> {noticeTimeLabel(notice.created_at)}
                </span>
                {notice.unread && (
                  <span className="font-semibold" style={{ color: RED }}>novo</span>
                )}
                <button type="button" onClick={() => onDismiss(notice)}
                  aria-label="Dispensar aviso" title="Dispensar aviso"
                  className="ml-auto text-gray-400 hover:text-red-600"
                  data-testid={`mi-pinned-notice-dismiss-${notice.id}`}>
                  <X size={14} />
                </button>
              </div>
              <div className="mt-1 text-gray-800">
                <MessageBody content={notice.content || notice.body || notice.title} compact />
              </div>
              <SuggestedActions message={notice}
                onPick={(prompt) => onSuggested(notice, prompt)}
                disabled={!composerEnabled()} />
              <div className="mt-2 flex flex-wrap gap-3 text-[11px] font-medium">
                {notice.unread && (
                  <button type="button" onClick={() => onRead(notice)}
                    style={{ color: NAVY }}
                    data-testid={`mi-pinned-notice-read-${notice.id}`}>
                    Marcar como lido
                  </button>
                )}
                <button type="button" onClick={() => onDone(notice)}
                  className="text-gray-600 hover:text-gray-900"
                  data-testid={`mi-pinned-notice-done-${notice.id}`}>
                  Concluir
                </button>
                <button type="button" onClick={() => onDismiss(notice)}
                  className="text-gray-500 hover:text-red-600"
                  data-testid={`mi-pinned-notice-dismiss-text-${notice.id}`}>
                  Dispensar
                </button>
              </div>
            </article>
          ))}
        </div>
      )}
    </div>
  );
};

// Cartão quando a MI aprende algo no chat (ação remember do backend).
const LearnedMemoryCard = ({ learned, onOpenMemory }) => (
  <div className="mt-2 rounded-lg border border-indigo-200 bg-indigo-50 px-3 py-2 text-xs"
    data-testid="mi-learned-memory-card">
    <p className="flex items-center gap-1.5 font-semibold text-indigo-900">
      <Brain size={14} /> Aprendi e guardei na memória
    </p>
    <p className="text-indigo-900 mt-0.5">{learned.summary}</p>
    <p className="text-indigo-700 mt-0.5">
      {memoryKindLabel(learned.kind)} · {memoryScopeLabel(learned.scope)}
      {onOpenMemory && (
        <button type="button" onClick={onOpenMemory}
          className="ml-2 font-medium underline" data-testid="mi-learned-memory-open">
          Ver/editar memória
        </button>
      )}
    </p>
  </div>
);

const Bubble = ({ m, onDecide, onSuggested, onOpenMemory }) => {
  const mine = m.role === 'user';
  return (
    <div className={`flex gap-3 ${mine ? 'justify-end' : ''}`} data-testid={`mi-message-${m.role}`}>
      {!mine && (
        <span data-testid="mi-chat-avatar"><MiAvatar size={32} ring={false} /></span>
      )}
      <div
        className={`max-w-[80%] rounded-2xl px-4 py-3 ${mine ? 'text-white rounded-br-sm' : 'bg-white border border-gray-200 rounded-bl-sm text-gray-800'}`}
        style={mine ? { background: NAVY } : undefined}
      >
        <MessageBody content={m.content} />
        {m.progress?.length > 0 && <ProgressTimeline progress={{ events: m.progress, status: "completed" }} compact collapsed />}
        {(m.attachments?.length > 0 ? m.attachments : (m.attachment_name ? [{ name: m.attachment_name }] : [])).map((a, i) => (
          <p key={i} className="mt-1 text-xs opacity-80 flex items-center gap-1" data-testid="mi-message-attachment">
            {a.kind === 'image' ? <Camera size={12} /> : <Paperclip size={12} />} {a.name}
            {a.error ? <span className="text-amber-300">— não lido: {a.error}</span> : null}
          </p>
        ))}
        {learnedMemoriesFromMessage(m).map(learned => (
          <LearnedMemoryCard key={learned.id} learned={learned} onOpenMemory={onOpenMemory} />
        ))}
        {(m.actions || []).filter(a => a.type !== 'remember').map(a => <ActionCard key={a.id} a={a} onDecide={onDecide} />)}
        {!mine && <SuggestedActions message={m} onPick={onSuggested} disabled={!composerEnabled()} />}
      </div>
    </div>
  );
};

// --- Cofre de credenciais -------------------------------------------------
// A senha só é digitada aqui e enviada ao backend; nunca volta do servidor
// nem é exibida depois de salva. O usuário vem do backend e é mascarado
// na tela. O uso pela MI exige aprovação (cartão vault_fill) decidida nas
// aprovações do agente local.
const maskUsername = (username) => {
  const value = String(username || '');
  if (!value) return '—';
  const [local, domain] = value.split('@');
  const masked = local.length <= 2 ? `${local[0] || ''}***` : `${local.slice(0, 2)}***${local.slice(-1)}`;
  return domain ? `${masked}@${domain}` : masked;
};

const formatVaultDate = (iso) => {
  if (!iso) return 'Nunca';
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString('pt-BR');
};

const approvalCodes = (task) => [
  task?.code, task?.kind, task?.type, task?.status,
  ...((task?.pending_safety_checks || []).flatMap(check =>
    typeof check === 'string' ? [check] : [check?.code, check?.kind, check?.type, check?.name])),
].filter(Boolean).map(code => String(code).toLowerCase());

const isVaultFillApproval = (task) => approvalCodes(task).some(code => code.includes('vault_fill'));

// O mesmo site pode ter várias contas no cofre (ex.: Telecontrol HQ e
// Telecontrol Hisense, mesmo endereço): o nome diferencia, a MI escolhe
// pelo contexto do pedido e pergunta se ficar ambíguo. O cartão de
// aprovação mostra a credencial escolhida (nome + usuário mascarado)
// vindos do check vault_fill, quando o executor os envia.
const vaultApprovalCheck = (task) => (task?.pending_safety_checks || [])
  .find(check => check && typeof check === 'object'
    && String(check.code || check.kind || check.type || '').toLowerCase().includes('vault_fill'));

const vaultCheckCredential = (check) => {
  if (!check) return null;
  const label = check.label || check.credential_label || check.name || check.credential_name || '';
  const masked = check.username_masked || check.masked_username
    || (check.username ? maskUsername(check.username) : '');
  const options = Array.isArray(check.options) ? check.options : [];
  if (!label && !masked && !options.length) return null;
  return { label, masked, options };
};

const vaultOptionText = (option) => {
  const label = option?.label || option?.name || option?.domain || 'Credencial';
  const masked = option?.username_masked || option?.masked_username
    || (option?.username ? maskUsername(option.username) : '');
  return masked ? `${label} · usuário ${masked}` : label;
};

// Lista ordenada/agrupada por domínio + nome: contas do mesmo site
// (HQ/Hisense) aparecem juntas, diferenciadas pelo nome.
const groupVaultCredentials = (credentials) => {
  const sorted = [...(credentials || [])].sort((a, b) =>
    String(a.domain || '').localeCompare(String(b.domain || ''), 'pt-BR')
    || String(a.label || a.name || '').localeCompare(String(b.label || b.name || ''), 'pt-BR'));
  const groups = [];
  sorted.forEach(cred => {
    const domain = cred.domain || 'Sem domínio';
    const last = groups[groups.length - 1];
    if (last && last.domain === domain) last.credentials.push(cred);
    else groups.push({ domain, credentials: [cred] });
  });
  return groups;
};

// Cartão de aprovação vault_fill: qual conta será usada (nome + usuário
// mascarado do check), ou as opções quando a MI pergunta qual usar.
const VaultApprovalCredential = ({ task }) => {
  const cred = vaultCheckCredential(vaultApprovalCheck(task));
  if (!cred) return null;
  return (
    <div className="text-[10px] text-gray-700" data-testid={`mi-vault-approval-credential-${task.id}`}>
      {cred.options.length > 1 ? (
        <>
          <p className="font-medium">Qual credencial devo usar?</p>
          <ul className="list-disc pl-4" data-testid={`mi-vault-approval-options-${task.id}`}>
            {cred.options.map((option, index) => (
              <li key={option.id || option.credential_id || index}>{vaultOptionText(option)}</li>
            ))}
          </ul>
        </>
      ) : (
        <p>
          Credencial escolhida: <span className="font-medium">{cred.label || 'do cofre'}</span>
          {cred.masked ? <> · usuário <span data-testid={`mi-vault-approval-username-masked-${task.id}`}>{cred.masked}</span></> : null}
        </p>
      )}
    </div>
  );
};

const domainOfLoginUrl = (value) => {
  try {
    const text = String(value || '').trim();
    if (!text) return '';
    const host = new URL(text.includes('://') ? text : `https://${text}`).hostname.toLowerCase();
    return host.startsWith('www.') ? host.slice(4) : host;
  } catch { return ''; }
};

// Tarefa esperando o usuário entrar manualmente (login/MFA/CAPTCHA) ou
// pausada: aí o botão certo é "Já entrei, continuar", não aprovar etapa.
const isLoginWait = (task) => {
  const codes = approvalCodes(task);
  if (codes.some(code => /manual_login|login_required|waiting_user|user_login|browser_login|login_session/.test(code))) return true;
  return ['paused', 'waiting_user'].includes(String(task?.status || '').toLowerCase());
};

const vaultInputClass = 'w-full rounded-md border border-gray-300 px-2.5 py-2 text-sm outline-none focus:border-gray-500 bg-white';
const vaultLabelClass = 'block text-xs font-medium text-gray-700 mb-1';

const PasswordField = ({ value, onChange, show, onToggle, testId, placeholder, autoComplete = 'new-password' }) => (
  <div className="relative">
    <input type={show ? 'text' : 'password'} value={value} onChange={onChange}
      className={`${vaultInputClass} pr-9`} placeholder={placeholder}
      autoComplete={autoComplete} data-testid={testId} />
    <button type="button" onClick={onToggle} tabIndex={-1}
      aria-label={show ? 'Ocultar senha' : 'Mostrar senha'}
      className="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-700"
      data-testid={`${testId}-toggle`}>
      {show ? <EyeOff size={16} /> : <Eye size={16} />}
    </button>
  </div>
);

const VaultPanel = ({ auth, onClose, onContinueTask, onRefreshAgent }) => {
  const [status, setStatus] = useState(null); // null = consultando
  const [credentials, setCredentials] = useState([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState({ label: '', url: '', username: '', password: '' });
  const [showPassword, setShowPassword] = useState(false);
  const [editingId, setEditingId] = useState(null);
  const [editForm, setEditForm] = useState({ label: '', url: '', username: '', password: '' });
  const [showEditPassword, setShowEditPassword] = useState(false);
  const [confirmRevokeId, setConfirmRevokeId] = useState(null);
  const [loginUrl, setLoginUrl] = useState('');
  const [loginBusy, setLoginBusy] = useState(false);
  const [loginTask, setLoginTask] = useState(null); // { id, url } da sessão aberta

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await axios.get(`${API}/mi-vault/status`, auth());
      setStatus(res.data);
      if (res.data?.enabled) {
        const list = await axios.get(`${API}/mi-vault/credentials`, auth());
        setCredentials(list.data.credentials || []);
      } else {
        setCredentials([]);
      }
    } catch (e) {
      // Cofre indisponível não quebra a tela da MI: mostra o estado e segue.
      setStatus({ enabled: false, message: e?.response?.data?.detail || 'Não foi possível consultar o cofre de credenciais agora.' });
      setCredentials([]);
    } finally {
      setLoading(false);
    }
  }, [auth]);

  useEffect(() => { load(); }, [load]);

  const createCredential = async (e) => {
    e.preventDefault();
    if (!form.url.trim() || !form.username.trim() || !form.password) {
      toast.error('Informe URL de login, usuário e senha.');
      return;
    }
    setSaving(true);
    try {
      await axios.post(`${API}/mi-vault/credentials`, {
        label: form.label.trim(), url: form.url.trim(),
        username: form.username.trim(), password: form.password,
      }, auth());
      setForm({ label: '', url: '', username: '', password: '' });
      setShowPassword(false);
      toast.success('Credencial guardada no cofre. A senha não será exibida de novo.');
      load();
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Não foi possível guardar a credencial.');
    } finally {
      setSaving(false);
    }
  };

  const startEdit = (cred) => {
    setEditingId(cred.id);
    setConfirmRevokeId(null);
    setShowEditPassword(false);
    // Senha nunca vem do servidor: o campo de troca começa vazio.
    setEditForm({ label: cred.label || cred.name || '', url: cred.url || '', username: cred.username || '', password: '' });
  };

  const saveEdit = async (e) => {
    e.preventDefault();
    setSaving(true);
    try {
      const body = { label: editForm.label.trim(), url: editForm.url.trim(), username: editForm.username.trim() };
      if (editForm.password) body.password = editForm.password;
      await axios.patch(`${API}/mi-vault/credentials/${editingId}`, body, auth());
      setEditingId(null);
      setEditForm({ label: '', url: '', username: '', password: '' });
      toast.success(editForm.password ? 'Credencial atualizada e senha trocada.' : 'Credencial atualizada.');
      load();
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Não foi possível atualizar a credencial.');
    } finally {
      setSaving(false);
    }
  };

  const revokeCredential = async (cred) => {
    setSaving(true);
    try {
      await axios.post(`${API}/mi-vault/credentials/${cred.id}/revoke`, {}, auth());
      setConfirmRevokeId(null);
      if (editingId === cred.id) setEditingId(null);
      toast.success('Credencial revogada: a senha guardada foi apagada do cofre.');
      load();
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Não foi possível revogar a credencial.');
    } finally {
      setSaving(false);
    }
  };

  const openLoginBrowser = async (e) => {
    e.preventDefault();
    const url = loginUrl.trim();
    if (!url) { toast.error('Informe a URL da página de login.'); return; }
    setLoginBusy(true);
    try {
      const res = await axios.post(`${API}/mi-local-agent/login-session`, { url }, auth());
      const taskId = res.data?.task_id || res.data?.id || res.data?.task?.id || null;
      setLoginTask(taskId ? { id: taskId, url } : null);
      toast.success('Navegador aberto para login. Entre na sua conta; a MI não digita sua senha.');
      onRefreshAgent?.();
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Não foi possível abrir o navegador para login. Confira se o agente local está conectado.');
    } finally {
      setLoginBusy(false);
    }
  };

  const continueLogin = async () => {
    if (!loginTask?.id) return;
    setLoginBusy(true);
    try {
      if (await onContinueTask(loginTask.id)) setLoginTask(null);
    } finally {
      setLoginBusy(false);
    }
  };

  const credentialGroups = groupVaultCredentials(credentials);
  const formDomain = domainOfLoginUrl(form.url);
  const sameDomainCount = formDomain
    ? credentials.filter(cred => cred.domain === formDomain && cred.status !== 'revoked').length
    : 0;

  return (
    <div className="fixed inset-0 z-40 flex items-start sm:items-center justify-center bg-black/40 p-3 overflow-y-auto" data-testid="mi-vault-overlay">
      <div className="w-full max-w-2xl rounded-xl bg-white shadow-xl my-auto" data-testid="mi-vault-panel" role="dialog" aria-label="Cofre de credenciais">
        <div className="flex items-center gap-2 px-4 py-3 border-b border-gray-200">
          <KeyRound size={18} style={{ color: NAVY }} />
          <h2 className="text-base font-semibold text-gray-900 flex-1">Cofre de credenciais</h2>
          <span className={status?.enabled ? 'text-[11px] font-medium text-green-700' : 'text-[11px] font-medium text-amber-700'} data-testid="mi-vault-status">
            {status === null ? 'Consultando…' : status.enabled ? 'Ativo' : 'Desligado'}
          </span>
          <button type="button" onClick={onClose} aria-label="Fechar cofre" className="text-gray-400 hover:text-gray-700" data-testid="mi-vault-close-btn"><X size={18} /></button>
        </div>

        <div className="px-4 py-4 space-y-5 max-h-[80vh] overflow-y-auto">
          <p className="text-xs text-gray-500">
            Guarde URL de login, nome, usuário e senha para a MI preencher o login por você,
            sempre com a sua aprovação. A senha fica cifrada no servidor, nunca é exibida
            depois de salva e nunca passa pelo modelo de IA. Pode cadastrar várias contas
            para o mesmo site (ex.: Telecontrol HQ e Telecontrol Hisense no mesmo endereço),
            diferenciando pelo nome: a MI escolhe pelo contexto do pedido e pergunta qual
            usar quando não der para distinguir.
          </p>

          {loading && <p className="flex items-center gap-2 text-sm text-gray-500"><Loader2 size={15} className="animate-spin" /> Carregando o cofre…</p>}

          {!loading && status && !status.enabled && (
            <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-3 text-sm text-amber-900 space-y-1" data-testid="mi-vault-disabled">
              <p className="font-semibold flex items-center gap-1.5"><AlertCircle size={15} /> Cofre desligado no servidor</p>
              <p className="text-xs leading-relaxed">{status.message}</p>
              <p className="text-xs leading-relaxed">
                Depois de configurar <code className="font-mono">MI_VAULT_KEY</code> e reiniciar o backend,
                reabra esta tela para cadastrar as credenciais.
              </p>
            </div>
          )}

          {!loading && status?.enabled && (
            <>
              <form onSubmit={createCredential} className="rounded-lg border border-gray-200 p-3 space-y-3" data-testid="mi-vault-form">
                <p className="text-sm font-semibold text-gray-800">Nova credencial</p>
                <div className="grid sm:grid-cols-2 gap-3">
                  <div>
                    <label className={vaultLabelClass} htmlFor="mi-vault-name">Nome</label>
                    <input id="mi-vault-name" value={form.label} onChange={e => setForm({ ...form, label: e.target.value })}
                      className={vaultInputClass} placeholder="Ex.: Telecontrol HQ ou Telecontrol Hisense" data-testid="mi-vault-name-input" />
                    <p className="text-[11px] text-gray-500 mt-1" data-testid="mi-vault-name-help">
                      O nome diferencia contas do mesmo site e é como a MI escolhe a conta
                      pelo pedido (ex.: “OSs da Hisense” usa Telecontrol Hisense).
                    </p>
                  </div>
                  <div>
                    <label className={vaultLabelClass} htmlFor="mi-vault-url">URL de login</label>
                    <input id="mi-vault-url" type="url" inputMode="url" value={form.url}
                      onChange={e => setForm({ ...form, url: e.target.value })}
                      className={vaultInputClass} placeholder="https://…/login" data-testid="mi-vault-url-input" />
                  </div>
                  <div>
                    <label className={vaultLabelClass} htmlFor="mi-vault-username">Usuário</label>
                    <input id="mi-vault-username" value={form.username} autoComplete="username"
                      onChange={e => setForm({ ...form, username: e.target.value })}
                      className={vaultInputClass} placeholder="Usuário ou e-mail de acesso" data-testid="mi-vault-username-input" />
                  </div>
                  <div>
                    <label className={vaultLabelClass} htmlFor="mi-vault-password">Senha</label>
                    <PasswordField value={form.password} show={showPassword}
                      onChange={e => setForm({ ...form, password: e.target.value })}
                      onToggle={() => setShowPassword(s => !s)}
                      testId="mi-vault-password-input" placeholder="Senha (não será exibida depois)" />
                  </div>
                </div>
                {sameDomainCount > 0 && (
                  <p className="text-[11px] text-gray-600 rounded-md bg-gray-50 border border-gray-200 px-2 py-1.5" data-testid="mi-vault-same-domain-hint">
                    Já há {sameDomainCount} credencial(is) ativa(s) para {formDomain}. Pode
                    cadastrar outra para o mesmo site — use um nome diferente para a MI
                    distinguir as contas (ex.: Telecontrol HQ, Telecontrol Hisense).
                  </p>
                )}
                <button type="submit" disabled={saving}
                  className="rounded-md px-3 py-2 text-sm font-medium text-white disabled:opacity-50" style={{ background: NAVY }}
                  data-testid="mi-vault-create-btn">
                  {saving ? 'Guardando…' : 'Guardar no cofre'}
                </button>
              </form>

              <div className="space-y-2" data-testid="mi-vault-list">
                <p className="text-sm font-semibold text-gray-800">Credenciais guardadas ({credentials.length})</p>
                {credentials.length === 0 && (
                  <p className="text-xs text-gray-500" data-testid="mi-vault-empty">
                    Nenhuma credencial ainda. Cadastre a primeira no formulário acima.
                  </p>
                )}
                {credentialGroups.map(group => (
                  <div key={group.domain} className="space-y-2" data-testid={`mi-vault-group-${group.domain}`}>
                    <p className="text-[11px] font-semibold text-gray-500 break-all" data-testid={`mi-vault-group-title-${group.domain}`}>
                      {group.domain} · {group.credentials.length} credencial(is)
                      {group.credentials.length > 1 ? ' — diferenciadas pelo nome' : ''}
                    </p>
                    {group.credentials.map(cred => (
                  <div key={cred.id} className="rounded-lg border border-gray-200 px-3 py-3" data-testid={`mi-vault-credential-${cred.id}`}>
                    <div className="flex items-start gap-2">
                      <div className="flex-1 min-w-0">
                        <p className="text-sm font-medium text-gray-900 truncate">{cred.label || cred.name || cred.domain}</p>
                        <p className="text-xs text-gray-500 break-all">{cred.url || cred.domain}</p>
                        <p className="text-xs text-gray-500 mt-1">
                          Usuário: <span data-testid={`mi-vault-username-masked-${cred.id}`}>{cred.username_masked || maskUsername(cred.username)}</span>
                          {' · '}Última utilização: {formatVaultDate(cred.last_used_at)}
                          {cred.scope === 'company' ? ' · Empresa' : ''}
                        </p>
                      </div>
                      <span className={`text-[10px] font-medium px-2 py-0.5 rounded-full ${cred.status === 'revoked' ? 'bg-red-50 text-red-700' : 'bg-green-50 text-green-700'}`}>
                        {cred.status === 'revoked' ? 'Revogada' : 'Ativa'}
                      </span>
                    </div>
                    {cred.status !== 'revoked' && editingId !== cred.id && confirmRevokeId !== cred.id && (
                      <div className="flex flex-wrap gap-2 mt-2">
                        <button type="button" onClick={() => startEdit(cred)}
                          className="flex items-center gap-1 rounded-md border border-gray-200 px-2 py-1 text-xs text-gray-700"
                          data-testid={`mi-vault-edit-btn-${cred.id}`}><Pencil size={12} /> Editar</button>
                        <button type="button" onClick={() => setLoginUrl(cred.url || '')}
                          className="flex items-center gap-1 rounded-md border border-gray-200 px-2 py-1 text-xs text-gray-700"
                          data-testid={`mi-vault-use-login-url-${cred.id}`}><LogIn size={12} /> Usar URL no login manual</button>
                        <button type="button" onClick={() => setConfirmRevokeId(cred.id)}
                          className="flex items-center gap-1 rounded-md border border-red-200 px-2 py-1 text-xs text-red-700"
                          data-testid={`mi-vault-revoke-btn-${cred.id}`}><Trash2 size={12} /> Revogar</button>
                      </div>
                    )}
                    {confirmRevokeId === cred.id && (
                      <div className="mt-2 rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-900" data-testid={`mi-vault-revoke-confirm-${cred.id}`}>
                        <p>Revogar esta credencial? A senha guardada é apagada do cofre e a MI não poderá mais usá-la.</p>
                        <div className="flex gap-2 mt-2">
                          <button type="button" disabled={saving} onClick={() => revokeCredential(cred)}
                            className="rounded px-2 py-1 text-white disabled:opacity-50" style={{ background: RED }}
                            data-testid={`mi-vault-revoke-confirm-btn-${cred.id}`}>Sim, revogar e excluir</button>
                          <button type="button" onClick={() => setConfirmRevokeId(null)}
                            className="rounded border border-gray-300 px-2 py-1 text-gray-700">Cancelar</button>
                        </div>
                      </div>
                    )}
                    {editingId === cred.id && (
                      <form onSubmit={saveEdit} className="mt-3 space-y-3 border-t border-gray-100 pt-3" data-testid="mi-vault-edit-form">
                        <div className="grid sm:grid-cols-2 gap-3">
                          <div>
                            <label className={vaultLabelClass}>Nome</label>
                            <input value={editForm.label} onChange={e => setEditForm({ ...editForm, label: e.target.value })}
                              className={vaultInputClass} placeholder="Ex.: Telecontrol HQ ou Telecontrol Hisense" data-testid="mi-vault-edit-name-input" />
                          </div>
                          <div>
                            <label className={vaultLabelClass}>URL de login</label>
                            <input type="url" inputMode="url" value={editForm.url}
                              onChange={e => setEditForm({ ...editForm, url: e.target.value })}
                              className={vaultInputClass} data-testid="mi-vault-edit-url-input" />
                          </div>
                          <div>
                            <label className={vaultLabelClass}>Usuário</label>
                            <input value={editForm.username} autoComplete="username"
                              onChange={e => setEditForm({ ...editForm, username: e.target.value })}
                              className={vaultInputClass} data-testid="mi-vault-edit-username-input" />
                          </div>
                          <div>
                            <label className={vaultLabelClass}>Trocar senha (opcional)</label>
                            <PasswordField value={editForm.password} show={showEditPassword}
                              onChange={e => setEditForm({ ...editForm, password: e.target.value })}
                              onToggle={() => setShowEditPassword(s => !s)}
                              testId="mi-vault-edit-password-input"
                              placeholder="Deixe vazio para manter a atual" />
                          </div>
                        </div>
                        <div className="flex gap-2">
                          <button type="submit" disabled={saving}
                            className="rounded-md px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50" style={{ background: NAVY }}
                            data-testid="mi-vault-edit-save-btn">{saving ? 'Salvando…' : 'Salvar alterações'}</button>
                          <button type="button" onClick={() => setEditingId(null)}
                            className="rounded-md border border-gray-300 px-3 py-1.5 text-xs text-gray-700">Cancelar</button>
                        </div>
                      </form>
                    )}
                  </div>
                    ))}
                  </div>
                ))}
              </div>
            </>
          )}

          <form onSubmit={openLoginBrowser} className="rounded-lg border border-gray-200 p-3 space-y-2" data-testid="mi-vault-login-session-form">
            <p className="text-sm font-semibold text-gray-800">Entrar manualmente no navegador da MI</p>
            <p className="text-xs text-gray-500">
              Abre a página de login no navegador do agente local para você entrar com a sua
              senha (e MFA/CAPTCHA, se pedir). A MI não digita nem vê a sua senha.
            </p>
            <div className="flex flex-col sm:flex-row gap-2">
              <input type="url" inputMode="url" value={loginUrl} onChange={e => setLoginUrl(e.target.value)}
                className={`${vaultInputClass} flex-1`}
                placeholder="URL de login (ex.: página de login do Telecontrol)"
                data-testid="mi-vault-login-url-input" />
              <button type="submit" disabled={loginBusy}
                className="flex items-center justify-center gap-1 rounded-md px-3 py-2 text-sm font-medium text-white disabled:opacity-50 shrink-0"
                style={{ background: NAVY }} data-testid="mi-vault-login-open-btn">
                <LogIn size={14} /> Abrir navegador para login
              </button>
            </div>
            {loginTask && (
              <div className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900" data-testid="mi-vault-login-waiting">
                <p className="break-all">Navegador aberto em {loginTask.url}. Faça o login e depois confirme:</p>
                <button type="button" disabled={loginBusy} onClick={continueLogin}
                  className="mt-2 rounded px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50" style={{ background: NAVY }}
                  data-testid="mi-vault-login-continue-btn">Já entrei, continuar</button>
              </div>
            )}
          </form>
        </div>
      </div>
    </div>
  );
};

const isWhatsAppSendApproval = (task) =>
  (task?.pending_safety_checks || []).some(check => check?.code === 'whatsapp_send');

// Texto editado no cartão de aprovação do WhatsApp, por tarefa: ao aprovar,
// vai como edited_text e vira o texto exato aprovado (o backend confere o
// hash antes de enviar; divergente não envia).
const whatsappEditedTexts = new Map();

const WhatsAppApprovalDetail = ({ task }) => {
  const check = (task?.pending_safety_checks || []).find(c => c?.code === 'whatsapp_send');
  const wa = check?.whatsapp || {};
  const [text, setText] = useState(wa.text || '');
  useEffect(() => { setText(wa.text || ''); }, [task?.id, wa.text]);
  if (!check) return null;
  const edited = text !== (wa.text || '');
  return (
    <div className="rounded-md border border-green-200 bg-green-50 px-2 py-1.5 space-y-1" data-testid="mi-whatsapp-approval-detail">
      <p className="text-[10px] text-green-900">
        Para: <strong>{wa.recipient || 'contato'}</strong>
        {wa.is_group ? <strong className="text-red-700"> · GRUPO</strong> : null}
      </p>
      <label className="block text-[10px] text-green-900">
        Mensagem exata que será enviada (pode editar antes de aprovar):
        <textarea value={text} rows={3} maxLength={4000}
          onChange={(e) => { setText(e.target.value); whatsappEditedTexts.set(task.id, e.target.value); }}
          className="mt-0.5 w-full rounded border border-green-300 bg-white px-1.5 py-1 text-[11px] text-gray-900"
          data-testid={`mi-whatsapp-approval-text-${task.id}`} />
      </label>
      {edited ? <p className="text-[10px] text-amber-800">Texto editado: ao aprovar, envia exatamente este texto.</p> : null}
      {wa.attachment_name ? <p className="text-[10px] text-green-900">Anexo: {wa.attachment_name}</p> : null}
    </div>
  );
};

// --- Layout -----------------------------------------------------------------
// Histórico de conversa é a área principal (scroll próprio, composer sempre
// visível). Lista de conversas e painel de ferramentas são recolhíveis; o
// painel de ferramentas nasce RECOLHIDO e, aberto, tem scroll interno —
// no celular os dois viram gaveta/overlay sobre o chat, nada estoura a tela.

const ConversationList = ({ convs, activeId, onSelect, onNew, onDelete, open, onClose }) => {
  if (!open) return null;
  return (
    <aside className="absolute inset-y-0 left-0 z-30 flex w-72 max-w-[85vw] shrink-0 flex-col border-r border-gray-200 bg-white shadow-xl md:static md:w-64 md:max-w-none md:shadow-none"
      data-testid="mi-conversation-list" data-open="true" aria-label="Conversas">
      <div className="flex items-center gap-2 p-3 pb-0">
        <button onClick={onNew} className="flex-1 flex items-center gap-2 px-3 py-2.5 rounded-lg text-white text-sm font-medium transition-opacity hover:opacity-90" style={{ background: NAVY }} data-testid="mi-new-conversation-btn">
          <Plus size={16} /> Nova conversa
        </button>
        <button onClick={onClose} aria-label="Recolher lista de conversas"
          className="p-2 text-gray-400 hover:text-gray-700" data-testid="mi-conversation-list-close-btn">
          <PanelLeft size={16} />
        </button>
      </div>
      <div className="flex-1 min-h-0 overflow-y-auto px-2 py-3 space-y-1" data-testid="mi-conversation-list-scroll">
        {convs.map(c => (
          <div key={c.id} className={`group flex items-center gap-2 px-3 py-2 rounded-lg cursor-pointer text-sm transition-colors ${c.id === activeId ? 'bg-gray-100 font-medium' : 'hover:bg-gray-50'}`}
            onClick={() => onSelect(c.id)} data-testid={`mi-conversation-${c.id}`}>
            <MessageSquare size={14} className="text-gray-400 shrink-0" />
            <span className="truncate flex-1 text-gray-700">{c.title}</span>
            {c.kind === 'proactive' && <Bell size={12} className="text-gray-400 shrink-0" />}
            <button onClick={(e) => { e.stopPropagation(); onDelete(c.id); }} className="opacity-0 group-hover:opacity-100 text-gray-400 hover:text-red-600 transition-opacity" data-testid={`mi-delete-${c.id}`}>
              <Trash2 size={14} />
            </button>
          </div>
        ))}
        {convs.length === 0 && <p className="text-xs text-gray-400 px-3 py-2">Nenhuma conversa ainda.</p>}
      </div>
    </aside>
  );
};

const ToolsSection = ({ title, icon, testId, children, defaultOpen = false }) => (
  <details className="rounded-xl border border-gray-200 bg-white" open={defaultOpen || undefined} data-testid={testId}>
    <summary className="flex cursor-pointer select-none items-center gap-2 px-3 py-2.5 text-sm font-semibold text-gray-800">
      {icon} {title}
    </summary>
    <div className="space-y-2 px-3 pb-3">{children}</div>
  </details>
);

// --- Memória na tela ----------------------------------------------------------
// GET/POST/PUT/DELETE /api/mi/memories: regras, correções, observações,
// preferências e fatos que a MI usa em toda resposta.
const MemorySection = ({ auth }) => {
  const [rows, setRows] = useState(null);
  const [kindFilter, setKindFilter] = useState('');
  const [query, setQuery] = useState('');
  const [form, setForm] = useState({ fact: '', kind: 'regra', scope: 'company' });
  const [editing, setEditing] = useState(null); // {id, fact, kind, scope}
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const params = {};
      if (kindFilter) params.kind = kindFilter;
      if (query.trim()) params.q = query.trim();
      const res = await axios.get(`${API}/mi/memories`, { ...auth(), params });
      setRows(Array.isArray(res.data) ? res.data : res.data?.memories || []);
    } catch (e) {
      setRows([]);
      toast.error(e?.response?.data?.detail || 'Não foi possível carregar a memória.');
    }
  }, [auth, kindFilter, query]);

  useEffect(() => { load(); }, [load]);

  const add = async (e) => {
    e.preventDefault();
    if (!form.fact.trim()) { toast.error('Escreva o que a MI deve guardar.'); return; }
    setBusy(true);
    try {
      await axios.post(`${API}/mi/memories`, { ...form, fact: form.fact.trim() }, auth());
      setForm({ ...form, fact: '' });
      toast.success('Guardado na memória da MI.');
      load();
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Não foi possível guardar.');
    } finally { setBusy(false); }
  };

  const saveEdit = async () => {
    setBusy(true);
    try {
      await axios.put(`${API}/mi/memories/${editing.id}`,
        { fact: editing.fact, kind: editing.kind, scope: editing.scope }, auth());
      setEditing(null);
      toast.success('Memória atualizada.');
      load();
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Não foi possível editar.');
    } finally { setBusy(false); }
  };

  const remove = async (row) => {
    if (!window.confirm(`Apagar da memória?\n\n“${row.fact}”`)) return;
    try {
      await axios.delete(`${API}/mi/memories/${row.id}`, auth());
      toast.success('Apagado da memória.');
      load();
    } catch (err) {
      toast.error(err?.response?.data?.detail || 'Não foi possível apagar.');
    }
  };

  return (
    <div className="space-y-3" data-testid="mi-memory-panel">
      <p className="text-[11px] text-gray-500">
        O que a MI guardou e usa em toda resposta. Você também ensina no chat:
        “anota aí…”, “sempre faça…”, “prefiro…”.
      </p>
      <form onSubmit={add} className="space-y-2" data-testid="mi-memory-form">
        <textarea value={form.fact} rows={2}
          onChange={e => setForm({ ...form, fact: e.target.value })}
          placeholder="Ex.: Sempre conferir a garantia antes de fechar a OS"
          className="w-full rounded-md border border-gray-300 px-2.5 py-2 text-sm outline-none focus:border-gray-500"
          data-testid="mi-memory-fact-input" />
        <div className="flex gap-2">
          <select value={form.kind} onChange={e => setForm({ ...form, kind: e.target.value })}
            className="flex-1 rounded-md border border-gray-300 px-2 py-1.5 text-xs bg-white"
            data-testid="mi-memory-kind-select" aria-label="Tipo">
            {MEMORY_KINDS.map(k => <option key={k.kind} value={k.kind}>{k.singular}</option>)}
          </select>
          <select value={form.scope} onChange={e => setForm({ ...form, scope: e.target.value })}
            className="flex-1 rounded-md border border-gray-300 px-2 py-1.5 text-xs bg-white"
            data-testid="mi-memory-scope-select" aria-label="Escopo">
            <option value="company">Toda a equipe</option>
            <option value="user">Só você</option>
          </select>
          <button type="submit" disabled={busy}
            className="rounded-md px-3 py-1.5 text-xs font-medium text-white disabled:opacity-50"
            style={{ background: NAVY }} data-testid="mi-memory-add-btn">Guardar</button>
        </div>
      </form>
      <div className="flex gap-2">
        <input value={query} onChange={e => setQuery(e.target.value)}
          placeholder="Buscar na memória…"
          className="flex-1 min-w-0 rounded-md border border-gray-300 px-2.5 py-1.5 text-xs outline-none focus:border-gray-500"
          data-testid="mi-memory-search-input" />
        <select value={kindFilter} onChange={e => setKindFilter(e.target.value)}
          className="rounded-md border border-gray-300 px-2 py-1.5 text-xs bg-white"
          data-testid="mi-memory-filter-select" aria-label="Filtrar por tipo">
          <option value="">Todos</option>
          {MEMORY_KINDS.map(k => <option key={k.kind} value={k.kind}>{k.label}</option>)}
        </select>
      </div>
      {rows === null && <p className="flex items-center gap-2 text-xs text-gray-500"><Loader2 size={13} className="animate-spin" /> Carregando memória…</p>}
      {rows !== null && rows.length === 0 && (
        <p className="text-xs text-gray-500" data-testid="mi-memory-empty">
          Nada guardado ainda{kindFilter || query ? ' para esse filtro' : ''}.
        </p>
      )}
      {groupMemories(rows || []).map(group => (
        <div key={group.kind} data-testid={`mi-memory-group-${group.kind}`}>
          <p className="text-[11px] font-semibold text-gray-500">{group.label} ({group.items.length})</p>
          <div className="space-y-1.5 mt-1">
            {group.items.map(row => (
              <div key={row.id} className="rounded-lg border border-gray-200 px-2.5 py-2" data-testid={`mi-memory-item-${row.id}`}>
                {editing?.id === row.id ? (
                  <div className="space-y-2" data-testid="mi-memory-edit-form">
                    <textarea value={editing.fact} rows={2}
                      onChange={e => setEditing({ ...editing, fact: e.target.value })}
                      className="w-full rounded-md border border-gray-300 px-2 py-1.5 text-xs outline-none"
                      data-testid="mi-memory-edit-fact-input" />
                    <div className="flex gap-2">
                      <select value={editing.kind} onChange={e => setEditing({ ...editing, kind: e.target.value })}
                        className="flex-1 rounded-md border border-gray-300 px-2 py-1 text-xs bg-white">
                        {MEMORY_KINDS.map(k => <option key={k.kind} value={k.kind}>{k.singular}</option>)}
                      </select>
                      <select value={editing.scope} onChange={e => setEditing({ ...editing, scope: e.target.value })}
                        className="flex-1 rounded-md border border-gray-300 px-2 py-1 text-xs bg-white">
                        <option value="company">Toda a equipe</option>
                        <option value="user">Só você</option>
                      </select>
                    </div>
                    <div className="flex gap-2">
                      <button type="button" disabled={busy} onClick={saveEdit}
                        className="rounded px-2 py-1 text-[11px] text-white disabled:opacity-50" style={{ background: NAVY }}
                        data-testid="mi-memory-edit-save-btn">Salvar</button>
                      <button type="button" onClick={() => setEditing(null)}
                        className="rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700">Cancelar</button>
                    </div>
                  </div>
                ) : (
                  <>
                    <p className="text-xs text-gray-800">{row.fact}</p>
                    <p className="text-[10px] text-gray-500 mt-0.5">
                      {memoryScopeLabel(row.scope)}
                      {row.user_email ? ` · ${row.user_email}` : ''}
                      {row.source ? ` · via ${row.source}` : ''}
                    </p>
                    <div className="flex gap-2 mt-1.5">
                      <button type="button"
                        onClick={() => setEditing({ id: row.id, fact: row.fact, kind: row.kind || 'fato', scope: row.scope || 'user' })}
                        className="flex items-center gap-1 rounded border border-gray-200 px-2 py-1 text-[11px] text-gray-700"
                        data-testid={`mi-memory-edit-btn-${row.id}`}><Pencil size={11} /> Editar</button>
                      <button type="button" onClick={() => remove(row)}
                        className="flex items-center gap-1 rounded border border-red-200 px-2 py-1 text-[11px] text-red-700"
                        data-testid={`mi-memory-delete-btn-${row.id}`}><Trash2 size={11} /> Apagar</button>
                    </div>
                  </>
                )}
              </div>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
};

// --- Notificações Web Push ----------------------------------------------------
// Permissão + subscribe com a chave VAPID do status; o service worker
// mostra a notificação e abre a conversa ao clicar. Desktop e celular/PWA.
const NotificationsSection = ({ auth }) => {
  const [status, setStatus] = useState(null);
  const [permission, setPermission] = useState(() =>
    typeof window !== 'undefined' && 'Notification' in window
      ? window.Notification.permission : 'unsupported');
  const [subscribed, setSubscribed] = useState(false);
  const [busy, setBusy] = useState(false);
  const support = pushSupport(typeof window === 'undefined' ? null : window);

  const load = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/mi-notifications/status`, auth());
      setStatus(res.data);
    } catch {
      setStatus({ configured: false, hint: 'Não foi possível consultar o servidor de notificações agora.' });
    }
    try {
      const reg = await navigator.serviceWorker?.getRegistration();
      const sub = await reg?.pushManager?.getSubscription();
      setSubscribed(Boolean(sub));
    } catch { setSubscribed(false); }
    if ('Notification' in window) setPermission(window.Notification.permission);
  }, [auth]);

  useEffect(() => { load(); }, [load]);

  const enable = async () => {
    setBusy(true);
    try {
      const granted = await window.Notification.requestPermission();
      setPermission(granted);
      if (granted !== 'granted') {
        toast.error('Permissão de notificação não concedida neste aparelho.');
        return;
      }
      // Garante o service worker (em preview/dev ele pode não estar ativo).
      let reg = await navigator.serviceWorker.getRegistration();
      if (!reg) reg = await navigator.serviceWorker.register('/service-worker.js');
      reg = await navigator.serviceWorker.ready;
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(status.public_key),
      });
      await axios.post(`${API}/mi-notifications/subscribe`, sub.toJSON(), auth());
      setSubscribed(true);
      toast.success('Notificações ativadas neste aparelho.');
      load();
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível ativar as notificações neste aparelho.');
    } finally { setBusy(false); }
  };

  const disable = async () => {
    setBusy(true);
    try {
      const reg = await navigator.serviceWorker.getRegistration();
      const sub = await reg?.pushManager?.getSubscription();
      if (sub) {
        await axios.post(`${API}/mi-notifications/unsubscribe`,
          { endpoint: sub.endpoint }, auth()).catch(() => {});
        await sub.unsubscribe();
      }
      setSubscribed(false);
      toast.success('Notificações desativadas neste aparelho.');
      load();
    } catch {
      toast.error('Não foi possível desativar agora.');
    } finally { setBusy(false); }
  };

  const sendTest = async () => {
    setBusy(true);
    try {
      await axios.post(`${API}/mi-notifications/test`, {}, auth());
      toast.success('Teste enviado: veja a notificação e o chat "Avisos da MI".');
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível enviar o teste.');
    } finally { setBusy(false); }
  };

  const state = pushState({ status, permission, subscribed, supported: support.supported });
  return (
    <div className="space-y-2" data-testid="mi-notifications-panel">
      <p className="flex items-center gap-1.5 text-xs font-medium text-gray-800" data-testid="mi-notifications-status">
        {state.mode === 'on' ? <BellRing size={14} className="text-green-700" /> : <Bell size={14} className="text-gray-400" />}
        {status === null ? 'Consultando…' : state.mode === 'on' ? 'Ativadas neste aparelho'
          : state.mode === 'not-configured' ? 'Push não configurado no servidor'
            : state.mode === 'denied' ? 'Bloqueadas neste aparelho'
              : state.mode === 'unsupported' ? 'Sem suporte neste navegador' : 'Desativadas neste aparelho'}
      </p>
      <p className="text-[11px] text-gray-500" data-testid="mi-notifications-hint">
        {status === null ? 'Verificando configuração…' : state.label}
        {state.mode === 'not-configured' && status?.hint ? ` ${status.hint}` : ''}
      </p>
      {status?.configured && (
        <p className="text-[11px] text-gray-500">
          Aparelhos inscritos na sua conta: {status.subscriptions ?? 0}.
          {!support.standalone && ' No celular, instale o Mastermaq na tela inicial para o push funcionar como app.'}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        {state.canEnable && (
          <button type="button" disabled={busy || status === null} onClick={enable}
            className="flex items-center gap-1 rounded-md px-3 py-2 text-xs font-medium text-white disabled:opacity-50"
            style={{ background: NAVY }} data-testid="mi-notifications-enable-btn">
            <Bell size={13} /> Ativar notificações neste aparelho
          </button>
        )}
        {state.mode === 'on' && (
          <>
            <button type="button" disabled={busy} onClick={sendTest}
              className="rounded-md border border-gray-200 px-3 py-2 text-xs text-gray-700 disabled:opacity-50"
              data-testid="mi-notifications-test-btn">Enviar teste</button>
            <button type="button" disabled={busy} onClick={disable}
              className="rounded-md border border-gray-200 px-3 py-2 text-xs text-gray-700 disabled:opacity-50"
              data-testid="mi-notifications-disable-btn">Desativar neste aparelho</button>
          </>
        )}
      </div>
    </div>
  );
};

// --- WhatsApp automático (Web, não API) ---------------------------------------
const WhatsAppAutoSection = ({ auth, agentStatus, onConnectWhatsApp }) => {
  const [status, setStatus] = useState(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/mi/whatsapp/auto/status`, auth());
      setStatus(res.data);
    } catch {
      setStatus({ config: {}, conversations: [], queued_outbox: [], hint: 'Não foi possível consultar o atendimento automático agora.' });
    }
  }, [auth]);

  useEffect(() => { load(); }, [load]);
  const auto = whatsappAutoState(status);

  const setPaused = async (paused) => {
    setBusy(true);
    try {
      const res = await axios.post(`${API}/mi/whatsapp/auto/pause`, { paused }, auth());
      toast.success(res.data?.message || (paused ? 'Atendimento automático pausado.' : 'Atendimento automático retomado.'));
      load();
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível mudar o atendimento automático.');
    } finally { setBusy(false); }
  };

  const pauseConversation = async (conv) => {
    setBusy(true);
    try {
      await axios.post(
        `${API}/mi/whatsapp/auto/conversations/${encodeURIComponent(conv.phone || conv.id)}/pause`,
        { paused: !conv.paused }, auth());
      toast.success(conv.paused ? 'Conversa retomada no automático.' : 'Conversa pausada: a MI só avisa você.');
      load();
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível pausar a conversa.');
    } finally { setBusy(false); }
  };

  return (
    <div className="space-y-2" data-testid="mi-whatsapp-panel">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-semibold text-gray-800 flex items-center gap-1">
          <MessageCircle size={13} className="text-green-700" /> Atendimento automático
        </p>
        <span className={auto.active && auto.inWindowNow
          ? 'text-[10px] font-medium text-green-700' : 'text-[10px] font-medium text-amber-700'}
          data-testid="mi-whatsapp-auto-status">
          {status === null ? 'Consultando…' : auto.label}
        </span>
      </div>
      <p className="text-[11px] text-gray-500" data-testid="mi-whatsapp-status-message">
        É o <strong>WhatsApp Web</strong> da sessão conectada no PC (QR uma única vez),
        <strong> não a API oficial</strong> — por isso as mensagens chegam de verdade.
        Primeiro contato recebe “Olá! Como posso te ajudar?” + coleta da OS,
        das {auto.startHour}h às {auto.endHour}h. Os demais envios pedem sua aprovação.
      </p>
      <p className="text-[11px] text-gray-500">
        Sessão no PC: <span data-testid="mi-whatsapp-status">{agentStatus?.whatsapp?.label || auto.sessionState}</span>
        {auto.queued > 0 ? ` · ${auto.queued} envio(s) na fila (retoma ao reconectar)` : ''}
        {auto.inAttendance > 0 ? ` · ${auto.inAttendance} conversa(s) em atendimento` : ''}
      </p>
      {auto.hint && <p className="text-[11px] text-gray-400">{auto.hint}</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" onClick={onConnectWhatsApp}
          className="flex items-center gap-1 rounded-md px-2 py-2 text-xs font-medium text-white bg-green-700 hover:bg-green-800"
          data-testid="mi-whatsapp-connect-btn">
          <MessageCircle size={13} /> Conectar WhatsApp Web (QR)
        </button>
        {auto.paused ? (
          <button type="button" disabled={busy} onClick={() => setPaused(false)}
            className="flex items-center gap-1 rounded-md border border-green-300 px-2 py-2 text-xs font-medium text-green-800 disabled:opacity-50"
            data-testid="mi-whatsapp-auto-resume-btn"><Play size={13} /> Retomar automático</button>
        ) : (
          <button type="button" disabled={busy} onClick={() => setPaused(true)}
            className="flex items-center gap-1 rounded-md border border-amber-300 px-2 py-2 text-xs font-medium text-amber-800 disabled:opacity-50"
            data-testid="mi-whatsapp-auto-pause-btn"><Pause size={13} /> Pausar automático</button>
        )}
        <button type="button" onClick={load} aria-label="Atualizar WhatsApp"
          className="rounded-md border border-gray-200 px-2 py-2 text-xs text-gray-600"
          data-testid="mi-whatsapp-auto-refresh-btn"><RefreshCw size={13} /></button>
      </div>
      {auto.conversations.length > 0 && (
        <div className="space-y-1.5" data-testid="mi-whatsapp-conversations">
          <p className="text-[11px] font-semibold text-gray-500">Conversas recentes</p>
          {auto.conversations.slice(0, 10).map(conv => (
            <div key={conv.id || conv.phone} className="flex items-center gap-2 rounded-lg border border-gray-200 px-2.5 py-2"
              data-testid={`mi-whatsapp-conversation-${conv.phone || conv.id}`}>
              <div className="flex-1 min-w-0">
                <p className="text-xs font-medium text-gray-800 truncate">{conv.name || conv.phone || 'Contato'}</p>
                <p className="text-[10px] text-gray-500">
                  {WHATSAPP_CONV_STATE_LABEL[conv.state] || conv.state}
                  {conv.os_number ? ` · OS ${conv.os_number}` : ''}
                  {conv.paused ? ' · pausada' : ''}
                </p>
              </div>
              <button type="button" disabled={busy} onClick={() => pauseConversation(conv)}
                className="shrink-0 rounded border border-gray-200 px-2 py-1 text-[11px] text-gray-700 disabled:opacity-50"
                data-testid={`mi-whatsapp-conversation-pause-${conv.phone || conv.id}`}>
                {conv.paused ? 'Retomar' : 'Pausar'}
              </button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
};


// Takeover do navegador em nuvem (estilo Manus): o dono assume a janela
// ao vivo para login/MFA/CAPTCHA, toca/clica/digita e a MI retoma na
// mesma janela. O que é digitado nunca é registrado nem passa pelo
// modelo. Bloqueio de borda/WAF por IP não se resolve aqui (403
// reencaminha ao PC); quem passa da borda é o proxy de saída ou o PC.
const CloudTakeover = ({ auth, task }) => {
  const [session, setSession] = useState(null); // {token, message}
  const [frame, setFrame] = useState(null);
  const [typed, setTyped] = useState('');
  const [busy, setBusy] = useState(false);
  const tokenRef = useRef(null);

  const sendEvent = useCallback(async (event) => {
    if (!tokenRef.current) return;
    try {
      await axios.post(`${API}/mi/tasks/${task.id}/takeover/event`,
        { token: tokenRef.current, event }, auth());
    } catch { /* frame seguinte mostra o resultado */ }
  }, [auth, task.id]);

  useEffect(() => {
    if (!session) return undefined;
    let alive = true;
    const tick = async () => {
      try {
        const res = await axios.get(
          `${API}/mi/tasks/${task.id}/takeover/frame`,
          { ...auth(), params: { token: tokenRef.current } });
        if (alive && res.data?.frame) setFrame(res.data.frame);
      } catch { /* token expirado: usuário assume de novo */ }
    };
    tick();
    const id = setInterval(tick, 900);
    return () => { alive = false; clearInterval(id); };
  }, [auth, session, task.id]);

  const start = async () => {
    setBusy(true);
    try {
      const res = await axios.post(
        `${API}/mi/tasks/${task.id}/takeover/start`, {}, auth());
      tokenRef.current = res.data.token;
      setSession(res.data);
    } catch (e) {
      toast.error(e?.response?.data?.detail
        || 'Não foi possível assumir o navegador agora.');
    } finally { setBusy(false); }
  };

  const finish = async (path, okMessage) => {
    setBusy(true);
    try {
      await axios.post(`${API}/mi/tasks/${task.id}/takeover/${path}`,
        { token: tokenRef.current }, auth());
      toast.success(okMessage);
      tokenRef.current = null;
      setSession(null);
      setFrame(null);
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Controle expirado.');
    } finally { setBusy(false); }
  };

  if (!session) {
    return (
      <div className="space-y-1">
        <button type="button" onClick={start} disabled={busy}
          className="w-full rounded px-2 py-1.5 text-[11px] font-medium text-white disabled:opacity-50"
          style={{ background: NAVY }}
          data-testid={`mi-takeover-start-${task.id}`}>
          Assumir navegador em nuvem
        </button>
        <p className="text-[10px] text-gray-500">
          {task.takeover_session_saved
            ? 'Você entra direto na janela da MI e a sessão fica salva no seu perfil autorizado.'
            : 'Sem autorização de sessão: o login vale só para esta tarefa e nada fica guardado.'}
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-1.5" data-testid={`mi-takeover-${task.id}`}>
      <p className="text-[11px] font-medium text-gray-800">
        Você está no controle da janela da MI
      </p>
      {frame?.url && (
        <p className="text-[10px] text-gray-500 break-all">{frame.url}</p>
      )}
      {frame?.image_b64 ? (
        <img src={`data:image/jpeg;base64,${frame.image_b64}`}
          alt="Janela do navegador da MI em nuvem"
          className="w-full rounded border border-gray-300 cursor-pointer"
          data-testid={`mi-takeover-frame-${task.id}`}
          onClick={(e) => {
            const r = e.currentTarget.getBoundingClientRect();
            sendEvent({ type: 'click',
              x: (e.clientX - r.left) / r.width,
              y: (e.clientY - r.top) / r.height });
          }} />
      ) : (
        <p className="rounded border border-gray-200 px-2 py-6 text-center text-[11px] text-gray-500">
          Carregando a janela…
        </p>
      )}
      <div className="flex gap-1">
        <input value={typed} onChange={(e) => setTyped(e.target.value)}
          placeholder="Toque num campo da janela e digite aqui"
          autoComplete="off"
          className="min-w-0 flex-1 rounded border border-gray-300 px-2 py-1.5 text-xs"
          data-testid={`mi-takeover-type-${task.id}`}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              if (typed) { sendEvent({ type: 'type', text: typed }); setTyped(''); }
              sendEvent({ type: 'key', key: 'Enter' });
            }
          }} />
        <button type="button" disabled={!typed}
          onClick={() => { sendEvent({ type: 'type', text: typed }); setTyped(''); }}
          className="rounded border border-gray-300 px-2 py-1.5 text-[11px] text-gray-700 disabled:opacity-50"
          data-testid={`mi-takeover-send-type-${task.id}`}>Digitar</button>
        <button type="button"
          onClick={() => sendEvent({ type: 'key', key: 'Tab' })}
          className="rounded border border-gray-300 px-2 py-1.5 text-[11px] text-gray-700"
          data-testid={`mi-takeover-tab-${task.id}`}>Tab</button>
      </div>
      <p className="text-[10px] text-gray-500">
        {session.message} O que você digita não é registrado nem passa
        pelo modelo.
      </p>
      <div className="flex gap-1">
        <button type="button" disabled={busy}
          onClick={() => finish('continue', 'MI retomando na mesma janela.')}
          className="flex-1 rounded px-2 py-1.5 text-[11px] font-medium text-white disabled:opacity-50"
          style={{ background: NAVY }}
          data-testid={`mi-takeover-continue-${task.id}`}>
          Já entrei, continuar
        </button>
        <button type="button" disabled={busy}
          onClick={() => finish('end', 'Controle encerrado.')}
          className="flex-1 rounded border border-gray-300 px-2 py-1.5 text-[11px] text-gray-700 disabled:opacity-50"
          data-testid={`mi-takeover-end-${task.id}`}>
          Encerrar controle
        </button>
      </div>
    </div>
  );
};

// --- Cartões de tarefa (frente 1: paralelas, fila, aprovações) -------------
// Cada tarefa tem cartão próprio: título, status, etapa/progresso,
// executor (nuvem/PC — frente 2 preenche), posição na fila e
// pausar/continuar/finalizar independentes. Aprovação aparece no
// cartão da tarefa dona, nunca misturada com outra. O chat nunca
// trava: pode mandar outra mensagem com tarefas rodando.
const BackgroundTasksSection = ({ auth, tasks, limit, onSafetyDecision,
  onContinueTask, onFinishTask, onPauseChatTask, onResumeChatTask,
  onFinishChatTask, onDecideAction, onRefresh }) => {
  const summary = summarizeTasks(tasks);
  const active = summary.activeTasks;
  return (
    <div className="space-y-2" data-testid="mi-background-tasks-panel">
      <p className="text-[11px] text-gray-500">
        Pode mandar outra mensagem com tarefa rodando: a MI encaixa como
        complemento, tarefa paralela ou resposta rápida. Até {limit || 3}{' '}
        tarefas ao mesmo tempo; o resto espera na fila. Fechar a tela não
        cancela nada.
      </p>
      {active.length === 0 && (
        <p className="text-xs text-gray-500" data-testid="mi-background-tasks-empty">
          Nenhuma tarefa em andamento agora.
        </p>
      )}
      {active.map(task => {
        const buttons = taskCardButtons(task);
        const isChat = (task.kind || 'chat') === 'chat';
        const approvals = isChat ? taskApprovals(task) : [];
        return (
          <div key={task.id} className="rounded-lg border border-gray-200 px-2.5 py-2 space-y-1"
            data-testid={`mi-task-card-${task.id}`}>
            <p className="text-xs font-medium text-gray-800 line-clamp-2"
              data-testid={`mi-task-title-${task.id}`}>
              {task.title || task.summary || task.task || 'Tarefa da MI'}
            </p>
            <p className="text-[10px] text-gray-500"
              data-testid={`mi-task-meta-${task.id}`}>
              <span data-testid={`mi-background-task-status-${task.id}`}>{taskStatusLabel(task)}</span>
              {' · '}{taskCardMeta(task)}
            </p>
            {task.confirmation && (
              <p className="text-[11px] text-gray-600">{task.confirmation}</p>
            )}
            {(task.warning || task.queued_reason) && (
              <p className="rounded-md border border-amber-200 bg-amber-50 px-2 py-1.5 text-[11px] text-amber-900"
                data-testid={`mi-task-warning-${task.id}`}>
                {task.warning || task.queued_reason}
              </p>
            )}
            {isWhatsAppSendApproval(task) && <WhatsAppApprovalDetail task={task} />}
            {task.takeover_available && task.status === 'waiting_user' && (
              <CloudTakeover auth={auth} task={task} />
            )}
            {approvals.map(approval => (
              <div key={approval.id} className="rounded-md border border-amber-200 bg-amber-50 px-2 py-1.5 space-y-1"
                data-testid={`mi-task-approval-${approval.id}`}>
                <p className="text-[11px] text-amber-900">
                  Aprovação desta tarefa: {approval.summary}
                </p>
                <div className="flex gap-1">
                  <button type="button" onClick={() => onDecideAction(approval.id, 'confirm')}
                    className="rounded px-2 py-1 text-[11px] text-white" style={{ background: NAVY }}
                    data-testid={`mi-task-approval-confirm-${approval.id}`}>Confirmar</button>
                  <button type="button" onClick={() => onDecideAction(approval.id, 'cancel')}
                    className="rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700"
                    data-testid={`mi-task-approval-cancel-${approval.id}`}>Cancelar</button>
                </div>
              </div>
            ))}
            <div className="flex flex-wrap gap-1">
              {buttons.approve && !isChat && (
                <button type="button" onClick={() => onSafetyDecision(task.id, 'approve')}
                  className="rounded px-2 py-1 text-[11px] text-white" style={{ background: NAVY }}
                  data-testid={`mi-background-approve-${task.id}`}>{isWhatsAppSendApproval(task) ? 'Enviar mensagem' : 'Aprovar'}</button>
              )}
              {buttons.deny && !isChat && (
                <button type="button" onClick={() => onSafetyDecision(task.id, 'deny')}
                  className="rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700"
                  data-testid={`mi-background-deny-${task.id}`}>Negar</button>
              )}
              {buttons.pause && (
                <button type="button" onClick={() => onPauseChatTask(task.id)}
                  className="rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700"
                  data-testid={`mi-task-pause-${task.id}`}>Pausar</button>
              )}
              {buttons.resume && (
                <button type="button" onClick={() => onResumeChatTask(task.id)}
                  className="rounded px-2 py-1 text-[11px] text-white" style={{ background: NAVY }}
                  data-testid={`mi-task-resume-${task.id}`}>Continuar de onde parou</button>
              )}
              {buttons.continue && (
                <button type="button" onClick={() => onContinueTask(task.id)}
                  className="rounded px-2 py-1 text-[11px] text-white" style={{ background: NAVY }}
                  data-testid={`mi-background-continue-${task.id}`}>Continuar de onde parou</button>
              )}
              {buttons.finish && (
                <button type="button"
                  onClick={() => (isChat ? onFinishChatTask(task.id) : onFinishTask(task.id))}
                  className="rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700"
                  data-testid={`mi-background-finish-${task.id}`}>Finalizar tarefa</button>
              )}
            </div>
          </div>
        );
      })}
      <button type="button" onClick={onRefresh} className="text-[11px] text-gray-500 hover:text-gray-800"
        data-testid="mi-background-tasks-refresh-btn">Atualizar tarefas</button>
    </div>
  );
};


// --- Navegador da MI (nuvem) + sessão opt-in (frentes 2 e 3) -------------
// Padrão: celular/site público executam no navegador da MI. WhatsApp
// sempre no PC; Telecontrol só vai p/ nuvem com autorização explícita
// aqui (desligado por padrão; sem ela, perfil efêmero apagado ao fim).
const CloudSessionSection = ({ auth }) => {
  const [status, setStatus] = useState(null);
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(''); // clear | revoke
  const load = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/mi/cloud-profile`, auth());
      setStatus(res.data);
    } catch (e) { setStatus({ cloud_enabled: false }); }
  }, [auth]);
  useEffect(() => { load(); }, [load]);
  const act = async (fn, done) => {
    setBusy(true);
    try { const res = await fn(); setStatus(res.data); toast.success(done); }
    catch (e) { toast.error(e.response?.data?.detail || 'Não consegui atualizar a sessão em nuvem.'); }
    finally { setBusy(false); setConfirming(''); }
  };
  const state = cloudSessionState(status);
  return (
    <div className="space-y-2" data-testid="mi-cloud-session-panel">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-semibold text-gray-800">Navegador da MI</p>
        <span className={status?.worker_online ? 'text-[10px] font-medium text-green-700' : 'text-[10px] font-medium text-amber-700'}
          data-testid="mi-cloud-worker-status">
          {!status ? 'Consultando…' : !status.cloud_enabled ? 'Desligado no servidor'
            : status.worker_online ? 'Worker online' : 'Worker sem sinal'}
        </span>
      </div>
      <p className="text-[11px] text-gray-500">
        Tarefa pedida pelo celular e site público executam no navegador
        da MI, sem depender do seu PC. WhatsApp Web continua sempre no
        seu PC.
      </p>
      <p className="text-[11px] text-gray-600" data-testid="mi-cloud-session-state">{state.label}</p>
      {status?.profile_clear_pending && (
        <p className="text-[11px] text-amber-700" data-testid="mi-cloud-clear-pending">
          Apagar perfil solicitado: conclui assim que o worker estiver de pé.
        </p>
      )}
      {!status?.session_opt_in && state.canAuthorize && (
        <button type="button" disabled={busy}
          onClick={() => act(() => axios.put(`${API}/mi/cloud-profile`, { session_opt_in: true }, auth()),
            'Sessão em nuvem autorizada. Telecontrol já pode rodar no navegador da MI.')}
          className="w-full rounded-md px-2 py-2 text-xs font-medium text-white disabled:opacity-50"
          style={{ background: NAVY }} data-testid="mi-cloud-authorize-btn">
          Autorizar sessão em nuvem (Telecontrol)
        </button>
      )}
      {status?.session_opt_in && confirming !== 'clear' && confirming !== 'revoke' && (
        <div className="flex gap-1">
          <button type="button" disabled={busy} onClick={() => setConfirming('clear')}
            className="flex-1 rounded-md border border-gray-300 px-2 py-2 text-[11px] text-gray-700"
            data-testid="mi-cloud-clear-btn">Encerrar sessões e apagar perfil</button>
          <button type="button" disabled={busy} onClick={() => setConfirming('revoke')}
            className="flex-1 rounded-md border border-red-200 px-2 py-2 text-[11px] text-red-700"
            data-testid="mi-cloud-revoke-btn">Revogar autorização</button>
        </div>
      )}
      {confirming && (
        <div className="rounded-md border border-amber-200 bg-amber-50 px-2 py-2 space-y-1"
          data-testid="mi-cloud-confirm">
          <p className="text-[11px] text-amber-900">
            {confirming === 'clear'
              ? 'Encerrar as sessões e apagar o perfil guardado na nuvem? A próxima tarefa de Telecontrol pede login de novo.'
              : 'Revogar a autorização? O perfil em nuvem é apagado e o Telecontrol volta a rodar só no seu PC.'}
          </p>
          <div className="flex gap-1">
            <button type="button" disabled={busy}
              onClick={() => confirming === 'clear'
                ? act(() => axios.delete(`${API}/mi/cloud-profile/session`, auth()), 'Sessões encerradas e perfil apagado.')
                : act(() => axios.put(`${API}/mi/cloud-profile`, { session_opt_in: false }, auth()), 'Autorização revogada e perfil apagado.')}
              className="rounded px-2 py-1 text-[11px] text-white" style={{ background: NAVY }}
              data-testid="mi-cloud-confirm-btn">Confirmar</button>
            <button type="button" disabled={busy} onClick={() => setConfirming('')}
              className="rounded border border-gray-300 px-2 py-1 text-[11px] text-gray-700"
              data-testid="mi-cloud-cancel-btn">Cancelar</button>
          </div>
        </div>
      )}
      <button type="button" onClick={load} className="text-[10px] text-gray-500 hover:text-gray-800"
        data-testid="mi-cloud-refresh-btn">Atualizar status</button>
    </div>
  );
};


// --- Saúde do sistema (admin): estado, métricas e próxima ação -----------
const HealthSection = ({ auth }) => {
  const [panel, setPanel] = useState(null);
  const [error, setError] = useState('');
  const load = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/mi/health`, auth());
      setPanel(res.data); setError('');
    } catch (e) {
      setError(e?.response?.data?.detail || 'Não consegui carregar a saúde do sistema.');
    }
  }, [auth]);
  useEffect(() => { load(); }, [load]);
  const dot = (state) => state === 'ok' ? 'bg-green-500'
    : state === 'down' ? 'bg-red-500' : 'bg-amber-500';
  const when = (value) => value
    ? new Date(value).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })
    : 'sem registro ainda';
  const m = panel?.metrics || {};
  return (
    <div className="space-y-2" data-testid="mi-health-panel">
      {!panel && !error && <p className="text-[11px] text-gray-500">Consultando…</p>}
      {error && <p className="text-[11px] text-red-700">{error}</p>}
      {panel && (
        <>
          <div className="grid grid-cols-2 gap-1 text-[11px]" data-testid="mi-health-metrics">
            <span>Tarefas hoje: <strong>{m.tasks_today_label || 'sem registro ainda'}</strong></span>
            <span>Sucesso: <strong>{m.success_rate == null ? 'sem registro ainda' : `${m.success_rate}%`}</strong></span>
            <span>Resposta média: <strong>{m.avg_response_ms == null ? 'sem registro ainda' : `${(m.avg_response_ms / 1000).toFixed(1)}s`}</strong></span>
            <span>Custo do dia: <strong>{m.cost_label || 'sem registro ainda'}</strong></span>
          </div>
          <ul className="space-y-1.5">
            {(panel.items || []).map(item => (
              <li key={item.key} className="rounded-md border border-gray-100 px-2 py-1.5"
                data-testid={`mi-health-${item.key}`}>
                <div className="flex items-center gap-1.5 text-[11px]">
                  <span className={`h-2 w-2 shrink-0 rounded-full ${dot(item.state)}`} />
                  <strong className="text-gray-800">{item.label}</strong>
                  <span className="ml-auto text-gray-500">{item.state_label}</span>
                </div>
                <p className="mt-0.5 text-[11px] text-gray-600">{item.detail}</p>
                <p className="text-[10px] text-gray-400">Último sinal/uso: {when(item.last_at)}</p>
                {item.last_error && <p className="text-[10px] text-red-700">{item.last_error}</p>}
                {item.next_action && <p className="text-[10px] text-amber-800">{item.next_action}</p>}
              </li>
            ))}
          </ul>
          {panel.build && !panel.build.proven && (
            <p className="text-[10px] text-amber-800" data-testid="mi-health-build-instruction">
              {panel.build.instruction}
            </p>
          )}
        </>
      )}
      <button type="button" onClick={load} className="text-[10px] text-gray-500 hover:text-gray-800"
        data-testid="mi-health-refresh-btn">Atualizar saúde</button>
    </div>
  );
};

// Painel de ferramentas: recolhido por padrão, scroll interno quando
// aberto; no celular é gaveta sobre o chat.
const ToolsPanel = ({ auth, agentStatus, pairCode, bgTasks, tasksLimit,
  onClose, onPair, onDownloadAgent, onRefreshAgent, onSafetyDecision,
  onRevokeDevice, onOpenVault, onContinueTask, onFinishTask,
  onPauseChatTask, onResumeChatTask, onFinishChatTask, onDecideAction,
  onConnectWhatsApp, onRefreshTasks }) => (
  <aside className="absolute inset-y-0 right-0 z-30 flex w-80 max-w-[88vw] shrink-0 flex-col border-l border-gray-200 bg-gray-50 shadow-xl md:static md:shadow-none"
    data-testid="mi-tools-panel" data-open="true" aria-label="Ferramentas da MI">
    <div className="flex items-center gap-2 border-b border-gray-200 bg-white px-3 py-2.5">
      <SlidersHorizontal size={15} style={{ color: NAVY }} />
      <h2 className="flex-1 text-sm font-semibold text-gray-900">Ferramentas</h2>
      <button onClick={onClose} aria-label="Recolher ferramentas"
        className="p-1.5 text-gray-400 hover:text-gray-700" data-testid="mi-tools-close-btn">
        <X size={16} />
      </button>
    </div>
    <div className="flex-1 min-h-0 space-y-3 overflow-y-auto p-3" data-testid="mi-tools-scroll">
      <ToolsSection title="Saúde do sistema" testId="mi-tools-section-health"
        icon={<Activity size={14} style={{ color: NAVY }} />}>
        <HealthSection auth={auth} />
      </ToolsSection>

      <ToolsSection title="Tarefas" testId="mi-tools-section-tasks"
        icon={<Clock size={14} style={{ color: NAVY }} />} defaultOpen>
        <BackgroundTasksSection auth={auth} tasks={bgTasks} limit={tasksLimit}
          onSafetyDecision={onSafetyDecision}
          onContinueTask={onContinueTask} onFinishTask={onFinishTask}
          onPauseChatTask={onPauseChatTask} onResumeChatTask={onResumeChatTask}
          onFinishChatTask={onFinishChatTask} onDecideAction={onDecideAction}
          onRefresh={onRefreshTasks} />
      </ToolsSection>

      <ToolsSection title="Navegador da MI (nuvem)" testId="mi-tools-section-cloud"
        icon={<Cloud size={14} style={{ color: NAVY }} />}>
        <CloudSessionSection auth={auth} />
      </ToolsSection>

      <ToolsSection title="WhatsApp Web" testId="mi-tools-section-whatsapp"
        icon={<MessageCircle size={14} className="text-green-700" />}>
        <WhatsAppAutoSection auth={auth} agentStatus={agentStatus} onConnectWhatsApp={onConnectWhatsApp} />
      </ToolsSection>

      <ToolsSection title="Memória da MI" testId="mi-tools-section-memory"
        icon={<Brain size={14} style={{ color: NAVY }} />}>
        <MemorySection auth={auth} />
      </ToolsSection>

      <ToolsSection title="Notificações" testId="mi-tools-section-notifications"
        icon={<Bell size={14} style={{ color: NAVY }} />}>
        <NotificationsSection auth={auth} />
      </ToolsSection>

      <ToolsSection title="Agente local e pareamento" testId="mi-tools-section-agent"
        icon={<Download size={14} style={{ color: NAVY }} />}>
        <div className="space-y-2" data-testid="mi-local-agent-panel">
          <div className="flex items-center justify-between gap-2">
            <p className="text-xs font-semibold text-gray-800">Agente local MI</p>
            <span className={agentStatus?.connected ? 'text-[10px] font-medium text-green-700' : 'text-[10px] font-medium text-gray-500'}>
              {agentStatus?.connected ? 'Conectado' : 'Desconectado'}
            </span>
          </div>
          <p className="text-[11px] text-gray-500">Após a instalação única, funciona em segundo plano e não depende da aba do navegador. Instale com setup.bat sem administrador.</p>
          {agentStatus?.diagnostic && (
            <p className="text-[11px] text-gray-500" data-testid="mi-agent-diagnostic">
              {agentStatus.diagnostic.online
                ? `Online · v${agentStatus.diagnostic.agent_version || '?'} · último sinal ${agentStatus.diagnostic.last_seen || ''}`
                : agentStatus.diagnostic.whatsapp_blocker}
            </p>
          )}
          {pairCode && <div className="rounded-md bg-gray-50 border border-dashed border-gray-300 p-2 text-center">
            <p className="text-[10px] text-gray-500">Código válido por 5 minutos</p>
            <p className="text-xl font-bold tracking-[0.25em] text-gray-900">{pairCode}</p>
          </div>}
          <button onClick={onPair} className="w-full rounded-md px-2 py-2 text-xs font-medium text-white" style={{ background: NAVY }} data-testid="mi-local-agent-pair-btn">
            Gerar código de pareamento
          </button>
          <button onClick={onDownloadAgent} className="w-full flex items-center justify-center gap-1 rounded-md border border-gray-200 px-2 py-2 text-xs text-gray-700" data-testid="mi-local-agent-download-btn">
            <Download size={13} /> Baixar agente Windows
          </button>
          <button onClick={onRefreshAgent} className="w-full text-[10px] text-gray-500 hover:text-gray-800">Atualizar conexão</button>
          {(agentStatus?.devices || []).map(device => (
            <div key={device.id} className="border-t border-gray-100 pt-2 text-[10px] text-gray-500" data-testid={`mi-agent-device-${device.id}`}>
              {device.name} · {device.active ? 'Ativo' : 'Revogado'}
              {device.agent_version ? ` · v${device.agent_version}` : ''}
              {device.active && <button onClick={() => onRevokeDevice(device.id)} className="ml-2 text-red-600 underline">Revogar</button>}
              {device.browser_session?.open ? (
                <p className="text-green-700 break-all" data-testid="mi-browser-session-open">
                  Navegador da MI aberto e mantido aberto
                  {device.browser_session.url ? `: ${device.browser_session.url}` : ''}
                </p>
              ) : (
                <p data-testid="mi-browser-session-closed">
                  Navegador da MI fechado
                  {device.browser_session?.last_close_reason
                    ? ` (${device.browser_session.last_close_reason})` : ''}
                  ; ele reabre na próxima tarefa, já no perfil logado.
                </p>
              )}
              {device.agent_outdated && (
                <p className="text-amber-700 font-medium" data-testid="mi-agent-outdated">
                  Agente desatualizado: esta versão fecha o navegador ao fim
                  da tarefa. Atualize para a v{device.min_agent_version || agentStatus?.min_agent_version || '2.3.0'} ou mais nova.
                </p>
              )}
            </div>
          ))}
          {(agentStatus?.resumable_tasks || []).map(task => (
            <div key={task.id} className="border-t border-blue-200 pt-2 space-y-1" data-testid={`mi-agent-resumable-${task.id}`}>
              <p className="text-[10px] font-semibold text-blue-800">Tarefa pausada com progresso salvo</p>
              <p className="text-[10px] text-gray-600 line-clamp-2">{task.summary || task.task}</p>
              {task.checkpoint?.progress && (
                <p className="text-[10px] text-gray-500" data-testid="mi-task-progress">{task.checkpoint.progress}</p>
              )}
              <div className="flex gap-1">
                <button onClick={() => onContinueTask(task.id)}
                  className="flex-1 rounded px-2 py-1 text-[10px] text-white" style={{ background: NAVY }}
                  data-testid={`mi-agent-resume-${task.id}`}>
                  Continuar de onde parou
                </button>
                <button onClick={() => onFinishTask(task.id)}
                  className="flex-1 rounded border border-gray-300 px-2 py-1 text-[10px] text-gray-700"
                  data-testid={`mi-agent-finish-${task.id}`}>
                  Finalizar tarefa
                </button>
              </div>
            </div>
          ))}
          {(agentStatus?.pending_approvals || []).map(task => (
            <div key={task.id} className="border-t border-amber-200 pt-2 space-y-1" data-testid={`mi-agent-safety-${task.id}`}>
              <p className="text-[10px] font-semibold text-amber-800">
                {isWhatsAppSendApproval(task)
                  ? 'A MI quer enviar uma mensagem no WhatsApp'
                  : isVaultFillApproval(task)
                    ? 'A MI quer usar uma credencial do cofre'
                    : isLoginWait(task)
                      ? 'Aguardando você entrar no navegador'
                      : 'Aprovação de segurança necessária'}
              </p>
              <p className="text-[10px] text-gray-600 line-clamp-3">
                {(task.pending_safety_checks || []).find(check => check?.message)?.message
                  || task.task || task.title || task.summary || task.message
                  || (isVaultFillApproval(task)
                    ? 'Preencher o login com a credencial guardada no cofre, sem mostrar a senha.'
                    : 'Conclua o login no navegador do agente local e confirme para a MI continuar.')}
              </p>
              {((task.pending_safety_checks || []).find(check => check?.domain || check?.host)?.domain
                || task.domain || task.url) && (
                <p className="text-[10px] text-gray-500 break-all">
                  {(task.pending_safety_checks || []).find(check => check?.domain || check?.host)?.domain || task.domain || task.url}
                </p>
              )}
              {isVaultFillApproval(task) && <VaultApprovalCredential task={task} />}
              {isWhatsAppSendApproval(task) && <WhatsAppApprovalDetail task={task} />}
            {task.takeover_available && task.status === 'waiting_user' && (
              <CloudTakeover auth={auth} task={task} />
            )}
              {isLoginWait(task) ? (
                <div className="flex gap-1">
                  <button onClick={() => onContinueTask(task.id)} className="flex-1 rounded px-2 py-1 text-[10px] text-white" style={{ background: NAVY }} data-testid={`mi-agent-continue-${task.id}`}>Já entrei, continuar</button>
                  <button onClick={() => onFinishTask(task.id)} className="flex-1 rounded border border-gray-300 px-2 py-1 text-[10px] text-gray-700" data-testid={`mi-agent-finish-${task.id}`}>Finalizar tarefa</button>
                </div>
              ) : (
                <div className="flex gap-1">
                  <button onClick={() => onSafetyDecision(task.id, 'approve')} className="flex-1 rounded px-2 py-1 text-[10px] text-white" style={{ background: NAVY }} data-testid={`mi-agent-approve-${task.id}`}>{isWhatsAppSendApproval(task) ? 'Enviar mensagem' : isVaultFillApproval(task) ? 'Autorizar uso do cofre' : 'Aprovar etapa'}</button>
                  <button onClick={() => onSafetyDecision(task.id, 'deny')} className="flex-1 rounded border border-gray-200 px-2 py-1 text-[10px] text-gray-600" data-testid={`mi-agent-deny-${task.id}`}>Negar</button>
                  <button onClick={() => onFinishTask(task.id)} className="flex-1 rounded border border-gray-300 px-2 py-1 text-[10px] text-gray-700" data-testid={`mi-agent-finish-${task.id}`}>Finalizar tarefa</button>
                </div>
              )}
            </div>
          ))}
          {(agentStatus?.waiting_user || [])
            .filter(task => !(agentStatus?.pending_approvals || []).some(p => p.id === task.id))
            .map(task => (
              <div key={task.id} className="border-t border-amber-200 pt-2 space-y-1" data-testid={`mi-agent-waiting-${task.id}`}>
                <p className="text-[10px] font-semibold text-amber-800">
                  {task.pause_reason === 'whatsapp_qr'
                    ? 'WhatsApp Web aguardando QR code'
                    : task.pause_reason === 'login' || task.kind === 'login_session'
                      ? 'Aguardando você entrar no navegador'
                      : 'Tarefa pausada — navegador continua aberto'}
                </p>
                <p className="text-[10px] text-gray-600 line-clamp-2">
                  {task.summary || task.task || 'Faça o login (e MFA/CAPTCHA, se pedir) na janela do agente local e confirme para a MI continuar.'}
                </p>
                {task.checkpoint?.progress && (
                  <p className="text-[10px] text-gray-500" data-testid="mi-task-progress">{task.checkpoint.progress}</p>
                )}
                {task.url && <p className="text-[10px] text-gray-500 break-all">{task.url}</p>}
                <div className="flex gap-1">
                  <button onClick={() => onContinueTask(task.id)} disabled={!!task.resume_requested}
                    className="flex-1 rounded px-2 py-1 text-[10px] text-white disabled:opacity-50" style={{ background: NAVY }}
                    data-testid={`mi-agent-continue-${task.id}`}>
                    {task.resume_requested ? 'Continuando…'
                      : (task.pause_reason === 'login' || task.kind === 'login_session' || task.pause_reason === 'whatsapp_qr')
                        ? 'Já entrei, continuar' : 'Continuar de onde parou'}
                  </button>
                  <button onClick={() => onFinishTask(task.id)}
                    className="flex-1 rounded border border-gray-300 px-2 py-1 text-[10px] text-gray-700"
                    data-testid={`mi-agent-finish-${task.id}`}>
                    Finalizar tarefa
                  </button>
                </div>
              </div>
            ))}
        </div>
      </ToolsSection>

      <button onClick={onOpenVault} className="w-full flex items-center justify-center gap-1.5 rounded-xl border border-gray-200 bg-white px-2 py-2.5 text-xs font-medium text-gray-700 hover:border-gray-400" data-testid="mi-vault-open-btn">
        <KeyRound size={13} style={{ color: NAVY }} /> Cofre de credenciais
      </button>
    </div>
  </aside>
);

const EmptyState = ({ onPick, onVoice, voiceStatus, audioLevel }) => (
  <div className="h-full flex flex-col items-center justify-center text-center px-4" data-testid="mi-empty-state">
    <button type="button" onClick={onVoice} aria-label="Ligar para a MI (chamada de voz)"
      title="Chamada de voz com a MI"
      className="mb-4 rounded-full shadow-lg transition-transform hover:scale-105 active:scale-95"
      data-testid="mi-empty-avatar-btn">
      <span className="sr-only">MI</span>
      <MiAvatar size={72} status={voiceStatus} level={audioLevel} />
    </button>
    <h2 className="text-xl font-semibold text-gray-900 tracking-tight" style={{ fontFamily: 'Manrope, sans-serif' }}>Como posso ajudar?</h2>
    <p className="text-sm text-gray-500 mt-1">OSs, roteiros, manuais, WhatsApp e tarefas no navegador.</p>
    <div className="grid gap-2 mt-6 w-full max-w-md">
      {SUGGESTIONS.map(s => (
        <button key={s} onClick={() => onPick(s)} className="text-left text-sm px-4 py-3 rounded-xl border border-gray-200 bg-white hover:border-gray-400 transition-colors flex items-center gap-2" data-testid="mi-suggestion-btn">
          <MessageSquare size={14} className="text-gray-400" /> {s}
        </button>
      ))}
    </div>
  </div>
);

export default function MiPage() {
  const { token, user } = useAuth();
  const call = useMiCall();
  const auth = useCallback(() => ({ headers: { Authorization: `Bearer ${token}` } }), [token]);
  const [convs, setConvs] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  // Frente 1: execuções paralelas — um cartão por tarefa, composer
  // sempre liberado. runs: requestId -> {title, confirmation,
  // streamText, progress, status, queue_position, executor, error}.
  const [runs, setRuns] = useState({});
  const updateRun = useCallback((id, patch) => {
    setRuns(prev => (prev[id]
      ? { ...prev, [id]: { ...prev[id],
          ...(typeof patch === 'function' ? patch(prev[id]) : patch) } }
      : prev));
  }, []);
  const removeRun = useCallback((id) => {
    setRuns(prev => { const next = { ...prev }; delete next[id]; return next; });
  }, []);
  const [attachments, setAttachments] = useState([]); // até 10 por mensagem
  const [uploading, setUploading] = useState(false);
  const [histOpen, setHistOpen] = useState(() =>
    typeof window === 'undefined' || window.innerWidth >= 768);
  // Painel de ferramentas RECOLHIDO por padrão: o histórico é a área principal.
  const [toolsOpen, setToolsOpen] = useState(false);
  const [bgTasks, setBgTasks] = useState([]);
  const [tasksLimit, setTasksLimit] = useState(3);
  const [agentStatus, setAgentStatus] = useState({ connected: false, devices: [] });
  const [pairCode, setPairCode] = useState("");
  const [vaultOpen, setVaultOpen] = useState(false);
  // Avisos fixados no topo do chat: estado recolhido lembrado por
  // usuário (backend + cache local), aviso novo reabre o bloco.
  const noticesPrefKey = `mi-notices-collapsed:${user?.email || 'anon'}`;
  const [notices, setNotices] = useState([]);
  const [pendingActions, setPendingActions] = useState([]);
  const [noticesCollapsed, setNoticesCollapsed] = useState(() => {
    try { return localStorage.getItem(noticesPrefKey) === '1'; }
    catch { return false; }
  });
  const knownNoticeIdsRef = useRef(new Set());
  const noticesInitRef = useRef(false);
  const noticesCollapsedRef = useRef(noticesCollapsed);
  noticesCollapsedRef.current = noticesCollapsed;
  const fileRef = useRef(null);
  const endRef = useRef(null);

  // --- Chamada de voz global ----------------------------------------------
  // O motor de voz (microfone, TTS, barge-in, envio da fala) vive no
  // MiCallProvider, fora das rotas: a chamada continua ao sair desta tela
  // (vira miniplayer) e só termina no botão de encerrar. Aqui só lemos o
  // estado e registramos a conversa ativa (efeitos mais abaixo).
  const voice = call.voice;
  const voiceCaps = call.caps;
  const voiceOpen = call.callOpen;
  const toggleVoice = () => call.startCall(); // inicia ou expande a chamada global
  const activeIdRef = useRef(null);
  activeIdRef.current = activeId;

  const MAX_ATTACHMENTS = 10;
  const uploadFiles = async (files) => {
    const incoming = Array.from(files || []);
    if (!incoming.length) return;
    const room = MAX_ATTACHMENTS - attachments.length;
    if (room <= 0) {
      toast.error(`Máximo de ${MAX_ATTACHMENTS} arquivos por mensagem. Remova um para anexar outro.`);
      return;
    }
    const accepted = incoming.slice(0, room);
    if (incoming.length > room) {
      toast.error(`Só cabem mais ${room} arquivo(s) (máximo de ${MAX_ATTACHMENTS} por mensagem); ${incoming.length - room} não foi(ram) anexado(s).`);
    }
    setUploading(true);
    try {
      for (const file of accepted) {
        try {
          const fd = new FormData();
          fd.append('file', file);
          const res = await axios.post(`${API}/mi/upload`, fd, auth());
          setAttachments(prev => [...prev, {
            name: res.data.name || file.name, size: res.data.size ?? file.size,
            kind: res.data.kind, text: res.data.text,
            file_id: res.data.file_id, photo_id: res.data.photo_id,
            error: res.data.error || null,
          }].slice(0, MAX_ATTACHMENTS));
          if (res.data.error) toast.error(res.data.error);
        } catch (e) {
          const detail = e?.response?.data?.detail || `Não consegui ler ${file.name}.`;
          setAttachments(prev => [...prev, { name: file.name, size: file.size, kind: 'document', error: detail }].slice(0, MAX_ATTACHMENTS));
          toast.error(detail);
        }
      }
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = '';
    }
  };

  const decide = async (aid, decision) => {
    try {
      const res = await axios.post(`${API}/mi/actions/${aid}/${decision}`, {}, auth());
      setMessages(prev => prev.map(m => ({ ...m, actions: (m.actions || []).map(a => a.id === aid ? { ...a, ...res.data } : a) })));
      setPendingActions(prev => prev.filter(a => a.id !== aid));
      refreshTasks();
      if (res.data.status === 'error') toast.error(res.data.result); else toast.success(res.data.result);
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Erro ao executar ação');
    }
  };

  const loadConvs = useCallback(async () => {
    try { setConvs((await axios.get(`${API}/mi/conversations`, auth())).data); } catch { /* ignore */ }
  }, [auth]);

  // --- Avisos fixados -----------------------------------------------------
  const persistNoticesCollapsed = useCallback((collapsed) => {
    setNoticesCollapsed(collapsed);
    try { localStorage.setItem(noticesPrefKey, collapsed ? '1' : '0'); }
    catch { /* cache local é só reforço */ }
    axios.put(`${API}/mi/notices/prefs`, { collapsed }, auth())
      .catch(() => { /* estado local já aplicado */ });
  }, [auth, noticesPrefKey]);

  const applyNotices = useCallback((data) => {
    const rows = data?.notices || [];
    if (!noticesInitRef.current) {
      // Primeira carga: vale o estado lembrado do usuário no backend.
      noticesInitRef.current = true;
      if (typeof data?.collapsed === 'boolean') {
        setNoticesCollapsed(data.collapsed);
        try {
          localStorage.setItem(noticesPrefKey, data.collapsed ? '1' : '0');
        } catch { /* ignore */ }
      }
    } else if (shouldReopenNotices({
      knownIds: knownNoticeIdsRef.current, notices: rows,
      collapsed: noticesCollapsedRef.current, initialized: true,
    })) {
      // Aviso novo com o bloco recolhido: reabre para não passar batido.
      persistNoticesCollapsed(false);
    }
    knownNoticeIdsRef.current = new Set(rows.map(n => n.id));
    setNotices(rows);
  }, [noticesPrefKey, persistNoticesCollapsed]);

  const refreshNotices = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/mi/notices`, auth());
      applyNotices(res.data);
    } catch { /* avisos são reforço; não quebram o chat */ }
  }, [auth, applyNotices]);

  useEffect(() => {
    refreshNotices();
    const timer = setInterval(refreshNotices, 15000);
    return () => clearInterval(timer);
  }, [refreshNotices]);

  const noticeAction = async (notice, action) => {
    // Otimista para dispensar/concluir; o backend confirma a lista.
    if (action !== 'read') {
      setNotices(prev => prev.filter(n => n.id !== notice.id));
    } else {
      setNotices(prev => prev.map(n => (n.id === notice.id
        ? { ...n, status: 'read', unread: false } : n)));
    }
    try {
      const res = await axios.post(
        `${API}/mi/notices/${encodeURIComponent(notice.id)}/${action}`,
        {}, auth());
      applyNotices(res.data);
    } catch {
      toast.error('Não consegui atualizar o aviso.');
      refreshNotices();
    }
  };

  const readAllNotices = async () => {
    setNotices(prev => prev.map(n => ({ ...n, status: 'read', unread: false })));
    try {
      const res = await axios.post(`${API}/mi/notices/read-all`, {}, auth());
      applyNotices(res.data);
    } catch {
      toast.error('Não consegui marcar os avisos como lidos.');
      refreshNotices();
    }
  };

  const refreshAgent = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/mi-local-agent/status`, auth());
      setAgentStatus(res.data);
    } catch {
      setAgentStatus({ connected: false, devices: [] });
    }
  }, [auth]);

  const createPairingCode = async () => {
    try {
      const res = await axios.post(`${API}/mi-local-agent/pairing-code`, {}, auth());
      setPairCode(res.data.code);
      toast.success("Código gerado. Informe-o na janela de pareamento do agente Windows.");
      refreshAgent();
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Não foi possível gerar o código.");
    }
  };

  const revokeAgentDevice = async (deviceId) => {
    try {
      await axios.post(`${API}/mi-local-agent/revoke/${deviceId}`, {}, auth());
      toast.success("Computador revogado.");
      refreshAgent();
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Não foi possível revogar o computador.");
    }
  };

  const decideAgentSafety = async (taskId, decision) => {
    try {
      const editedText = decision === 'approve' ? whatsappEditedTexts.get(taskId) : undefined;
      await axios.post(`${API}/mi-local-agent/tasks/${taskId}/safety-decision`,
        editedText !== undefined ? { edited_text: editedText } : null, {
        ...auth(), params: { decision }
      });
      whatsappEditedTexts.delete(taskId);
      toast.success(decision === "approve" ? "Etapa autorizada. O agente retomará a tarefa." : "Etapa negada. A tarefa foi pausada.");
      refreshAgent(); refreshTasks();
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Não foi possível registrar a decisão.");
    }
  };

  // Retoma tarefa pausada esperando login manual ("Já entrei, continuar").
  const continueAgentTask = async (taskId) => {
    try {
      await axios.post(`${API}/mi-local-agent/tasks/${taskId}/continue`, {}, auth());
      toast.success('Login confirmado. A MI vai continuar a tarefa.');
      refreshAgent();
      return true;
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível continuar a tarefa.');
      refreshAgent();
      return false;
    }
  };

  // Finalizar/descartar tarefa pendente: encerra sem fechar o navegador.
  const finishAgentTask = async (taskId) => {
    if (!window.confirm('Finalizar esta tarefa pendente? Ela será descartada e você poderá pedir outra. O navegador da MI continua aberto e logado.')) return false;
    try {
      const res = await axios.post(`${API}/mi-local-agent/tasks/${taskId}/finish`, {}, auth());
      toast.success(res.data?.message || 'Tarefa finalizada. O navegador continua aberto.');
      refreshAgent();
      return true;
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível finalizar a tarefa.');
      refreshAgent();
      return false;
    }
  };

  // Pausar/continuar/finalizar tarefa de chat (só ela; as outras e o
  // navegador seguem intactos).
  const chatTaskAction = async (taskId, action) => {
    try {
      const res = await axios.post(`${API}/mi/tasks/${taskId}/${action}`, {}, auth());
      const task = res.data?.task;
      if (task) updateRun(taskId, { status: task.status,
        queue_position: task.queue_position, executor: task.executor });
      if (action === 'finish') removeRun(taskId);
      toast.success(action === 'pause' ? 'Tarefa pausada — progresso salvo.'
        : action === 'resume' ? 'Continuando de onde parou.'
        : 'Tarefa finalizada. As outras continuam.');
      refreshTasks();
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível atualizar a tarefa.');
      refreshTasks();
    }
  };
  const pauseChatTask = (taskId) => chatTaskAction(taskId, 'pause');
  const resumeChatTask = (taskId) => chatTaskAction(taskId, 'resume');
  const finishChatTask = (taskId) => chatTaskAction(taskId, 'finish');

  // Atalho WhatsApp Web: abre na janela persistente do PC local.
  const connectWhatsApp = async () => {
    try {
      const res = await axios.post(`${API}/mi-local-agent/whatsapp/connect`, {}, auth());
      toast.success(res.data?.message || 'Abrindo o WhatsApp Web na janela da MI.');
      refreshAgent();
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Não foi possível abrir o WhatsApp Web.');
      refreshAgent();
    }
  };

  const downloadLocalAgent = async () => {
    try {
      const res = await axios.get(`${API}/mi-local-agent/package.zip`, { ...auth(), responseType: "blob" });
      const url = URL.createObjectURL(res.data);
      const a = document.createElement("a");
      a.href = url;
      a.download = "mi-local-agent-windows.zip";
      a.click();
      URL.revokeObjectURL(url);
      toast.success("Pacote baixado. Extraia e execute setup.bat uma única vez, sem administrador, para instalar no seu perfil e ativar a inicialização automática.");
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Não foi possível baixar o agente.");
    }
  };

  useEffect(() => { loadConvs(); }, [loadConvs]);

  // --- Sincronização com a chamada global ---------------------------------
  // A chamada de voz é amarrada à conversa aberta nesta tela. Abrir a MI
  // NÃO readota a última conversa: começa em chat novo, e iniciar a voz
  // aqui começa contexto novo automaticamente. Só uma chamada já em
  // andamento traz a conversa dela para a tela.
  const convTouchedRef = useRef(false); // usuário já escolheu/criou conversa
  const callAdoptedRef = useRef(false);
  useEffect(() => {
    if (callAdoptedRef.current || convTouchedRef.current) return;
    if (!call.callOpen) return;
    const cid = call.conversationId;
    callAdoptedRef.current = true;
    if (!cid || activeIdRef.current) return;
    setActiveId(cid);
    axios.get(`${API}/mi/conversations/${cid}/messages`, auth())
      .then(res => setMessages(res.data))
      .catch(() => { setActiveId(null); });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [call.callOpen, call.conversationId]);

  // Registra a conversa ativa no provedor desde a montagem (null = chat
  // novo), para a voz iniciar vinculada ao que está aberto. Com chamada
  // em andamento, quem manda é o vínculo dela até a tela adotá-lo.
  useEffect(() => {
    if (call.callOpen && !callAdoptedRef.current) return;
    call.registerConversation(activeId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeId, call.callOpen]);

  // Mensagens da chamada entram no histórico em tempo real enquanto esta
  // tela está montada (sem duplicar: dedup por id).
  useEffect(() => call.subscribeMessages(({ type, message, conversationId: cid }) => {
    if (type === 'conversation-reset') {
      // Botão "nova conversa" da chamada: o chat aberto recomeça junto.
      convTouchedRef.current = true;
      setActiveId(null);
      activeIdRef.current = null;
      setMessages([]);
      return;
    }
    const current = activeIdRef.current;
    if (cid && current && String(cid) !== String(current)) return; // outra conversa aberta
    if (cid && !current) setActiveId(cid);
    setMessages(prev => (prev.some(m => m.id === message.id) ? prev : [...prev, message]));
    if (message.role === 'assistant') loadConvs();
  }), [call, loadConvs]);

  // Contexto recente da tela de chamada = fim do histórico desta conversa.
  useEffect(() => {
    if (activeId && call.conversationId && String(activeId) === String(call.conversationId)) {
      call.seedCallMessages(messages);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messages, activeId, call.callOpen]);

  // Frente 1: envio digitado NÃO bloqueia a fala (e vice-versa) — o
  // backend encaixa como steering, tarefa paralela ou resposta rápida.
  useEffect(() => {
    call.setTypedBusy(false);
  }, [call]);

  const localTaskIdsKey = [...new Set(messages.flatMap(m => (m.actions || [])
    .filter(a => a.task_id && a.task_id !== a.run_id)
    .map(a => a.task_id)))].join("|");
  useEffect(() => {
    if (!localTaskIdsKey) return undefined;
    let active = true;
    let timer;
    const pollTasks = async () => {
      const rows = await Promise.all(localTaskIdsKey.split("|").map(async id => {
        try { return [id, (await axios.get(`${API}/mi-local-agent/tasks/${id}`, auth())).data]; }
        catch { return [id, null]; }
      }));
      if (!active) return;
      const updates = Object.fromEntries(rows.filter(([, data]) => data).map(([id, data]) => [id, data]));
      setMessages(prev => prev.map(m => ({ ...m, actions: (m.actions || []).map(a => updates[a.task_id] ? { ...a, task_progress: updates[a.task_id] } : a) })));
      const terminal = rows.length > 0 && rows.every(([, data]) => data && ["done", "error", "paused"].includes(data.status));
      if (terminal) {
        if (timer) clearInterval(timer);
        if (activeId) {
          try {
            const fresh = (await axios.get(`${API}/mi/conversations/${activeId}/messages`, auth())).data;
            if (active) setMessages(prev => {
              const prior = new Map(prev.map(m => [m.id, m]));
              return fresh.map(m => ({ ...m, actions: (m.actions || []).map(a => {
                const oldAction = (prior.get(m.id)?.actions || []).find(x => x.id === a.id);
                return oldAction?.task_progress ? { ...a, task_progress: oldAction.task_progress } : a;
              }) }));
            });
          } catch { /* a atualização da conversa pode ser repetida ao reabrir */ }
        }
      }
    };
    pollTasks();
    timer = setInterval(pollTasks, 5000);
    return () => { active = false; if (timer) clearInterval(timer); };
  }, [localTaskIdsKey, activeId, auth]);

  const refreshTasks = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/mi/tasks`, auth());
      setBgTasks(res.data?.tasks || []);
      if (res.data?.limit) setTasksLimit(res.data.limit);
    } catch { /* tarefas são informativas; não quebram o chat */ }
    try {
      // Cartões pendentes duráveis: sobrevivem a reload/troca de
      // conversa e ficam visíveis até confirmar/recusar.
      const res = await axios.get(`${API}/mi/actions/pending`, auth());
      setPendingActions(res.data?.actions || []);
    } catch { /* pendentes são informativos; não quebram o chat */ }
  }, [auth]);

  useEffect(() => {
    refreshAgent();
    refreshTasks();
    const timer = setInterval(() => { refreshAgent(); refreshTasks(); }, 5000);
    return () => clearInterval(timer);
  }, [refreshAgent, refreshTasks]);
  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth' }); }, [messages, runs]);

  const selectConv = async (id) => {
    convTouchedRef.current = true;
    call.endCall();
    call.registerConversation(id);
    setActiveId(id);
    try { setMessages((await axios.get(`${API}/mi/conversations/${id}/messages`, auth())).data); }
    catch { toast.error('Erro ao carregar conversa'); }
  };

  const newConv = () => { convTouchedRef.current = true; call.endCall(); call.registerConversation(null); setActiveId(null); setMessages([]); };

  const deleteConv = async (id) => {
    await axios.delete(`${API}/mi/conversations/${id}`, auth()).catch(() => {});
    if (call.conversationId && String(id) === String(call.conversationId)) call.registerConversation(null);
    if (id === activeId) newConv();
    loadConvs();
  };

  // Frente 1: enviar NUNCA espera tarefa rodando. Cada envio é uma
  // execução própria (cartão próprio); o backend decide se a mensagem
  // é complemento (steering), tarefa paralela ou pergunta rápida.
  const send = async (text) => {
    convTouchedRef.current = true;
    const msg = (text ?? input).trim();
    if (!msg && attachments.length === 0) return null;
    setInput('');
    const atts = attachments;
    setAttachments([]);
    const requestId = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    // Conversa nova: gera o id já aqui para envios paralelos caírem
    // todos na mesma conversa.
    let convId = activeIdRef.current;
    if (!convId) {
      convId = (window.crypto?.randomUUID
        ? window.crypto.randomUUID()
        : `conv-${Date.now()}-${Math.random().toString(36).slice(2)}`);
      setActiveId(convId);
      activeIdRef.current = convId;
      call.registerConversation(convId);
    }
    setRuns(prev => ({ ...prev, [requestId]: {
      id: requestId, conversationId: convId, title: msg.slice(0, 80),
      confirmation: '', streamText: '', status: 'running', kind: 'simple',
      queue_position: 0, executor: null, error: null,
      progress: { id: requestId, status: 'running', events: [] },
    } }));
    setMessages(prev => [...prev, { id: `tmp-${requestId}`, role: 'user', content: msg || `(${atts.length} arquivo(s) anexado(s))`, attachments: atts }]);
    try {
      const streamed = await tryStreamChat(msg, requestId, atts, convId);
      if (streamed) { loadConvs(); return streamed; }
      const res = await axios.post(`${API}/mi/chat`, { message: msg, conversation_id: convId, request_id: requestId, attachments: atts }, auth());
      if (res.data.message?.confirmation) {
        setMessages(prev => (prev.some(m => m.id === res.data.message.confirmation_id)
          ? prev
          : [...prev, { id: res.data.message.confirmation_id,
              role: 'assistant', kind: 'confirmation',
              content: res.data.message.confirmation,
              task_id: requestId, task_title: res.data.message.task_title }]));
      }
      setMessages(prev => (prev.some(m => m.id === res.data.message?.id)
        ? prev : [...prev, res.data.message]));
      loadConvs();
      return { content: res.data.message?.content || '', actions: res.data.message?.actions || [] };
    } catch (e) {
      const detail = e?.response?.data?.detail || e?.message || 'Erro ao falar com a Mi';
      updateRun(requestId, run => ({ status: 'error', error: String(detail),
        progress: { ...run.progress, status: 'error',
          events: [...(run.progress?.events || []),
            { stage: 'error', label: 'Solicitação interrompida',
              detail: String(detail).slice(0, 220),
              at: new Date().toISOString() }] } }));
      toast.error(detail);
      return null;
    } finally {
      refreshTasks();
    }
  };

  // Acompanha uma execução pelo servidor até terminar (pausa enquanto a tela está oculta).
  const recoverRun = async (requestId) => {
    const started = Date.now();
    while (Date.now() - started < 15 * 60 * 1000) {
      if (document.hidden) {
        await new Promise(r => { const on = () => { document.removeEventListener('visibilitychange', on); r(); }; document.addEventListener('visibilitychange', on); });
      }
      try {
        const { data: p } = await axios.get(`${API}/mi/progress/${requestId}`, auth());
        if (p?.status === 'completed' && p.conversation_id) {
          const { data: list } = await axios.get(`${API}/mi/conversations/${p.conversation_id}/messages`, auth());
          // Pronto só com a resposta final desta tarefa (a confirmação
          // prévia não conta como conclusão).
          const finals = list.filter(m => m.role === 'assistant'
            && m.kind !== 'confirmation'
            && (!m.task_id || String(m.task_id) === String(requestId)
                || m.kind === 'steering' || m.kind === 'status'
                || m.kind === 'clarification'));
          const last = finals[finals.length - 1];
          if (last) return { conversation_id: p.conversation_id, message: last };
        }
        if (p?.status === 'error' || p?.status === 'cancelled') {
          const err = new Error(p.label || 'A MI não conseguiu concluir.');
          err.final = true;
          throw err;
        }
      } catch (e) {
        if (e?.final) throw e;
      }
      await new Promise(r => setTimeout(r, 2000));
    }
    throw new Error('A MI ainda está trabalhando — o resultado aparece no chat e por notificação.');
  };

  const tryStreamChat = async (msg, requestId, atts = [], convId = null) => {
    let response;
    try {
      response = await fetch(`${API}/mi/chat/stream`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ message: msg, conversation_id: convId, request_id: requestId, attachments: atts }),
      });
    } catch { return null; }
    if (response.status === 409) return null;
    if (!response.ok || !response.body) throw new Error('Erro ao falar com a Mi');
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let completed = null;
    let failed = null;
    let broken = false;
    for (;;) {
      let chunkRead;
      try { chunkRead = await reader.read(); } catch { broken = true; break; }
      const { done, value } = chunkRead;
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split('\n\n');
      buffer = chunks.pop() || '';
      for (const chunk of chunks) {
        const eventLine = chunk.split('\n').find(l => l.startsWith('event:'));
        const dataLine = chunk.split('\n').find(l => l.startsWith('data:'));
        if (!dataLine) continue;
        const data = JSON.parse(dataLine.slice(5).trim());
        const event = eventLine ? eventLine.slice(6).trim() : '';
        if (event === 'run.presentation') {
          updateRun(requestId, { kind: data.kind || 'simple' });
        }
        else if (event === 'task.confirmation') {
          // Primeiro texto visível: confirmação de entendimento, antes
          // de qualquer ferramenta. Entra no histórico na hora.
          updateRun(requestId, { title: data.title || undefined, kind: 'task',
            confirmation: data.text || '', status: data.status || 'running',
            queue_position: data.queue_position || 0,
            executor: data.executor || null });
          if (data.message
            && String(activeIdRef.current) === String(convId)) {
            setMessages(prev => (prev.some(m => m.id === data.message.id)
              ? prev : [...prev, data.message]));
          }
          refreshTasks();
        }
        else if (event === 'task.steering') {
          updateRun(requestId, { confirmation: data.text || '',
            title: data.task_title || undefined });
          refreshTasks();
        }
        else if (event === 'task.updated') {
          updateRun(requestId, { status: data.task?.status || 'completed',
            queue_position: data.task?.queue_position || 0,
            executor: data.task?.executor || null });
          refreshTasks();
        }
        else if (event === 'approval.required') {
          refreshTasks();
        }
        else if (event === 'text.delta') {
          updateRun(requestId, run => ({
            streamText: run.streamText + (data.text || '') }));
        }
        else if (event === 'status' || event === 'tool.started' || event === 'tool.finished') {
          const label = data.label || (event === 'tool.started' ? `Consultando ${data.name || 'o sistema'}…` : null);
          if (label) updateRun(requestId, run => (run.kind !== 'task' ? run : {
            queue_position: data.queue_position ?? run.queue_position,
            executor: data.executor ?? run.executor,
            progress: { ...(run.progress || {}), id: requestId,
              status: run.status === 'queued' ? 'queued' : 'running', label,
              events: [...(run.progress?.events || []),
                { stage: event, label, detail: data.detail || '',
                  at: new Date().toISOString() }].slice(-40) } }));
        }
        else if (event === 'run.completed') completed = data;
        else if (event === 'run.failed') failed = data.cancelled ? 'Solicitação cancelada.' : (data.detail || 'Erro ao falar com a Mi');
      }
    }
    if (failed) throw new Error(failed);
    if (!completed) {
      updateRun(requestId, run => ({ progress: { ...run.progress,
        status: 'running',
        label: broken ? 'Reconectando… a MI continua trabalhando'
          : 'Aguardando a MI concluir…' } }));
      completed = await recoverRun(requestId);
    }
    if (completed.conversation_id
        && String(completed.conversation_id) === String(activeIdRef.current)) {
      setMessages(prev => (prev.some(m => m.id === completed.message?.id)
        ? prev : [...prev, completed.message]));
    }
    removeRun(requestId);
    refreshTasks();
    return { content: completed.message?.content || '', actions: completed.message?.actions || [] };
  };

  const bgSummary = summarizeTasks(bgTasks);
  const approvalsCount = (agentStatus?.pending_approvals || []).length;
  const activeRuns = Object.values(runs).filter(run =>
    !activeId || String(run.conversationId) === String(activeId));

  return (
    <DashboardLayout>
      <div className="relative flex h-[calc(100dvh-8rem)] lg:h-[calc(100dvh-10rem)] min-h-[420px] rounded-xl border border-gray-200 overflow-hidden bg-gray-50" data-testid="mi-page">
        {(histOpen || toolsOpen) && (
          <div className="md:hidden absolute inset-0 z-20 bg-black/30"
            onClick={() => { setHistOpen(false); setToolsOpen(false); }}
            data-testid="mi-drawer-backdrop" />
        )}
        <ConversationList convs={convs} activeId={activeId} open={histOpen}
          onClose={() => setHistOpen(false)}
          onSelect={(id) => { if (window.innerWidth < 768) setHistOpen(false); selectConv(id); }}
          onNew={() => { if (window.innerWidth < 768) setHistOpen(false); newConv(); }}
          onDelete={deleteConv} />
        <section className="flex-1 flex flex-col min-w-0 min-h-0" data-testid="mi-chat-main">
          <div className="relative p-2 border-b border-gray-200 bg-white flex items-center gap-2 shrink-0">
            <button onClick={() => setHistOpen(o => !o)} aria-expanded={histOpen}
              className="flex items-center gap-1.5 text-xs font-medium px-2 py-1.5 rounded-md border border-gray-200" style={{ color: NAVY }}
              data-testid="mi-history-toggle-btn"><PanelLeft size={14} /> <span className="hidden sm:inline">Conversas</span> ({convs.length})</button>
            <span className="flex-1" />
            <button type="button" onClick={toggleVoice} aria-pressed={voiceOpen}
              aria-label="Ligar para a MI (chamada de voz)"
              title="Chamada de voz com a MI — contínua, encerre no botão de desligar"
              className="absolute left-1/2 top-1/2 z-10 -translate-x-1/2 -translate-y-1/2 rounded-full shadow-md transition-transform hover:scale-105 active:scale-95"
              data-testid="mi-header-avatar-btn">
              <span className="sr-only">MI</span>
              <MiAvatar size={40} status={voice.status} level={call.audioLevel} />
            </button>
            <div className="ml-auto flex items-center gap-2">
              {(bgSummary.active > 0 || approvalsCount > 0) && (
                <button onClick={() => setToolsOpen(true)}
                  className="flex items-center gap-1.5 text-xs font-medium px-2 py-1.5 rounded-md border border-blue-200 bg-blue-50 text-blue-900"
                  data-testid="mi-background-indicator">
                  <Loader2 size={13} className={bgSummary.running > 0 ? 'animate-spin' : ''} />
                  {approvalsCount + bgSummary.needsUser > 0
                    ? `${approvalsCount + bgSummary.needsUser} aguardando você`
                    : `${bgSummary.active} em segundo plano`}
                </button>
              )}
              <button onClick={connectWhatsApp} className="hidden sm:flex items-center gap-1.5 text-xs font-medium px-2 py-1.5 rounded-md border border-green-200 text-green-800 hover:border-green-500" data-testid="mi-whatsapp-open-top-btn"><MessageCircle size={14} /> WhatsApp Web{agentStatus?.whatsapp?.state === 'connected' ? ' · conectado' : agentStatus?.whatsapp?.state === 'awaiting_qr' ? ' · aguardando QR' : ''}</button>
              <button onClick={() => setToolsOpen(o => !o)} aria-expanded={toolsOpen}
                className="flex items-center gap-1.5 text-xs font-medium px-2 py-1.5 rounded-md border border-gray-200 hover:border-gray-400" style={{ color: NAVY }}
                data-testid="mi-tools-toggle-btn"><SlidersHorizontal size={14} /> Ferramentas</button>
              <button onClick={newConv} className="md:hidden flex items-center gap-1 text-xs font-medium" style={{ color: NAVY }} data-testid="mi-new-conversation-mobile-btn"><Plus size={14} /> Nova</button>
            </div>
          </div>
          <div className="px-4 pt-2 max-w-3xl mx-auto w-full"><SyncProgress /></div>
          <PinnedNotices notices={notices} collapsed={noticesCollapsed}
            onToggle={() => persistNoticesCollapsed(!noticesCollapsed)}
            onRead={(notice) => noticeAction(notice, 'read')}
            onDismiss={(notice) => noticeAction(notice, 'dismiss')}
            onDone={(notice) => noticeAction(notice, 'done')}
            onReadAll={readAllNotices}
            onSuggested={(notice, prompt) => {
              if (notice.unread) noticeAction(notice, 'read');
              send(prompt);
            }} />
          <div className="flex-1 min-h-0 overflow-y-auto px-4 py-6" data-testid="mi-messages" aria-label="Histórico da conversa">
            {messages.length === 0 && activeRuns.length === 0 ? <EmptyState onPick={send} onVoice={toggleVoice} voiceStatus={voice.status} audioLevel={call.audioLevel} /> : (
              <div className="max-w-3xl mx-auto space-y-5">
                {messages.map(m => (
                  <Bubble key={m.id} m={m} onDecide={decide}
                    onSuggested={(prompt) => send(prompt)}
                    onOpenMemory={() => setToolsOpen(true)} />
                ))}
                {activeRuns.map(run => (
                  <div key={run.id} className="flex gap-3"
                    data-testid={`mi-run-card-${run.id}`}>
                    <MiAvatar size={32} status={VOICE_STATUS.THINKING} />
                    <div className="max-w-[80%] rounded-2xl px-4 py-3 bg-white border border-gray-200 rounded-bl-sm text-gray-800">
                      {run.kind === 'task' && (<>
                      <p className="text-xs font-semibold text-gray-800"
                        data-testid={`mi-run-title-${run.id}`}>{run.title}</p>
                      <p className="text-[11px] text-gray-500"
                        data-testid={`mi-run-meta-${run.id}`}>
                        {taskCardMeta({ status: run.status,
                          queue_position: run.queue_position,
                          executor: run.executor,
                          label: run.progress?.label })}
                      </p>
                      </>)}
                      {run.streamText ? <MessageBody content={run.streamText} /> : (
                        <p className="flex items-center gap-2 text-sm text-gray-500">
                          <Loader2 size={15} className="animate-spin" style={{ color: RED }} />
                          {run.status === 'queued'
                            ? `Na fila (posição ${run.queue_position}) — pode mandar outra mensagem.`
                            : run.status === 'paused'
                              ? 'Pausada — progresso salvo.'
                              : run.confirmation
                                ? 'Trabalhando… pode mandar outra mensagem.'
                                : 'Pensando…'}
                        </p>
                      )}
                      {run.error && (
                        <p className="mt-1 text-xs text-red-600">{run.error}</p>
                      )}
                      {run.kind === 'task' && run.progress?.events?.length > 0 && (
                        <ProgressTimeline progress={run.progress} compact collapsed />
                      )}
                      {run.kind === 'task' && (
                      <p className="mt-2 text-[11px] text-gray-500" data-testid="mi-background-note">
                        Pode fechar a tela ou mandar outra mensagem: continua em segundo plano e avisa no chat e por notificação.
                      </p>
                      )}
                      {run.kind === 'task' && (
                      <div className="mt-1 flex flex-wrap gap-2">
                        {run.status === 'running' || run.status === 'queued' ? (
                          <button type="button" onClick={() => pauseChatTask(run.id)}
                            className="text-xs font-medium text-gray-500 hover:text-gray-800"
                            data-testid={`mi-run-pause-${run.id}`}>Pausar</button>
                        ) : null}
                        {run.status === 'paused' && (
                          <button type="button" onClick={() => resumeChatTask(run.id)}
                            className="text-xs font-medium" style={{ color: NAVY }}
                            data-testid={`mi-run-resume-${run.id}`}>Continuar de onde parou</button>
                        )}
                        {run.status !== 'error' ? (
                          <button type="button" onClick={() => finishChatTask(run.id)}
                            className="text-xs font-medium text-gray-500 hover:text-red-600"
                            data-testid={`mi-run-finish-${run.id}`}>Finalizar tarefa</button>
                        ) : (
                          <button type="button" onClick={() => removeRun(run.id)}
                            className="text-xs font-medium text-gray-500 hover:text-gray-800"
                            data-testid={`mi-run-close-${run.id}`}>Fechar</button>
                        )}
                      </div>
                      )}
                    </div>
                  </div>
                ))}
                {call.voiceSending && (
                  <div className="flex gap-3" data-testid="mi-thinking">
                    <MiAvatar size={32} status={VOICE_STATUS.THINKING} />
                    <div className="max-w-[80%] rounded-2xl px-4 py-3 bg-white border border-gray-200 rounded-bl-sm text-gray-800">
                      {call.streamText ? <MessageBody content={call.streamText} /> : (
                        <p className="flex items-center gap-2 text-sm text-gray-500"><Loader2 size={15} className="animate-spin" style={{ color: RED }} /> Pensando…</p>
                      )}
                      <button type="button" data-testid="mi-cancel-btn"
                        onClick={() => call.cancelVoiceSend()}
                        className="mt-1 text-xs font-medium text-gray-500 hover:text-red-600">Cancelar</button>
                    </div>
                  </div>
                )}
                <div ref={endRef} />
              </div>
            )}
          </div>
          {pendingActions.length > 0 && (
            <div className="mx-3 mb-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 shrink-0"
              data-testid="mi-pending-actions">
              <p className="text-xs font-semibold text-amber-900">
                Aguardando sua confirmação ({pendingActions.length})
              </p>
              {pendingActions.map(a => (
                <div key={a.id} className="mt-1 flex flex-wrap items-center gap-2">
                  <p className="text-xs text-amber-900 flex-1 min-w-[180px]">{a.summary}</p>
                  <button type="button" onClick={() => decide(a.id, 'confirm')}
                    className="rounded px-2 py-1 text-[11px] text-white" style={{ background: NAVY }}
                    data-testid={`mi-pending-action-confirm-${a.id}`}>Confirmar</button>
                  <button type="button" onClick={() => decide(a.id, 'cancel')}
                    className="rounded border border-gray-300 bg-white px-2 py-1 text-[11px] text-gray-700"
                    data-testid={`mi-pending-action-cancel-${a.id}`}>Cancelar</button>
                </div>
              ))}
            </div>
          )}
          {[...(agentStatus?.resumable_tasks || []),
            ...(agentStatus?.waiting_user || [])].slice(0, 1).map(task => (
            <div key={task.id} className="mx-3 mb-2 rounded-lg border border-blue-200 bg-blue-50 px-3 py-2 flex flex-wrap items-center gap-2 shrink-0"
              data-testid="mi-pending-task-banner">
              <p className="text-xs text-blue-900 flex-1 min-w-[180px]">
                Tarefa pendente{task.checkpoint?.progress ? ` (${task.checkpoint.progress})` : ''}: {(task.summary || task.task || '').slice(0, 120)}
              </p>
              <button type="button" onClick={() => continueAgentTask(task.id)}
                className="rounded px-2 py-1 text-[11px] text-white" style={{ background: NAVY }}
                data-testid="mi-pending-continue-btn">Continuar de onde parou</button>
              <button type="button" onClick={() => finishAgentTask(task.id)}
                className="rounded border border-gray-300 bg-white px-2 py-1 text-[11px] text-gray-700"
                data-testid="mi-pending-finish-btn">Finalizar tarefa</button>
            </div>
          ))}
          <form onSubmit={(e) => { e.preventDefault(); send(); }}
            onDragOver={e => e.preventDefault()}
            onDrop={e => { e.preventDefault(); uploadFiles(e.dataTransfer?.files); }}
            className="p-3 border-t border-gray-200 bg-white shrink-0" data-testid="mi-composer">
            {attachments.length > 0 && (
              <div className="max-w-3xl mx-auto mb-2 space-y-1" data-testid="mi-attachments-list">
                <p className="text-[11px] text-gray-500" data-testid="mi-attachments-counter">
                  {attachments.length}/10 arquivo(s) — a MI lê todos
                </p>
                {attachments.map((a, i) => (
                  <div key={i} className="flex items-center gap-2 text-xs text-gray-600" data-testid="mi-attachment-chip">
                    {a.kind === 'image' ? <Camera size={12} /> : <Paperclip size={12} />}
                    <span className="truncate">{a.name}</span>
                    {a.size ? <span className="text-gray-400">({(a.size / 1024).toFixed(0)} KB)</span> : null}
                    {a.error ? <span className="text-amber-700">não lido: {a.error}</span> : null}
                    <button type="button" aria-label={`Remover ${a.name}`}
                      onClick={() => setAttachments(prev => prev.filter((_, j) => j !== i))}
                      className="text-gray-400 hover:text-red-600" data-testid="mi-attachment-remove"><X size={12} /></button>
                  </div>
                ))}
              </div>
            )}
            <div className="max-w-3xl mx-auto flex items-end gap-2 rounded-2xl border border-gray-300 px-3 py-2 focus-within:border-gray-500 transition-colors">
              <input ref={fileRef} type="file" multiple accept=".pdf,.docx,.xlsx,.txt,.csv,.md,.json,image/*" className="hidden" onChange={e => uploadFiles(e.target.files)} data-testid="mi-file-input" />
              <button type="button" onClick={() => fileRef.current?.click()} disabled={uploading} className="w-9 h-9 rounded-full flex items-center justify-center text-gray-500 hover:bg-gray-100 transition-colors shrink-0" data-testid="mi-attach-btn">
                {uploading ? <Loader2 size={16} className="animate-spin" /> : <Paperclip size={16} />}
              </button>
              <textarea
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } }}
                onPaste={e => { const f = e.clipboardData?.files; if (f?.length) { e.preventDefault(); uploadFiles(f); } }}
                rows={1}
                placeholder={activeRuns.length ? "Pode mandar outra mensagem — a MI encaixa…" : "Pergunte à Mi…"}
                title="Anexe até 10 arquivos (PDF, DOCX, XLSX, CSV, imagem)"
                className="flex-1 min-w-0 resize-none outline-none text-sm max-h-40 py-1.5 bg-transparent"
                data-testid="mi-input"
              />
              <button
                type="button"
                onClick={toggleVoice}
                aria-pressed={voiceOpen}
                aria-label="Conversar por voz com a MI"
                title={!voiceCaps.recognition
                  ? 'Voz não suportada neste navegador (use Chrome ou Edge)'
                  : 'Conversar por voz (contínua; encerre no X). Só a transcrição é enviada.'}
                className={`w-9 h-9 rounded-full flex items-center justify-center transition-colors shrink-0 ${voice.status === VOICE_STATUS.LISTENING ? 'text-white animate-pulse' : voice.status === VOICE_STATUS.SPEAKING || voice.status === VOICE_STATUS.THINKING ? 'text-white' : 'text-gray-500 hover:bg-gray-100'} ${!voiceCaps.recognition ? 'opacity-40' : ''}`}
                style={voice.status === VOICE_STATUS.LISTENING ? { background: RED } : voice.status === VOICE_STATUS.SPEAKING || voice.status === VOICE_STATUS.THINKING ? { background: NAVY } : undefined}
                data-testid="mi-voice-btn"
              >
                {voice.status === VOICE_STATUS.SPEAKING ? <Volume2 size={16} /> : voice.status === VOICE_STATUS.THINKING ? <Loader2 size={16} className="animate-spin" /> : <Mic size={16} />}
              </button>
              <button type="submit" disabled={!composerEnabled() || (!input.trim() && attachments.length === 0)} className="w-9 h-9 rounded-full flex items-center justify-center text-white disabled:opacity-40 transition-opacity shrink-0" style={{ background: RED }} data-testid="mi-send-btn">
                <Send size={16} />
              </button>
            </div>
            <div className="max-w-3xl mx-auto mt-1.5 text-[11px] text-gray-400 hidden sm:block" data-testid="mi-voice-status">
              {!voiceCaps.recognition
                ? 'Voz não suportada neste navegador — use o Chrome ou o Edge para falar com a MI. O chat por texto funciona normalmente.'
                : voiceOpen
                  ? `${VOICE_STATUS_LABEL[voice.status] || ''}${voice.interimTranscript ? ` “${voice.interimTranscript}”` : ''} — a chamada continua mesmo saindo desta tela; encerre no botão de desligar.`
                  : 'Microfone abre uma chamada de voz com a MI — fale por cima para interromper.'}
            </div>
          </form>
        </section>
        {toolsOpen && (
          <ToolsPanel auth={auth} agentStatus={agentStatus} pairCode={pairCode}
            bgTasks={bgTasks} tasksLimit={tasksLimit}
            onClose={() => setToolsOpen(false)} onPair={createPairingCode}
            onDownloadAgent={downloadLocalAgent} onRefreshAgent={refreshAgent}
            onSafetyDecision={decideAgentSafety} onRevokeDevice={revokeAgentDevice}
            onOpenVault={() => setVaultOpen(true)} onContinueTask={continueAgentTask}
            onFinishTask={finishAgentTask} onPauseChatTask={pauseChatTask}
            onResumeChatTask={resumeChatTask} onFinishChatTask={finishChatTask}
            onDecideAction={decide} onConnectWhatsApp={connectWhatsApp}
            onRefreshTasks={refreshTasks} />
        )}
      </div>
      {vaultOpen && (
        <VaultPanel auth={auth} onClose={() => setVaultOpen(false)}
          onContinueTask={continueAgentTask} onFinishTask={finishAgentTask} onRefreshAgent={refreshAgent} />
      )}
    </DashboardLayout>
  );
}
