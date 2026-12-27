import React from 'react';
import { Mic } from 'lucide-react';
import { MiAvatar } from './MiAvatar';

// Botão flutuante discreto para iniciar a chamada de voz com a MI de
// qualquer tela autenticada com acesso à MI. Visual limpo, consistente
// com a tela de chamada (fundo escuro, poucas cores). Fica no canto
// inferior direito, acima da área segura do celular, sem cobrir as ações
// principais das telas (z abaixo de modais). Quem decide quando ele
// aparece é o MiCallProvider (nunca em login/páginas públicas, nunca sem
// acesso à MI, nunca com chamada já aberta — aí quem aparece é o
// miniplayer).
export const MiCallFab = ({ onStart }) => (
  <button
    type="button"
    onClick={onStart}
    aria-label="Ligar para a MI (chamada de voz)"
    title="Chamada de voz com a MI — contínua, encerre no botão de desligar. Só a transcrição é enviada."
    className="fixed right-4 z-40 flex h-12 items-center gap-2 rounded-full bg-neutral-950 pl-1.5 pr-4 text-white shadow-2xl ring-1 ring-white/10 transition-transform hover:scale-105 active:scale-95 bottom-[calc(6rem+env(safe-area-inset-bottom))] sm:bottom-[calc(1rem+env(safe-area-inset-bottom))]"
    data-testid="mi-call-fab"
  >
    <MiAvatar size={32} ring={false} />
    <Mic size={16} />
    <span className="text-sm font-medium">MI</span>
  </button>
);
