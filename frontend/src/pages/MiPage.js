import React, { useEffect, useRef, useState, useCallback } from 'react';
import axios from 'axios';
import { toast } from 'sonner';
import { Plus, Send, Trash2, MessageSquare, Loader2, Sparkles, Paperclip, X, FileText, Check, Brain, Camera, Download, AlertCircle, Mic, Volume2 } from 'lucide-react';
import DashboardLayout from '../components/DashboardLayout';
import { useAuth } from '../context/AuthContext';
import {
  VOICE_STATUS, VOICE_STATUS_LABEL, createVoiceState, voiceReducer,
  voiceCapabilities, getRecognitionConstructor, extractTranscript,
  isLikelyEcho, isBargeIn, summarizeForSpeech, pickPtBrVoice,
  classifyRecognitionError, recognitionErrorMessage,
} from '../lib/miVoice';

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

const MessageBody = ({ content }) => (
  <div className="space-y-1.5 text-[15px] leading-relaxed break-words">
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

const Bubble = ({ m, onDecide }) => {
  const mine = m.role === 'user';
  return (
    <div className={`flex gap-3 ${mine ? 'justify-end' : ''}`} data-testid={`mi-message-${m.role}`}>
      {!mine && (
        <div className="w-8 h-8 rounded-full flex items-center justify-center text-white text-xs font-bold shrink-0" style={{ background: RED }}>Mi</div>
      )}
      <div
        className={`max-w-[80%] rounded-2xl px-4 py-3 ${mine ? 'text-white rounded-br-sm' : 'bg-white border border-gray-200 rounded-bl-sm text-gray-800'}`}
        style={mine ? { background: NAVY } : undefined}
      >
        <MessageBody content={m.content} />
        {m.progress?.length > 0 && <ProgressTimeline progress={{ events: m.progress, status: "completed" }} compact collapsed />}
        {m.attachment_name && <p className="mt-1 text-xs opacity-80 flex items-center gap-1"><Paperclip size={12} /> {m.attachment_name}</p>}
        {m.photo_ids?.length > 0 && <p className="mt-1 text-xs opacity-80 flex items-center gap-1"><Camera size={12} /> {m.photo_ids.length} foto(s)</p>}
        {(m.actions || []).map(a => <ActionCard key={a.id} a={a} onDecide={onDecide} />)}
      </div>
    </div>
  );
};

const ConversationList = ({ convs, activeId, onSelect, onNew, onDelete, mobileOpen, agentStatus, pairCode, onPair, onDownloadAgent, onRefreshAgent, onSafetyDecision, onRevokeDevice }) => (
  <aside className={`${mobileOpen ? 'flex absolute inset-y-0 left-0 z-30 shadow-xl' : 'hidden'} md:static md:shadow-none md:flex w-64 shrink-0 flex-col border-r border-gray-200 bg-white`} data-testid="mi-conversation-list">
    <div className="p-3">
      <button onClick={onNew} className="w-full flex items-center gap-2 px-3 py-2.5 rounded-lg text-white text-sm font-medium transition-opacity hover:opacity-90" style={{ background: NAVY }} data-testid="mi-new-conversation-btn">
        <Plus size={16} /> Nova conversa
      </button>
    </div>
    <div className="flex-1 overflow-y-auto px-2 pb-3 space-y-1">
      {convs.map(c => (
        <div key={c.id} className={`group flex items-center gap-2 px-3 py-2 rounded-lg cursor-pointer text-sm transition-colors ${c.id === activeId ? 'bg-gray-100 font-medium' : 'hover:bg-gray-50'}`}
          onClick={() => onSelect(c.id)} data-testid={`mi-conversation-${c.id}`}>
          <MessageSquare size={14} className="text-gray-400 shrink-0" />
          <span className="truncate flex-1 text-gray-700">{c.title}</span>
          <button onClick={(e) => { e.stopPropagation(); onDelete(c.id); }} className="opacity-0 group-hover:opacity-100 text-gray-400 hover:text-red-600 transition-opacity" data-testid={`mi-delete-${c.id}`}>
            <Trash2 size={14} />
          </button>
        </div>
      ))}
      {convs.length === 0 && <p className="text-xs text-gray-400 px-3 py-2">Nenhuma conversa ainda.</p>}
    </div>
    <div className="m-3 mt-0 rounded-lg border border-gray-200 p-3 space-y-2" data-testid="mi-local-agent-panel">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-semibold text-gray-800">Agente local MI</p>
        <span className={agentStatus?.connected ? "text-[10px] font-medium text-green-700" : "text-[10px] font-medium text-gray-500"}>
          {agentStatus?.connected ? "Conectado" : "Desconectado"}
        </span>
      </div>
      <p className="text-[11px] text-gray-500">Após a instalação única, funciona em segundo plano e não depende da aba do navegador.</p>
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
        <div key={device.id} className="border-t border-gray-100 pt-2 text-[10px] text-gray-500">
          {device.name} · {device.active ? "Ativo" : "Revogado"}
          {device.active && <button onClick={() => onRevokeDevice(device.id)} className="ml-2 text-red-600 underline">Revogar</button>}
        </div>
      ))}
      {(agentStatus?.pending_approvals || []).map(task => (
        <div key={task.id} className="border-t border-amber-200 pt-2 space-y-1" data-testid={`mi-agent-safety-${task.id}`}>
          <p className="text-[10px] font-semibold text-amber-800">Aprovação de segurança necessária</p>
          <p className="text-[10px] text-gray-600 line-clamp-2">{task.task}</p>
          <div className="flex gap-1">
            <button onClick={() => onSafetyDecision(task.id, "approve")} className="flex-1 rounded px-2 py-1 text-[10px] text-white" style={{ background: NAVY }}>Aprovar etapa</button>
            <button onClick={() => onSafetyDecision(task.id, "deny")} className="flex-1 rounded border border-gray-200 px-2 py-1 text-[10px] text-gray-600">Negar</button>
          </div>
        </div>
      ))}
    </div>
  </aside>
);

const EmptyState = ({ onPick }) => (
  <div className="h-full flex flex-col items-center justify-center text-center px-4" data-testid="mi-empty-state">
    <div className="w-14 h-14 rounded-2xl flex items-center justify-center text-white text-xl font-bold mb-4" style={{ background: RED }}>Mi</div>
    <h2 className="text-2xl font-semibold text-gray-900" style={{ fontFamily: 'Manrope, sans-serif' }}>Como posso ajudar?</h2>
    <p className="text-sm text-gray-500 mt-1">Pergunte sobre qualquer OS ou sobre os manuais técnicos.</p>
    <div className="grid gap-2 mt-6 w-full max-w-md">
      {SUGGESTIONS.map(s => (
        <button key={s} onClick={() => onPick(s)} className="text-left text-sm px-4 py-3 rounded-xl border border-gray-200 bg-white hover:border-gray-400 transition-colors flex items-center gap-2" data-testid="mi-suggestion-btn">
          <Sparkles size={14} style={{ color: RED }} /> {s}
        </button>
      ))}
    </div>
  </div>
);

export default function MiPage() {
  const { token } = useAuth();
  const auth = useCallback(() => ({ headers: { Authorization: `Bearer ${token}` } }), [token]);
  const [convs, setConvs] = useState([]);
  const [activeId, setActiveId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [progress, setProgress] = useState(null);
  const [progressRunId, setProgressRunId] = useState(null);
  const [streamText, setStreamText] = useState('');
  const [attachment, setAttachment] = useState(null);
  const [photos, setPhotos] = useState([]);
  const [uploading, setUploading] = useState(false);
  const [histOpen, setHistOpen] = useState(false);
  const [agentStatus, setAgentStatus] = useState({ connected: false, devices: [] });
  const [pairCode, setPairCode] = useState("");
  const fileRef = useRef(null);
  const endRef = useRef(null);

  // --- Conversa por voz ---------------------------------------------------
  // Estado/efeitos puros em lib/miVoice.js; aqui só executamos os efeitos
  // (microfone do navegador, síntese de voz, envio pelo fluxo normal).
  // Nenhum áudio é gravado ou enviado pela MI: só a transcrição em texto.
  // O microfone só abre quando o usuário ativa o modo voz.
  const [voiceCaps] = useState(() => (typeof window === 'undefined'
    ? { recognition: false, synthesis: false, supported: false }
    : voiceCapabilities(window)));
  const [voice, setVoice] = useState(() => createVoiceState());
  const voiceRef = useRef(voice);
  const recognitionRef = useRef(null);
  const recognitionActiveRef = useRef(false);
  const recognitionEndedAtRef = useRef(0);
  const restartTimerRef = useRef(null);
  const utteranceIdRef = useRef(0);
  const spokenTextRef = useRef('');
  const sendRef = useRef(null);
  const dispatchVoiceRef = useRef(null);
  const synthesisWarnedRef = useRef(false);

  const stopRecognition = useCallback(() => {
    if (restartTimerRef.current) { clearTimeout(restartTimerRef.current); restartTimerRef.current = null; }
    try { recognitionRef.current?.stop(); } catch { /* já parado */ }
  }, []);

  const cancelSpeech = useCallback(() => {
    utteranceIdRef.current += 1; // invalida onend da fala interrompida
    spokenTextRef.current = '';
    try { window.speechSynthesis?.cancel(); } catch { /* sem síntese */ }
  }, []);

  const startRecognition = useCallback(() => {
    const status = voiceRef.current.status;
    if (status !== VOICE_STATUS.LISTENING && status !== VOICE_STATUS.SPEAKING) return;
    if (recognitionActiveRef.current) return;
    // Evita loop apertado de reabertura após silêncio/erro do navegador.
    const sinceEnd = Date.now() - recognitionEndedAtRef.current;
    if (recognitionEndedAtRef.current && sinceEnd < 350) {
      if (restartTimerRef.current) clearTimeout(restartTimerRef.current);
      restartTimerRef.current = setTimeout(() => startRecognition(), 350 - sinceEnd);
      return;
    }
    const Recognition = getRecognitionConstructor(window);
    if (!Recognition) return;
    const recognition = new Recognition();
    recognition.lang = 'pt-BR';
    recognition.interimResults = true;
    recognition.continuous = false; // uma frase por sessão; reabrimos nós
    recognition.maxAlternatives = 1;
    recognition.onstart = () => { recognitionActiveRef.current = true; };
    recognition.onresult = (event) => {
      const { finalText, interimText } = extractTranscript(event);
      const current = voiceRef.current.status;
      if (current === VOICE_STATUS.SPEAKING) {
        // Ouvido de interrupção: ignora o eco da própria voz sintetizada.
        if (finalText && !isLikelyEcho(finalText, spokenTextRef.current)) {
          dispatchVoiceRef.current?.({ type: 'FINAL', text: finalText });
        } else if (interimText && isBargeIn(interimText, spokenTextRef.current)) {
          dispatchVoiceRef.current?.({ type: 'BARGE_IN' });
          dispatchVoiceRef.current?.({ type: 'INTERIM', text: interimText });
        }
        return;
      }
      if (current !== VOICE_STATUS.LISTENING) return;
      if (finalText) dispatchVoiceRef.current?.({ type: 'FINAL', text: finalText });
      else if (interimText) dispatchVoiceRef.current?.({ type: 'INTERIM', text: interimText });
    };
    recognition.onerror = (event) => {
      const kind = classifyRecognitionError(event);
      if (['not-allowed', 'service-not-allowed', 'audio-capture', 'language-not-supported'].includes(kind)) {
        toast.error(recognitionErrorMessage(event));
      }
      dispatchVoiceRef.current?.({ type: 'RECOGNITION_ERROR', error: event });
    };
    recognition.onend = () => {
      recognitionActiveRef.current = false;
      recognitionEndedAtRef.current = Date.now();
      if (recognitionRef.current === recognition) recognitionRef.current = null;
      dispatchVoiceRef.current?.({ type: 'RECOGNITION_ENDED' });
    };
    recognitionRef.current = recognition;
    try {
      recognitionActiveRef.current = true;
      recognition.start();
    } catch {
      recognitionActiveRef.current = false;
    }
  }, []);

  const speakText = useCallback((text) => {
    const spoken = summarizeForSpeech(text);
    if (!spoken || !voiceCaps.synthesis) {
      if (spoken && !voiceCaps.synthesis && !synthesisWarnedRef.current) {
        synthesisWarnedRef.current = true;
        toast.info('Este navegador não lê respostas em voz alta; a resposta está na tela.');
      }
      dispatchVoiceRef.current?.({ type: 'SPEECH_ENDED' });
      return;
    }
    try { window.speechSynthesis.cancel(); } catch { /* segue */ }
    const utterance = new SpeechSynthesisUtterance(spoken);
    utterance.lang = 'pt-BR';
    const voicePtBr = pickPtBrVoice(window.speechSynthesis.getVoices?.() || []);
    if (voicePtBr) utterance.voice = voicePtBr;
    utterance.rate = 1.02;
    spokenTextRef.current = spoken;
    const id = ++utteranceIdRef.current;
    const finish = () => {
      if (utteranceIdRef.current !== id) return; // fala interrompida/substituída
      spokenTextRef.current = '';
      dispatchVoiceRef.current?.({ type: 'SPEECH_ENDED' });
    };
    utterance.onend = finish;
    utterance.onerror = finish;
    window.speechSynthesis.speak(utterance);
  }, [voiceCaps.synthesis]);

  const dispatchVoice = useCallback((action) => {
    const { state: next, effects } = voiceReducer(voiceRef.current, action);
    voiceRef.current = next;
    setVoice(next);
    for (const effect of effects) {
      if (effect.type === 'start-recognition') startRecognition();
      else if (effect.type === 'stop-recognition') stopRecognition();
      else if (effect.type === 'cancel-speech') cancelSpeech();
      else if (effect.type === 'speak') speakText(effect.text);
      else if (effect.type === 'send') {
        (async () => {
          const result = sendRef.current ? await sendRef.current(effect.text) : null;
          if (result?.content) {
            const pending = (result.actions || []).some(a => a.status === 'pending');
            dispatchVoiceRef.current?.({
              type: 'RESPONSE',
              // Aviso primeiro: não some no resumo de respostas longas.
              text: pending
                ? `Há uma ação aguardando sua confirmação na tela. ${result.content}`
                : result.content,
            });
          } else {
            dispatchVoiceRef.current?.({ type: 'SEND_FAILED' });
          }
        })();
      }
    }
  }, [startRecognition, stopRecognition, cancelSpeech, speakText]);

  useEffect(() => { dispatchVoiceRef.current = dispatchVoice; }, [dispatchVoice]);

  // Pré-carrega a lista de vozes (alguns navegadores só a populam depois).
  useEffect(() => {
    if (!voiceCaps.synthesis) return undefined;
    window.speechSynthesis.getVoices?.();
    const onVoices = () => window.speechSynthesis.getVoices?.();
    window.speechSynthesis.addEventListener?.('voiceschanged', onVoices);
    return () => window.speechSynthesis.removeEventListener?.('voiceschanged', onVoices);
  }, [voiceCaps.synthesis]);

  useEffect(() => () => {
    if (restartTimerRef.current) clearTimeout(restartTimerRef.current);
    try { recognitionRef.current?.abort(); } catch { /* já parado */ }
    try { window.speechSynthesis?.cancel(); } catch { /* sem síntese */ }
  }, []);

  const toggleVoice = () => {
    if (!voiceCaps.recognition) {
      toast.info('Voz não suportada neste navegador. Use o Chrome ou o Edge para falar com a MI.');
      return;
    }
    dispatchVoice({ type: 'TOGGLE' });
  };

  const uploadFiles = async (files) => {
    setUploading(true);
    try {
      for (const file of Array.from(files || [])) {
        const fd = new FormData();
        fd.append('file', file);
        const res = await axios.post(`${API}/mi/upload`, fd, auth());
        if (res.data.photo_id) setPhotos(prev => [...prev, res.data.photo_id]);
        else setAttachment({ name: res.data.name, text: res.data.text, fileId: res.data.file_id });
      }
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Erro ao ler arquivo');
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = '';
    }
  };

  const decide = async (aid, decision) => {
    try {
      const res = await axios.post(`${API}/mi/actions/${aid}/${decision}`, {}, auth());
      setMessages(prev => prev.map(m => ({ ...m, actions: (m.actions || []).map(a => a.id === aid ? { ...a, ...res.data } : a) })));
      if (res.data.status === 'error') toast.error(res.data.result); else toast.success(res.data.result);
    } catch (e) {
      toast.error(e?.response?.data?.detail || 'Erro ao executar ação');
    }
  };

  const loadConvs = useCallback(async () => {
    try { setConvs((await axios.get(`${API}/mi/conversations`, auth())).data); } catch { /* ignore */ }
  }, [auth]);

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
      await axios.post(`${API}/mi-local-agent/tasks/${taskId}/safety-decision`, null, {
        ...auth(), params: { decision }
      });
      toast.success(decision === "approve" ? "Etapa autorizada. O agente retomará a tarefa." : "Etapa negada. A tarefa foi pausada.");
      refreshAgent();
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Não foi possível registrar a decisão.");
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
      toast.success("Pacote baixado. Execute setup.bat uma única vez para instalar e ativar a inicialização automática.");
    } catch (e) {
      toast.error(e?.response?.data?.detail || "Não foi possível baixar o agente.");
    }
  };

  useEffect(() => { loadConvs(); }, [loadConvs]);

  const localTaskIdsKey = [...new Set(messages.flatMap(m => (m.actions || []).map(a => a.task_id).filter(Boolean)))].join("|");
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

  useEffect(() => {
    refreshAgent();
    const timer = setInterval(refreshAgent, 15000);
    return () => clearInterval(timer);
  }, [refreshAgent]);
  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth' }); }, [messages, sending, progress]);

  useEffect(() => {
    if (!sending || !progressRunId) return undefined;
    let active = true;
    const poll = async () => {
      try {
        const res = await axios.get(`${API}/mi/progress/${progressRunId}`, auth());
        if (active) setProgress(res.data);
      } catch { /* a solicitação ainda pode estar sendo registrada */ }
    };
    poll();
    const timer = setInterval(poll, 900);
    return () => { active = false; clearInterval(timer); };
  }, [sending, progressRunId, auth]);

  const selectConv = async (id) => {
    dispatchVoice({ type: 'DEACTIVATE' });
    setProgress(null);
    setProgressRunId(null);
    setActiveId(id);
    try { setMessages((await axios.get(`${API}/mi/conversations/${id}/messages`, auth())).data); }
    catch { toast.error('Erro ao carregar conversa'); }
  };

  const newConv = () => { dispatchVoice({ type: 'DEACTIVATE' }); setActiveId(null); setMessages([]); setProgress(null); setProgressRunId(null); };

  const deleteConv = async (id) => {
    await axios.delete(`${API}/mi/conversations/${id}`, auth()).catch(() => {});
    if (id === activeId) newConv();
    loadConvs();
  };

  const send = async (text) => {
    const msg = (text ?? input).trim();
    if (!msg || sending) return null;
    // Envio digitado/sugerido encerra o modo voz (não fala por cima). O
    // envio vindo da voz chega com status "thinking" e não é afetado.
    if (voiceRef.current.status === VOICE_STATUS.LISTENING
      || voiceRef.current.status === VOICE_STATUS.SPEAKING) {
      dispatchVoice({ type: 'DEACTIVATE' });
    }
    setInput('');
    const att = attachment;
    const pics = photos;
    setAttachment(null);
    setPhotos([]);
    const requestId = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    setProgressRunId(requestId);
    setProgress({ id: requestId, status: 'running', stage: 'received', label: 'Solicitação recebida', events: [{ stage: 'received', label: 'Solicitação recebida', detail: 'A MI recebeu sua mensagem.', at: new Date().toISOString() }] });
    setMessages(prev => [...prev, { id: `tmp-${Date.now()}`, role: 'user', content: msg, attachment_name: att?.name, photo_ids: pics }]);
    setSending(true);
    setStreamText('');
    try {
      // Streaming completo: todas as rotas (simples, dados/ferramentas,
      // ação, navegador e anexos) chegam por SSE; fallback para /mi/chat
      // apenas se a conexão de streaming nem abrir.
      const streamed = await tryStreamChat(msg, requestId, att, pics);
      if (streamed) { loadConvs(); return streamed; }
      const res = await axios.post(`${API}/mi/chat`, { message: msg, conversation_id: activeId, request_id: requestId, attachment_name: att?.name, attachment_text: att?.text, attachment_file_id: att?.fileId, photo_ids: pics }, auth());
      setActiveId(res.data.conversation_id);
      setMessages(prev => [...prev, res.data.message]);
      setProgress({ id: requestId, status: 'completed', events: res.data.message.progress || [] });
      loadConvs();
      return { content: res.data.message?.content || '', actions: res.data.message?.actions || [] };
    } catch (e) {
      const detail = e?.response?.data?.detail || e?.message || 'Erro ao falar com a Mi';
      setProgress(prev => ({ ...prev, status: 'error', stage: 'error', label: 'Solicitação interrompida', events: [...(prev?.events || []), { stage: 'error', label: 'Solicitação interrompida', detail: String(detail).slice(0, 220), at: new Date().toISOString() }] }));
      toast.error(detail);
      return null;
    } finally {
      setSending(false);
      setProgressRunId(null);
      setStreamText('');
    }
  };

  const tryStreamChat = async (msg, requestId, att = null, pics = []) => {
    let response;
    try {
      response = await fetch(`${API}/mi/chat/stream`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({ message: msg, conversation_id: activeId, request_id: requestId, attachment_name: att?.name, attachment_text: att?.text, attachment_file_id: att?.fileId, photo_ids: pics }),
      });
    } catch { return null; }
    if (response.status === 409) return null;
    if (!response.ok || !response.body) throw new Error('Erro ao falar com a Mi');
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let completed = null;
    let failed = null;
    for (;;) {
      const { done, value } = await reader.read();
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
        if (event === 'text.delta') setStreamText(prev => prev + (data.text || ''));
        else if (event === 'status' || event === 'tool.started' || event === 'tool.finished') {
          const label = data.label || (event === 'tool.started' ? `Consultando ${data.name || 'o sistema'}…` : null);
          if (label) setProgress(prev => ({ ...(prev || {}), id: requestId, status: 'running', label,
            events: [...(prev?.events || []), { stage: event, label, detail: data.detail || '', at: new Date().toISOString() }].slice(-40) }));
        }
        else if (event === 'run.completed') completed = data;
        else if (event === 'run.failed') failed = data.cancelled ? 'Solicitação cancelada.' : (data.detail || 'Erro ao falar com a Mi');
      }
    }
    if (failed) throw new Error(failed);
    if (!completed) throw new Error('Erro ao falar com a Mi');
    setActiveId(completed.conversation_id);
    setMessages(prev => [...prev, completed.message]);
    setProgress({ id: requestId, status: 'completed', events: [] });
    return { content: completed.message?.content || '', actions: completed.message?.actions || [] };
  };

  // O efeito "send" da voz sempre chama a versão mais recente do envio.
  sendRef.current = send;

  return (
    <DashboardLayout>
      <div className="relative flex h-[calc(100vh-8rem)] lg:h-[calc(100vh-10rem)] rounded-xl border border-gray-200 overflow-hidden bg-gray-50" data-testid="mi-page">
        {histOpen && <div className="md:hidden absolute inset-0 z-20 bg-black/30" onClick={() => setHistOpen(false)} data-testid="mi-history-backdrop" />}
        <ConversationList convs={convs} activeId={activeId} mobileOpen={histOpen} agentStatus={agentStatus} pairCode={pairCode} onPair={createPairingCode} onDownloadAgent={downloadLocalAgent} onRefreshAgent={refreshAgent} onSafetyDecision={decideAgentSafety} onRevokeDevice={revokeAgentDevice}
          onSelect={(id) => { setHistOpen(false); selectConv(id); }} onNew={() => { setHistOpen(false); newConv(); }} onDelete={deleteConv} />
        <section className="flex-1 flex flex-col min-w-0">
          <div className="md:hidden p-2 border-b border-gray-200 bg-white flex items-center justify-between">
            <button onClick={() => setHistOpen(o => !o)} className="flex items-center gap-1.5 text-xs font-medium px-2 py-1.5 rounded-md border border-gray-200" style={{ color: NAVY }} data-testid="mi-history-toggle-btn"><MessageSquare size={14} /> Histórico ({convs.length})</button>
            <button onClick={newConv} className="flex items-center gap-1 text-xs font-medium" style={{ color: NAVY }} data-testid="mi-new-conversation-mobile-btn"><Plus size={14} /> Nova conversa</button>
          </div>
          <div className="flex-1 overflow-y-auto px-4 py-6" data-testid="mi-messages">
            {messages.length === 0 ? <EmptyState onPick={send} /> : (
              <div className="max-w-3xl mx-auto space-y-5">
                {messages.map(m => <Bubble key={m.id} m={m} onDecide={decide} />)}
                {sending && (
                  <div className="flex gap-3" data-testid="mi-thinking">
                    <div className="w-8 h-8 rounded-full flex items-center justify-center text-white text-xs font-bold shrink-0" style={{ background: RED }}>Mi</div>
                    <div className="max-w-[80%] rounded-2xl px-4 py-3 bg-white border border-gray-200 rounded-bl-sm text-gray-800">
                      {streamText ? <MessageBody content={streamText} /> : (
                        <p className="flex items-center gap-2 text-sm text-gray-500"><Loader2 size={15} className="animate-spin" style={{ color: RED }} /> Pensando…</p>
                      )}
                      {progress && <ProgressTimeline progress={progress} compact collapsed />}
                      <button type="button" data-testid="mi-cancel-btn"
                        onClick={() => fetch(`${API}/mi/chat/stream/${progressRunId}/cancel`, { method: 'POST', headers: { Authorization: `Bearer ${token}` } }).catch(() => {})}
                        className="mt-2 text-xs font-medium text-gray-500 hover:text-red-600">Cancelar</button>
                    </div>
                  </div>
                )}
                {!sending && progress?.status === 'error' && <ProgressTimeline progress={progress} />}
                <div ref={endRef} />
              </div>
            )}
          </div>
          <form onSubmit={(e) => { e.preventDefault(); send(); }} className="p-3 border-t border-gray-200 bg-white">
            {attachment && (
              <div className="max-w-3xl mx-auto mb-2 flex items-center gap-2 text-xs text-gray-600" data-testid="mi-attachment-chip">
                <Paperclip size={12} /> {attachment.name}
                <button type="button" onClick={() => setAttachment(null)} className="text-gray-400 hover:text-red-600" data-testid="mi-attachment-remove"><X size={12} /></button>
              </div>
            )}
            {photos.length > 0 && (
              <div className="max-w-3xl mx-auto mb-2 flex items-center gap-2 text-xs text-gray-600" data-testid="mi-photos-chip">
                <Camera size={12} /> {photos.length} foto(s) — viram FOTO 1..{photos.length} do laudo
                <button type="button" onClick={() => setPhotos([])} className="text-gray-400 hover:text-red-600" data-testid="mi-photos-remove"><X size={12} /></button>
              </div>
            )}
            <div className="max-w-3xl mx-auto flex items-end gap-2 rounded-2xl border border-gray-300 px-3 py-2 focus-within:border-gray-500 transition-colors">
              <input ref={fileRef} type="file" multiple accept=".pdf,.docx,.txt,.csv,.md,image/*" className="hidden" onChange={e => uploadFiles(e.target.files)} data-testid="mi-file-input" />
              <button type="button" onClick={() => fileRef.current?.click()} disabled={uploading} className="w-9 h-9 rounded-full flex items-center justify-center text-gray-500 hover:bg-gray-100 transition-colors" data-testid="mi-attach-btn">
                {uploading ? <Loader2 size={16} className="animate-spin" /> : <Paperclip size={16} />}
              </button>
              <textarea
                value={input}
                onChange={e => setInput(e.target.value)}
                onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } }}
                rows={1}
                placeholder="Pergunte à Mi sobre OSs ou manuais..."
                className="flex-1 resize-none outline-none text-sm max-h-40 py-1.5 bg-transparent"
                data-testid="mi-input"
              />
              <button
                type="button"
                onClick={toggleVoice}
                aria-pressed={voice.status !== VOICE_STATUS.IDLE && voice.status !== VOICE_STATUS.ERROR}
                aria-label={voice.status === VOICE_STATUS.LISTENING ? 'Parar de ouvir' : voice.status === VOICE_STATUS.SPEAKING ? 'Interromper e falar' : 'Falar com a MI'}
                title={!voiceCaps.recognition
                  ? 'Voz não suportada neste navegador (use Chrome ou Edge)'
                  : 'Conversar por voz. Só a transcrição é enviada; a MI não grava áudio.'}
                className={`w-9 h-9 rounded-full flex items-center justify-center transition-colors ${voice.status === VOICE_STATUS.LISTENING ? 'text-white animate-pulse' : voice.status === VOICE_STATUS.SPEAKING || voice.status === VOICE_STATUS.THINKING ? 'text-white' : 'text-gray-500 hover:bg-gray-100'} ${!voiceCaps.recognition ? 'opacity-40' : ''}`}
                style={voice.status === VOICE_STATUS.LISTENING ? { background: RED } : voice.status === VOICE_STATUS.SPEAKING || voice.status === VOICE_STATUS.THINKING ? { background: NAVY } : undefined}
                data-testid="mi-voice-btn"
              >
                {voice.status === VOICE_STATUS.SPEAKING ? <Volume2 size={16} /> : voice.status === VOICE_STATUS.THINKING ? <Loader2 size={16} className="animate-spin" /> : <Mic size={16} />}
              </button>
              <button type="submit" disabled={sending || !input.trim()} className="w-9 h-9 rounded-full flex items-center justify-center text-white disabled:opacity-40 transition-opacity" style={{ background: RED }} data-testid="mi-send-btn">
                <Send size={16} />
              </button>
            </div>
            <div className="max-w-3xl mx-auto mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-gray-500" data-testid="mi-voice-status">
              {voiceCaps.recognition ? (
                <>
                  <span className="flex items-center gap-1.5 min-w-0">
                    <span className={`w-2 h-2 rounded-full shrink-0 ${voice.status === VOICE_STATUS.LISTENING ? 'animate-pulse' : ''}`} style={{ background: voice.status === VOICE_STATUS.LISTENING ? RED : voice.status === VOICE_STATUS.SPEAKING || voice.status === VOICE_STATUS.THINKING ? NAVY : voice.status === VOICE_STATUS.ERROR ? '#d97706' : '#d1d5db' }} />
                    <span className="truncate">
                      {VOICE_STATUS_LABEL[voice.status]}
                      {voice.status === VOICE_STATUS.LISTENING && voice.interimTranscript ? ` “${voice.interimTranscript}”` : ''}
                    </span>
                  </span>
                  <label className="flex items-center gap-1.5 cursor-pointer select-none ml-auto">
                    <input
                      type="checkbox"
                      checked={voice.continuous}
                      onChange={e => dispatchVoice({ type: 'SET_CONTINUOUS', value: e.target.checked })}
                      className="accent-[#1b2a8f]"
                      data-testid="mi-voice-continuous"
                    />
                    Conversa contínua
                  </label>
                  {voice.status !== VOICE_STATUS.IDLE && voice.status !== VOICE_STATUS.ERROR && (
                    <span className="w-full sm:w-auto">Só a transcrição é enviada; a MI não grava nem envia áudio.</span>
                  )}
                  {!voiceCaps.synthesis && <span>Este navegador transcreve, mas não lê a resposta em voz alta.</span>}
                </>
              ) : (
                <span>Voz não suportada neste navegador — use o Chrome ou o Edge para falar com a MI. O chat por texto funciona normalmente.</span>
              )}
            </div>
          </form>
        </section>
      </div>
    </DashboardLayout>
  );
}
