import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Loader2, Maximize2, MessageSquarePlus, Mic, Minimize2, PhoneOff, Volume2 } from 'lucide-react';
import { VOICE_STATUS } from '../../lib/miVoice';
import { MiAvatar } from './MiAvatar';

// Chamada de voz da MI: tela de chamada, contínua, só termina no botão de encerrar.
// Componente CONTROLADO pelo MiCallProvider (dono global da chamada):
// `minimized` vem de fora — minimizar manual, sair da tela da MI ou
// navegar entre páginas viram miniplayer sem interromper a chamada.
// "Minimizar" manual tenta picture-in-picture (Document PiP no Chrome/Edge
// desktop) por cima de outras janelas; sem suporte (ou na minimização
// automática), é um mini-player flutuante arrastável dentro do sistema.

const LABEL = {
  [VOICE_STATUS.LISTENING]: 'Ouvindo',
  [VOICE_STATUS.THINKING]: 'Pensando',
  [VOICE_STATUS.SPEAKING]: 'Falando',
  [VOICE_STATUS.ERROR]: 'Chamada pausada',
};
const statusLabel = (s) => LABEL[s] || 'Conectando';

const useCallTimer = (startedAt) => {
  const [start] = useState(() => startedAt || Date.now());
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);
  const s = Math.floor((now - start) / 1000);
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
};

// Copia os estilos da página para a janela PiP (Tailwind incluso).
const copyStyles = (target) => {
  [...document.styleSheets].forEach((sheet) => {
    try {
      const el = target.document.createElement('style');
      el.textContent = [...sheet.cssRules].map((r) => r.cssText).join('\n');
      target.document.head.appendChild(el);
    } catch (_) {
      if (sheet.href) {
        const link = target.document.createElement('link');
        link.rel = 'stylesheet';
        link.href = sheet.href;
        target.document.head.appendChild(link);
      }
    }
  });
};

const useDocumentPip = () => {
  const [win, setWin] = useState(null);
  const supported = typeof window !== 'undefined' && 'documentPictureInPicture' in window;
  const open = useCallback(async () => {
    if (!supported) return null;
    const w = await window.documentPictureInPicture.requestWindow({ width: 340, height: 200 });
    copyStyles(w);
    w.document.body.className = 'm-0 bg-neutral-950';
    w.addEventListener('pagehide', () => setWin(null));
    setWin(w);
    return w;
  }, [supported]);
  const close = useCallback(() => {
    setWin((w) => { if (w) w.close(); return null; });
  }, []);
  return { win, open, close, supported };
};

const StatusDot = ({ status }) => (
  <span className={`h-2 w-2 rounded-full ${status === VOICE_STATUS.LISTENING ? 'bg-emerald-400 animate-pulse'
    : status === VOICE_STATUS.SPEAKING ? 'bg-white animate-pulse'
      : status === VOICE_STATUS.ERROR ? 'bg-red-500' : 'bg-neutral-400'}`} />
);

const Orb = ({ status, size = 'lg' }) => {
  const big = size === 'lg';
  const Icon = status === VOICE_STATUS.SPEAKING ? Volume2 : Mic;
  return (
    <div className={`relative flex items-center justify-center rounded-full border border-white/10 bg-white/[0.04] ${big ? 'h-40 w-40' : 'h-10 w-10'}`}
      data-testid={big ? 'mi-voice-indicator' : 'mi-call-mini-indicator'} data-status={status}>
      {(status === VOICE_STATUS.LISTENING || status === VOICE_STATUS.SPEAKING) && (
        <span className="absolute inset-0 rounded-full border border-white/20 animate-ping" style={{ animationDuration: '1.8s' }} />
      )}
      {status === VOICE_STATUS.THINKING
        ? <Loader2 size={big ? 40 : 18} className="animate-spin text-white/80" />
        : <Icon size={big ? 40 : 18} className="text-white" />}
    </div>
  );
};

const MiniCall = ({ voice, caps, timer, onExpand, onEnd, inPip, onDragStart, audioLevel }) => (
  <div className={`flex items-center gap-3 bg-neutral-950 text-white ${inPip ? 'h-screen w-screen px-4' : 'rounded-2xl border border-white/10 px-3 py-2.5 shadow-2xl cursor-grab active:cursor-grabbing touch-none select-none'}`}
    onPointerDown={inPip ? undefined : onDragStart}
    data-testid="mi-call-mini">
    <MiAvatar size={40} status={voice.status} level={audioLevel} />
    <div className="min-w-0 flex-1">
      <div className="flex items-center gap-2 text-sm font-medium">
        <StatusDot status={voice.status} /><span className="sr-only">MI</span>{caps && !caps.recognition ? 'Voz não suportada' : statusLabel(voice.status)}
        <span className="text-xs text-neutral-400 tabular-nums">{timer}</span>
      </div>
      <p className="truncate text-xs text-neutral-400" data-testid="mi-call-mini-transcript">
        {voice.interimTranscript ? `“${voice.interimTranscript}”` : 'Fale quando quiser'}
      </p>
    </div>
    <button type="button" onClick={onExpand} aria-label="Abrir chamada"
      className="flex h-9 w-9 items-center justify-center rounded-full bg-white/10 transition-colors hover:bg-white/20"
      data-testid="mi-call-expand-btn"><Maximize2 size={16} /></button>
    <button type="button" onClick={onEnd} aria-label="Encerrar chamada"
      className="flex h-9 w-9 items-center justify-center rounded-full bg-red-600 transition-colors hover:bg-red-700"
      data-testid="mi-call-mini-end-btn"><PhoneOff size={16} /></button>
  </div>
);

export const VoiceCall = ({
  voice, caps, messages, minimized, startedAt, audioLevel = 0,
  voiceReason, onMinimize, onExpand, onClose, onRetry, onNewConversation, onPipClose,
}) => {
  const pipOpened = useRef(false);
  const pip = useDocumentPip();
  const timer = useCallTimer(startedAt);
  const recent = messages.slice(-3);
  // Posição do miniplayer dentro do sistema (arrastável; padrão: canto
  // inferior direito acima da área segura do celular).
  const [miniOffset, setMiniOffset] = useState({ x: 0, y: 0 });
  const dragRef = useRef(null);

  const end = useCallback(() => { pip.close(); onClose(); }, [pip, onClose]);
  const minimize = useCallback(async () => {
    onMinimize();
    try { pipOpened.current = !!(await pip.open()); } catch (_) { pipOpened.current = false; /* sem PiP: mini-player na página */ }
  }, [pip, onMinimize]);
  const expand = useCallback(() => { pip.close(); pipOpened.current = false; onExpand(); }, [pip, onExpand]);
  useEffect(() => {
    if (minimized && pipOpened.current && !pip.win) {
      // Fechou a janela PiP pelo sistema: o provedor decide (tela cheia na
      // MI; miniplayer dentro do sistema nas outras telas).
      pipOpened.current = false;
      const t = setTimeout(() => { if (onPipClose) onPipClose(); else onExpand(); }, 300);
      return () => clearTimeout(t);
    }
    return undefined;
  }, [minimized, pip.win, onPipClose, onExpand]);
  useEffect(() => () => pip.close(), []); // eslint-disable-line react-hooks/exhaustive-deps

  const onMiniDragStart = useCallback((event) => {
    if (event.target.closest('button')) return; // botões continuam clicáveis
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX, startY: event.clientY,
      baseX: miniOffset.x, baseY: miniOffset.y,
    };
    const move = (e) => {
      const drag = dragRef.current;
      if (!drag || e.pointerId !== drag.pointerId) return;
      const maxX = window.innerWidth - 120;
      const maxY = window.innerHeight - 120;
      setMiniOffset({
        x: Math.min(0, Math.max(-maxX, drag.baseX + (e.clientX - drag.startX))),
        y: Math.min(0, Math.max(-maxY, drag.baseY + (e.clientY - drag.startY))),
      });
    };
    const up = (e) => {
      if (dragRef.current && e.pointerId !== dragRef.current.pointerId) return;
      dragRef.current = null;
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      window.removeEventListener('pointercancel', up);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    window.addEventListener('pointercancel', up);
  }, [miniOffset]);

  if (minimized) {
    const mini = (
      <MiniCall voice={voice} caps={caps} timer={timer} onExpand={expand} onEnd={end} audioLevel={audioLevel}
        inPip={!!pip.win} onDragStart={onMiniDragStart} />
    );
    if (pip.win) return createPortal(mini, pip.win.document.body);
    return (
      <div className="fixed right-3 z-50 w-[min(94vw,360px)] bottom-[calc(6rem+env(safe-area-inset-bottom))] sm:right-4 sm:bottom-[calc(1rem+env(safe-area-inset-bottom))]"
        style={{ transform: `translate(${miniOffset.x}px, ${miniOffset.y}px)` }}>
        {mini}
      </div>
    );
  }

  return (
    <div className="fixed inset-0 z-50 flex flex-col bg-neutral-950 text-white" style={{ background: 'linear-gradient(180deg,#171717 0%,#0a0a0a 55%,#000000 100%)' }}
      data-testid="mi-voice-overlay" role="dialog" aria-label="Chamada de voz com a MI">
      <div className="flex items-center justify-between px-5 pt-5">
        <div className="flex items-center gap-2 text-sm text-neutral-300">
          <MiAvatar size={32} status={voice.status} level={audioLevel} />
          <span className="sr-only">MI</span>
          <span className="tabular-nums" data-testid="mi-call-timer">{timer}</span>
        </div>
        <div className="flex items-center gap-2">
          {caps.recognition && onNewConversation && (
            <button type="button" onClick={onNewConversation} aria-label="Nova conversa"
              title="Nova conversa"
              className="flex h-10 items-center gap-1.5 rounded-full bg-white/10 px-3 text-sm transition-colors hover:bg-white/20"
              data-testid="mi-call-new-conversation-btn">
              <MessageSquarePlus size={16} /> Nova conversa
            </button>
          )}
          {caps.recognition && (
            <button type="button" onClick={minimize} aria-label="Minimizar chamada"
              className="flex h-10 w-10 items-center justify-center rounded-full bg-white/10 transition-colors hover:bg-white/20"
              data-testid="mi-call-minimize-btn"><Minimize2 size={18} /></button>
          )}
        </div>
      </div>

      <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-6 px-6 text-center">
        {!caps.recognition ? (
          <div className="max-w-sm space-y-2" data-testid="mi-voice-unsupported">
            <p className="text-lg font-medium">Voz não suportada neste navegador</p>
            <p className="text-sm text-neutral-400">Use o Chrome ou o Edge (computador ou Android). O chat por texto continua normal.</p>
          </div>
        ) : (
          <>
            <MiAvatar size={208} status={voice.status} level={audioLevel} />
            <div className="space-y-1">
              <p className="text-2xl font-medium tracking-tight" data-testid="mi-voice-overlay-status">{statusLabel(voice.status)}</p>
              <p className="text-sm text-neutral-400">
                {voice.status === VOICE_STATUS.SPEAKING ? 'Fale por cima para interromper' : 'A chamada continua até você encerrar'}
              </p>
              {voiceReason && (
                <p className="mx-auto max-w-md text-xs leading-relaxed text-amber-200/90" data-testid="mi-voice-reason">
                  {voiceReason.code === 'autoplay_blocked'
                    ? `${voiceReason.message} A frase não foi pulada e a chamada continua.`
                    : `Voz da MI pausada: ${voiceReason.message} A frase não foi pulada — toque em Tentar de novo.`}
                </p>
              )}
            </div>
            {voice.interimTranscript && (
              <p className="max-w-md text-base text-neutral-200" data-testid="mi-voice-interim">“{voice.interimTranscript}”</p>
            )}
            {(voice.status === VOICE_STATUS.ERROR
              || voiceReason?.code === 'autoplay_blocked') && (
              <button type="button" onClick={onRetry}
                className="rounded-full bg-white px-5 py-2 text-sm font-medium text-neutral-900 transition-opacity hover:opacity-90"
                data-testid="mi-voice-retry-btn">
                {voiceReason?.code === 'autoplay_blocked' ? 'Liberar som' : 'Tentar de novo'}
              </button>
            )}
          </>
        )}
      </div>

      {recent.length > 0 && (
        <div className="mx-auto w-full max-w-xl space-y-2 overflow-y-auto px-5 pb-4 max-h-[24vh]" data-testid="mi-voice-recent">
          {recent.map((m) => (
            <p key={m.id} className={`text-sm leading-relaxed ${m.role === 'user' ? 'text-right text-neutral-300' : 'text-neutral-100'}`}>
              {String(m.content || '').slice(0, 220)}
            </p>
          ))}
        </div>
      )}

      <div className="flex flex-col items-center gap-2 pb-[max(1.5rem,env(safe-area-inset-bottom))]">
        <button type="button" onClick={end} aria-label="Encerrar chamada"
          className="flex h-16 w-16 items-center justify-center rounded-full bg-red-600 transition-transform hover:scale-105 active:scale-95"
          data-testid="mi-voice-close-btn"><PhoneOff size={26} /></button>
        <span className="text-xs text-neutral-500">Encerrar · a conversa fica no histórico do chat</span>
      </div>
    </div>
  );
};
