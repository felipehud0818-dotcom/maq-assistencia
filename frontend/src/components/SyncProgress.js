import React, { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { RefreshCw, CheckCircle2, AlertTriangle, ChevronDown, Pause, Play, X } from 'lucide-react';

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;
const STAGE = {
  iniciando: 'Iniciando', login: 'Entrando no Telecontrol',
  buscando: 'Buscando ordens', lendo_paginas: 'Lendo páginas',
  salvando: 'Salvando ordens', pausado: 'Pausado', concluido: 'Concluído', falhou: 'Falhou', cancelado: 'Cancelado',
};

function elapsed(sync) {
  if (!sync?.started_at) return '';
  const end = sync.completed_at ? new Date(sync.completed_at) : new Date();
  const sec = Math.max(0, Math.round((end - new Date(sync.started_at)) / 1000));
  return sec < 60 ? `${sec}s` : `${Math.floor(sec / 60)}min ${sec % 60}s`;
}

// Feedback compacto da sincronização Hisense + HQ: uma linha de estado,
// barra fina, contagens por fonte e detalhe expansível (logs resumidos).
// Busca a última sincronização ao montar: sobrevive a reload e aparece
// igual na página de Ordens e no chat da MI.
export default function SyncProgress({ onFinished }) {
  const [sync, setSync] = useState(null);
  const [open, setOpen] = useState(false);
  const [, setTick] = useState(0);
  const finishedRef = useRef('');

  useEffect(() => {
    let alive = true;
    let timer;
    const load = async () => {
      try {
        const token = localStorage.getItem('token');
        const { data } = await axios.get(`${API}/telecontrol/sync/latest`,
          { headers: { Authorization: `Bearer ${token}` } });
        if (!alive || !data || data.status === 'none') return;
        setSync(data);
        if (data.status === 'running' || data.status === 'paused') {
          timer = setTimeout(load, 3000);
        } else if (finishedRef.current !== data.sync_id) {
          finishedRef.current = data.sync_id;
          if (onFinished) onFinished(data);
        }
      } catch (_) { /* sem sincronização ainda */ }
    };
    load();
    const clock = setInterval(() => setTick((t) => t + 1), 1000);
    return () => { alive = false; clearTimeout(timer); clearInterval(clock); };
  }, [onFinished]);

  const act = async (action) => {
    try {
      const token = localStorage.getItem('token');
      const { data } = await axios.post(
        `${API}/telecontrol/sync/${sync.sync_id}/${action}`, {},
        { headers: { Authorization: `Bearer ${token}` } });
      setSync((prev) => ({ ...prev, status: data.status }));
    } catch (_) { /* próximo poll mostra o estado real */ }
  };

  if (!sync) return null;
  const running = sync.status === 'running';
  const paused = sync.status === 'paused';
  const failed = sync.status === 'failed' || sync.status === 'completed_with_errors';
  const sources = sync.sources || {};
  const line = (label, s) => s && (
    <span key={label} className="whitespace-nowrap">
      <strong className="font-medium text-gray-700">{label}</strong>{' '}
      {STAGE[s.stage] || s.stage}
      {s.page ? ` · pág. ${s.page}` : ''}
      {s.found ? ` · ${s.found} encontradas` : ''}
      {(s.new || s.updated) ? ` · ${s.new} novas, ${s.updated} atualizadas` : ''}
    </span>
  );

  return (
    <div className="w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-xs text-gray-500"
      data-testid="sync-progress">
      <div className="flex items-center gap-2 flex-wrap">
        {running
          ? <RefreshCw size={13} className="animate-spin text-blue-600 shrink-0" />
          : failed
            ? <AlertTriangle size={13} className="text-amber-600 shrink-0" />
            : <CheckCircle2 size={13} className="text-emerald-600 shrink-0" />}
        <span className="font-medium text-gray-800">
          {running ? 'Sincronizando Telecontrol' : paused ? 'Sincronização pausada' : sync.status === 'cancelled' ? 'Sincronização finalizada' : failed ? 'Sincronização com erros' : 'Sincronização concluída'}
        </span>
        <span>{sync.date_range}</span>
        <span>· {elapsed(sync)}</span>
        <span className="flex gap-3 flex-wrap">{line('Hisense', sources.hisense)}{line('HQ', sources.hq)}</span>
        {running && (
          <button type="button" onClick={() => act('pause')}
            className="flex items-center gap-0.5 rounded border border-gray-200 px-1.5 py-0.5 text-gray-600 hover:border-gray-400"
            data-testid="sync-pause-btn"><Pause size={11} /> Pausar</button>
        )}
        {paused && (
          <button type="button" onClick={() => act('resume')}
            className="flex items-center gap-0.5 rounded border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-blue-800"
            data-testid="sync-resume-btn"><Play size={11} /> Continuar</button>
        )}
        {(running || paused) && (
          <button type="button" onClick={() => act('cancel')}
            className="flex items-center gap-0.5 rounded border border-gray-200 px-1.5 py-0.5 text-gray-500 hover:text-red-600"
            data-testid="sync-cancel-btn"><X size={11} /> Finalizar</button>
        )}
        <button type="button" onClick={() => setOpen(!open)}
          className="ml-auto flex items-center gap-0.5 text-gray-400 hover:text-gray-600"
          aria-label="Detalhes da sincronização">
          Detalhes <ChevronDown size={12} className={open ? 'rotate-180' : ''} />
        </button>
      </div>
      <div className="mt-1.5 h-1 rounded bg-gray-100 overflow-hidden">
        <div className={`h-full rounded transition-all ${failed && !running ? 'bg-amber-500' : 'bg-blue-600'}`}
          style={{ width: `${sync.percent ?? (running ? 10 : 100)}%` }} />
      </div>
      {paused && (
        <p className="mt-1 text-gray-500">O que já entrou está salvo. Continuar retoma da fonte e etapa onde parou, sem recomeçar.</p>
      )}
      {failed && (sync.errors || []).length > 0 && (
        <p className="mt-1 text-amber-700">{String(sync.errors[0]).slice(0, 240)}</p>
      )}
      {open && (
        <div className="mt-2 max-h-36 overflow-y-auto rounded bg-gray-50 px-2 py-1.5 font-mono text-[11px] leading-5">
          {(sync.events || []).slice(-30).map((e, i) => (
            <div key={i}><span className="text-gray-400">[{e.source}]</span> {e.text}</div>
          ))}
          {!(sync.events || []).length && <div>Aguardando os primeiros registros…</div>}
        </div>
      )}
    </div>
  );
}
