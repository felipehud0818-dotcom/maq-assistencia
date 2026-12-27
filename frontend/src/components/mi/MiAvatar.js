import React from 'react';
import { VOICE_STATUS } from '../../lib/miVoice';
import { MI_AVATAR } from '../../assets/miAvatar';

export { MI_AVATAR };

// Avatar da MI (imagem oficial) com anel de voz. O anel reage ao nível
// do áudio dela (ElevenLabs) e pulsa ouvindo; movimento sutil de
// respiração, desligado com prefers-reduced-motion. Imagem embutida
// como data URI (src/assets/miAvatar.js), sem binários no repositório.

export const MiAvatar = ({ size = 160, status, level = 0, ring = true }) => {
  const src = size <= 64 ? MI_AVATAR.small
    : size <= 320 ? MI_AVATAR.medium : MI_AVATAR.large;
  const speaking = status === VOICE_STATUS.SPEAKING;
  const listening = status === VOICE_STATUS.LISTENING;
  const scale = 1 + Math.min(0.12, level * 0.12);
  return (
    <div className="relative shrink-0" style={{ width: size, height: size }}
      data-testid="mi-avatar" data-status={status || 'idle'}>
      {ring && (speaking || listening) && (
        <span aria-hidden
          className="absolute inset-0 rounded-full border-2 border-white/70 transition-transform duration-100 motion-reduce:transition-none"
          style={{
            transform: `scale(${speaking ? scale + 0.04 : 1.05})`,
            opacity: speaking ? 0.35 + Math.min(0.6, level) : 0.4,
          }} />
      )}
      <img src={src} alt="MI, assistente da Mastermaq" width={size} height={size}
        draggable={false}
        className="h-full w-full rounded-full object-cover ring-1 ring-white/20 motion-safe:animate-[mi-breath_4s_ease-in-out_infinite]"
        style={{ transform: speaking ? `scale(${1 + Math.min(0.03, level * 0.03)})` : undefined }} />
      <style>{'@keyframes mi-breath{0%,100%{transform:scale(1)}50%{transform:scale(1.015)}}'}</style>
    </div>
  );
};
