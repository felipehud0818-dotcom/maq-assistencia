import React, { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { Search, X, CheckCircle2, Clock, Loader2, MapPin } from 'lucide-react';

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;
const auth = () => ({ headers: { Authorization: `Bearer ${localStorage.getItem('token')}` } });
const br = (iso) => (iso ? `${iso.slice(8, 10)}/${iso.slice(5, 7)}/${iso.slice(0, 4)}` : '');
const brDt = (iso) => (iso && iso.length > 10 ? new Date(iso).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' }) : br(iso));

const Appearance = ({ a, onOpen }) => (
  <button type="button" onClick={() => onOpen(a.route_id)} className="flex w-full items-start gap-2 rounded-md px-2 py-1.5 text-left text-xs transition-colors hover:bg-gray-50" data-testid={`route-search-appearance-${a.route_id}`}>
    {a.attended ? <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-600" /> : <Clock className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-500" />}
    <span className="min-w-0 flex-1">
      <span className="font-medium text-gray-900">{a.route_name || 'Roteiro'} · {br(a.date)}</span>
      <span className="text-gray-500"> · {a.technician || 'sem técnico'} · parada {a.sequence ?? '—'} · {a.route_status}</span>
      <span className={`block ${a.attended ? 'text-emerald-700' : 'text-amber-700'}`}>
        {a.attended ? `Atendida${a.attended_at ? ` em ${brDt(a.attended_at)}` : ''}` : 'Ainda não atendida neste roteiro'}{a.conclusion ? ` — ${a.conclusion}` : ''}
      </span>
    </span>
  </button>
);

const ResultCard = ({ r, onOpen }) => (
  <li className="rounded-lg border border-gray-100 bg-white p-3" data-testid={`route-search-result-${r.os_number}`}>
    <div className="flex items-start justify-between gap-2">
      <div className="min-w-0">
        <div className="text-sm font-semibold text-gray-900">OS {r.os_number} · {r.customer_name}</div>
        <div className="flex items-center gap-1 truncate text-xs text-gray-500"><MapPin className="h-3 w-3 shrink-0" />{[r.address, r.neighborhood, r.city].filter(Boolean).join(', ')}</div>
        {r.complement && <div className="text-xs text-gray-500">Compl.: {r.complement}</div>}
        {r.product && <div className="text-xs text-gray-400">{r.product}</div>}
      </div>
      <span className={`shrink-0 rounded-full px-2 py-0.5 text-[10px] font-semibold ${r.attended ? 'bg-emerald-50 text-emerald-700' : 'bg-amber-50 text-amber-700'}`} data-testid={`route-search-status-${r.os_number}`}>
        {r.attended ? `Atendida ${r.last_attended ? brDt(r.last_attended) : ''}` : 'Não atendida'}
      </span>
    </div>
    {r.os_status && <div className="mt-1 text-[11px] text-gray-500">Status da OS: {r.os_status}</div>}
    <div className="mt-1.5 border-t border-gray-50 pt-1">
      <div className="px-2 text-[10px] font-semibold uppercase tracking-wide text-gray-400">Em {r.appearances.length} roteiro(s)</div>
      {r.appearances.map((a, i) => <Appearance key={`${a.route_id}-${i}`} a={a} onOpen={onOpen} />)}
    </div>
  </li>
);

export const RouteOsSearch = ({ onOpenRoute }) => {
  const [q, setQ] = useState('');
  const [res, setRes] = useState(null);
  const [busy, setBusy] = useState(false);
  const timer = useRef(null);
  useEffect(() => {
    clearTimeout(timer.current);
    if (q.trim().length < 2) { setRes(null); return undefined; }
    timer.current = setTimeout(async () => {
      setBusy(true);
      try { const r = await axios.get(`${API}/routes/search-os`, { params: { q: q.trim() }, ...auth() }); setRes(r.data); }
      catch { setRes([]); }
      setBusy(false);
    }, 450);
    return () => clearTimeout(timer.current);
  }, [q]);
  return (
    <div className="relative mb-4" data-testid="route-os-search">
      <div className="flex items-center gap-2 rounded-lg border border-gray-300 bg-white px-3 focus-within:border-gray-900">
        <Search className="h-4 w-4 text-gray-400" />
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Buscar OS nos roteiros: número, cliente, endereço, bairro, cidade, aparelho, telefone..."
          className="h-10 flex-1 bg-transparent text-sm outline-none" data-testid="route-os-search-input" />
        {busy && <Loader2 className="h-4 w-4 animate-spin text-gray-400" />}
        {q && <button type="button" onClick={() => setQ('')} data-testid="route-os-search-clear"><X className="h-4 w-4 text-gray-400 hover:text-gray-700" /></button>}
      </div>
      {res && (
        <div className="absolute z-30 mt-1 max-h-[70vh] w-full overflow-y-auto rounded-lg border border-gray-200 bg-gray-50 p-2 shadow-xl" data-testid="route-os-search-results">
          {res.length === 0 ? <div className="p-4 text-center text-sm text-gray-500">Nenhuma OS encontrada em roteiros.</div> : (
            <ul className="space-y-2">{res.map((r) => <ResultCard key={r.os_number} r={r} onOpen={(id) => { setQ(''); onOpenRoute(id); }} />)}</ul>
          )}
        </div>
      )}
    </div>
  );
};
