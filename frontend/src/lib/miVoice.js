// Lógica pura da conversa por voz da MI (sem React, sem DOM além de leitura
// de capacidades). A tela (MiPage) executa os "efeitos" retornados pelo
// reducer: start-recognition, stop-recognition, cancel-speech, speak, send.
//
// Privacidade: a MI nunca grava nem envia áudio. O reconhecimento é o do
// navegador (Web Speech API); a tela só recebe a transcrição em texto e é
// esse texto que segue pelo fluxo normal de envio. O microfone só é aberto
// depois que o usuário ativa o modo voz (permissão sob demanda).

export const VOICE_STATUS = {
  IDLE: 'idle',
  LISTENING: 'listening',
  THINKING: 'thinking',
  SPEAKING: 'speaking',
  ERROR: 'error',
};

export const VOICE_EFFECT = {
  START_RECOGNITION: 'start-recognition',
  STOP_RECOGNITION: 'stop-recognition',
  CANCEL_SPEECH: 'cancel-speech',
  SPEAK: 'speak',
  SEND: 'send',
};

export const VOICE_STATUS_LABEL = {
  idle: 'Voz desligada',
  listening: 'Ouvindo… pode falar',
  thinking: 'Pensando…',
  speaking: 'Falando… fale por cima para interromper',
  error: 'Voz indisponível',
};

// Contínua POR PADRÃO: a conversa por voz não tem botão de "conversa
// contínua" — ela segue ouvindo/respondendo até o usuário fechar no X.
export function createVoiceState({ continuous = true } = {}) {
  return {
    status: VOICE_STATUS.IDLE,
    continuous: Boolean(continuous),
    interimTranscript: '',
    error: null,
  };
}

const fx = (...effects) => effects.filter(Boolean);
const startFx = () => ({ type: VOICE_EFFECT.START_RECOGNITION });
const stopFx = () => ({ type: VOICE_EFFECT.STOP_RECOGNITION });
const cancelFx = () => ({ type: VOICE_EFFECT.CANCEL_SPEECH });

// Reducer puro: (state, action) -> { state, effects }.
// Ações: ACTIVATE, DEACTIVATE, TOGGLE, SET_CONTINUOUS, INTERIM, FINAL,
// RECOGNITION_ENDED, RECOGNITION_ERROR, RESPONSE, SEND_FAILED,
// SPEECH_ENDED, BARGE_IN.
export function voiceReducer(state, action) {
  const s = state || createVoiceState();
  const type = action?.type;
  switch (type) {
    case 'SET_CONTINUOUS': {
      const continuous = Boolean(action.value);
      // Ligar durante a fala arma o "ouvido" de interrupção; desligar
      // durante a fala o desarma. Nos demais estados só muda a preferência
      // (não abre o microfone: permissão só ao ativar o modo voz).
      const effects = s.status === VOICE_STATUS.SPEAKING
        ? fx(continuous ? startFx() : stopFx())
        : [];
      return { state: { ...s, continuous }, effects };
    }

    case 'ACTIVATE': {
      if (s.status === VOICE_STATUS.LISTENING) return { state: s, effects: [] };
      const continuous = action.continuous === undefined ? s.continuous : Boolean(action.continuous);
      return {
        state: { ...s, status: VOICE_STATUS.LISTENING, continuous, interimTranscript: '', error: null },
        effects: fx(s.status === VOICE_STATUS.SPEAKING ? cancelFx() : null, startFx()),
      };
    }

    case 'DEACTIVATE':
      if (s.status === VOICE_STATUS.IDLE) return { state: { ...s, interimTranscript: '' }, effects: [] };
      return {
        state: { ...s, status: VOICE_STATUS.IDLE, interimTranscript: '', error: null },
        effects: fx(stopFx(), cancelFx()),
      };

    case 'TOGGLE': {
      // Clicar de novo: ouvindo -> desliga; falando -> interrompe e volta a
      // ouvir (barge-in manual); pensando -> desarma (a resposta não será
      // falada nem o microfone reabrirá); desligado/erro -> liga.
      if (s.status === VOICE_STATUS.LISTENING) {
        return { state: { ...s, status: VOICE_STATUS.IDLE, interimTranscript: '' }, effects: fx(stopFx()) };
      }
      if (s.status === VOICE_STATUS.SPEAKING) {
        return {
          state: { ...s, status: VOICE_STATUS.LISTENING, interimTranscript: '', error: null },
          effects: fx(cancelFx(), startFx()),
        };
      }
      if (s.status === VOICE_STATUS.THINKING) {
        return { state: { ...s, status: VOICE_STATUS.IDLE, interimTranscript: '' }, effects: [] };
      }
      return voiceReducer(s, { type: 'ACTIVATE' });
    }

    case 'INTERIM': {
      if (s.status !== VOICE_STATUS.LISTENING) return { state: s, effects: [] };
      return { state: { ...s, interimTranscript: String(action.text || '') }, effects: [] };
    }

    case 'FINAL': {
      const text = String(action.text || '').trim();
      // Transcrição final também vale durante a fala (barge-in por voz já
      // filtrado contra eco pela tela): vira o próximo comando.
      if (s.status !== VOICE_STATUS.LISTENING && s.status !== VOICE_STATUS.SPEAKING) {
        return { state: s, effects: [] };
      }
      if (!text) {
        if (s.continuous) {
          return { state: { ...s, status: VOICE_STATUS.LISTENING, interimTranscript: '' }, effects: fx(startFx()) };
        }
        return { state: { ...s, status: VOICE_STATUS.IDLE, interimTranscript: '' }, effects: fx(stopFx(), cancelFx()) };
      }
      return {
        state: { ...s, status: VOICE_STATUS.THINKING, interimTranscript: '', error: null },
        effects: fx(
          s.status === VOICE_STATUS.SPEAKING ? cancelFx() : null,
          stopFx(),
          { type: VOICE_EFFECT.SEND, text },
        ),
      };
    }

    case 'BARGE_IN': {
      // Usuário começou a falar por cima da resposta: corta a fala e segue
      // ouvindo na MESMA sessão de reconhecimento (não reinicia, para não
      // perder o começo da frase).
      if (s.status !== VOICE_STATUS.SPEAKING) return { state: s, effects: [] };
      return {
        state: { ...s, status: VOICE_STATUS.LISTENING, interimTranscript: '', error: null },
        effects: fx(cancelFx()),
      };
    }

    case 'RECOGNITION_ENDED': {
      // Sessão terminou (silêncio/timeout do navegador). Em conversa
      // contínua reabre; falando, reabre só o "ouvido" de interrupção.
      if (s.status === VOICE_STATUS.LISTENING) {
        if (s.continuous) return { state: { ...s, interimTranscript: '' }, effects: fx(startFx()) };
        return { state: { ...s, status: VOICE_STATUS.IDLE, interimTranscript: '' }, effects: [] };
      }
      if (s.status === VOICE_STATUS.SPEAKING && s.continuous) {
        return { state: s, effects: fx(startFx()) };
      }
      return { state: s, effects: [] };
    }

    case 'RECOGNITION_ERROR': {
      const kind = classifyRecognitionError(action.error);
      if (kind === 'aborted') return { state: s, effects: [] }; // fomos nós que paramos
      if (kind === 'not-allowed' || kind === 'service-not-allowed' || kind === 'audio-capture') {
        return {
          state: { ...s, status: VOICE_STATUS.ERROR, interimTranscript: '', error: kind },
          effects: fx(stopFx(), cancelFx()),
        };
      }
      // no-speech / network / desconhecido: transitório.
      if ((s.status === VOICE_STATUS.LISTENING || s.status === VOICE_STATUS.SPEAKING) && s.continuous) {
        return { state: { ...s, interimTranscript: '', error: kind }, effects: fx(startFx()) };
      }
      if (s.status === VOICE_STATUS.LISTENING) {
        return { state: { ...s, status: VOICE_STATUS.IDLE, interimTranscript: '', error: kind }, effects: [] };
      }
      return { state: { ...s, error: kind }, effects: [] };
    }

    case 'RESPONSE': {
      // Só fala se o modo voz continua armado (pensando). Se o usuário
      // desarmou durante a espera, a resposta fica só na tela.
      if (s.status !== VOICE_STATUS.THINKING) return { state: s, effects: [] };
      const text = String(action.text || '').trim();
      if (!text) {
        if (s.continuous) {
          return { state: { ...s, status: VOICE_STATUS.LISTENING }, effects: fx(startFx()) };
        }
        return { state: { ...s, status: VOICE_STATUS.IDLE }, effects: [] };
      }
      return {
        state: { ...s, status: VOICE_STATUS.SPEAKING, interimTranscript: '' },
        // Em conversa contínua o reconhecimento reabre durante a fala para
        // permitir interrupção falando por cima (com filtro de eco na tela).
        effects: fx({ type: VOICE_EFFECT.SPEAK, text }, s.continuous ? startFx() : null),
      };
    }

    case 'SEND_FAILED': {
      if (s.status !== VOICE_STATUS.THINKING) return { state: s, effects: [] };
      if (s.continuous) {
        return { state: { ...s, status: VOICE_STATUS.LISTENING, error: 'send-failed' }, effects: fx(startFx()) };
      }
      return { state: { ...s, status: VOICE_STATUS.IDLE, error: 'send-failed' }, effects: [] };
    }

    case 'VOICE_ERROR': {
      // ElevenLabs falhou de forma definitiva numa frase: a chamada PAUSA
      // mostrando o motivo exato. Nunca troca para a voz do navegador e
      // nunca pula a frase — ela fica na fila para "Tentar de novo".
      if (s.status === VOICE_STATUS.IDLE) return { state: s, effects: [] };
      return {
        state: {
          ...s, status: VOICE_STATUS.ERROR, interimTranscript: '',
          error: String(action.error || 'provider_error'),
        },
        effects: fx(stopFx()),
      };
    }

    case 'SPEECH_RESUMED': {
      // Usuário tocou "Tentar de novo" após a pausa da ElevenLabs: volta
      // a falar a MESMA frase que ficou na fila.
      if (s.status !== VOICE_STATUS.ERROR) return { state: s, effects: [] };
      return {
        state: { ...s, status: VOICE_STATUS.SPEAKING, interimTranscript: '', error: null },
        effects: fx(s.continuous ? startFx() : null),
      };
    }

    case 'ASK_REPEAT': {
      // Transcrição incerta/curta demais: pede para repetir em vez de
      // interpretar errado e sair falando uma resposta inventada.
      if (s.status !== VOICE_STATUS.LISTENING) return { state: s, effects: [] };
      return {
        state: { ...s, status: VOICE_STATUS.SPEAKING, interimTranscript: '' },
        effects: fx(
          { type: VOICE_EFFECT.SPEAK, text: 'Não entendi direito. Pode repetir, por favor?' },
          s.continuous ? startFx() : null,
        ),
      };
    }

    case 'SPEECH_ENDED': {
      if (s.status !== VOICE_STATUS.SPEAKING) return { state: s, effects: [] };
      if (s.continuous) {
        return { state: { ...s, status: VOICE_STATUS.LISTENING, interimTranscript: '' }, effects: fx(startFx()) };
      }
      return { state: { ...s, status: VOICE_STATUS.IDLE, interimTranscript: '' }, effects: fx(stopFx()) };
    }

    default:
      return { state: s, effects: [] };
  }
}

export function classifyRecognitionError(error) {
  const code = String(error?.error || error || '').toLowerCase();
  if (['not-allowed', 'service-not-allowed', 'audio-capture', 'no-speech',
    'network', 'aborted', 'language-not-supported'].includes(code)) return code;
  return 'unknown';
}

export function recognitionErrorMessage(error) {
  switch (classifyRecognitionError(error)) {
    case 'not-allowed':
    case 'service-not-allowed':
      return 'Permissão de microfone negada. Libere o microfone para este site e tente de novo.';
    case 'audio-capture':
      return 'Nenhum microfone foi encontrado neste aparelho.';
    case 'language-not-supported':
      return 'Reconhecimento em português não suportado neste navegador.';
    case 'network':
      return 'O reconhecimento de voz do navegador falhou (rede). Tente de novo.';
    case 'no-speech':
      return 'Não ouvi nada. Toque no microfone e fale de novo.';
    default:
      return 'Não foi possível usar o microfone agora.';
  }
}

// --- Capacidades do navegador ---------------------------------------------

export function getRecognitionConstructor(win) {
  if (!win) return null;
  return win.SpeechRecognition || win.webkitSpeechRecognition || null;
}

export function voiceCapabilities(win) {
  const recognition = Boolean(getRecognitionConstructor(win));
  const synthesis = Boolean(win && win.speechSynthesis
    && typeof win.SpeechSynthesisUtterance === 'function');
  return { recognition, synthesis, supported: recognition };
}

// --- Transcrição ------------------------------------------------------------

// Extrai texto final/interino de um evento onresult (ou objeto
// equivalente), escolhendo a alternativa de maior confiança de cada
// resultado (maxAlternatives > 1) e expondo a confiança do trecho final
// para a tela não transformar transcrição incerta em turno.
export function extractTranscript(event) {
  const results = event?.results || [];
  const start = Number.isInteger(event?.resultIndex) ? event.resultIndex : 0;
  let finalText = '';
  let interimText = '';
  let finalConfidence = null;
  for (let i = start; i < results.length; i += 1) {
    const result = results[i];
    let best = result?.[0] || null;
    for (let j = 1; j < (result?.length || 0); j += 1) {
      if ((result[j]?.confidence || 0) > (best?.confidence || 0)) best = result[j];
    }
    const transcript = best?.transcript || '';
    if (result?.isFinal) {
      finalText += transcript;
      const conf = Number(best?.confidence);
      if (Number.isFinite(conf) && conf > 0) {
        finalConfidence = finalConfidence === null ? conf : Math.min(finalConfidence, conf);
      }
    } else interimText += transcript;
  }
  return {
    finalText: finalText.trim(),
    interimText: interimText.trim(),
    finalConfidence,
  };
}

const NUMBER_WORDS = ['zero', 'um', 'dois', 'tres', 'quatro', 'cinco', 'seis',
  'sete', 'oito', 'nove', 'dez', 'onze', 'doze', 'treze', 'quatorze', 'quinze',
  'dezesseis', 'dezessete', 'dezoito', 'dezenove', 'vinte'];

const normalizeWords = (text) => String(text || '')
  .toLowerCase()
  .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
  .replace(/[^a-z0-9\s]/g, ' ')
  .split(/\s+/).filter(Boolean)
  // A síntese lê "3" como "três" e o reconhecimento devolve a palavra.
  .map((w) => (/^\d+$/.test(w) && NUMBER_WORDS[Number(w)]) || w);

// --- Anti-eco e qualidade do turno ouvido ----------------------------------
// Relato do Felipe: "a MI escuta sua própria voz e fica perguntando pra si
// mesma o que acabou de falar; não escuta direito, interpreta mal e já sai
// falando — rápida, mas errada". Causas: o eco só era filtrado DURANTE a
// fala (transcrição final da própria voz que chegava depois do fim da
// fala virava turno do usuário) e cada frase final era enviada na hora,
// sem esperar o usuário terminar. Correção: memória das frases faladas
// há pouco aplicada em qualquer estado, endpointing com silêncio de
// verdade juntando finais consecutivos, barge-in só com fala diferente e
// sustentada, e fragmento incerto pede repetição em vez de virar turno.

export const VOICE_ENDPOINTING = {
  // Silêncio após o último trecho final/interino antes de fechar o turno.
  silenceMs: 1200,
  // Fala diferente sustentada por este tempo (ou em 2+ resultados
  // interinos crescentes) para cortar a MI: eco solto não interrompe.
  bargeInSustainMs: 450,
  // Janela em que uma frase falada pela MI ainda pode voltar como eco.
  echoWindowMs: 25000,
  // Abaixo disso, transcrição curta é incerta demais para virar turno.
  minConfidence: 0.5,
  // Interino estável sem final (aparelhos em que a sessão contínua nunca
  // entrega final): vira turno após este tempo sem mudar, para a MI não
  // ficar "Ouvindo" para sempre com o usuário já tendo falado.
  interimStableMs: 1800,
};

// Similaridade por subsequência de palavras: a transcrição do eco costuma
// ser um trecho (às vezes com palavras trocadas) do que ela falou.
export function heardEchoRatio(heard, spoken) {
  const heardWords = normalizeWords(heard);
  const spokenWords = normalizeWords(spoken);
  if (!heardWords.length || !spokenWords.length) return 0;
  // Maior subsequência comum (ordem preservada) sobre o ouvido.
  let prev = new Array(spokenWords.length + 1).fill(0);
  for (const word of heardWords) {
    const cur = new Array(spokenWords.length + 1).fill(0);
    for (let j = 1; j <= spokenWords.length; j += 1) {
      cur[j] = word === spokenWords[j - 1]
        ? prev[j - 1] + 1
        : Math.max(prev[j], cur[j - 1]);
    }
    prev = cur;
  }
  return prev[spokenWords.length] / heardWords.length;
}

// O microfone pode captar a própria voz sintetizada saindo do
// alto-falante. Se a maior parte do ouvido é subsequência do que ela
// falou (agora ou há pouco), é eco — nunca turno do usuário.
export function isLikelyEcho(heard, spoken) {
  const heardWords = normalizeWords(heard);
  if (!heardWords.length) return true;
  const spokenWords = normalizeWords(spoken);
  if (!spokenWords.length) return false;
  const ratio = heardEchoRatio(heard, spoken);
  if (ratio >= 0.85) return true;
  // Fala com várias palavras novas é do usuário, mesmo reaproveitando
  // termos do que ela falou: anti-eco nunca descarta fala claramente
  // diferente (regressão: MI surda após o anti-eco).
  const spokenSet = new Set(spokenWords);
  const novel = heardWords.filter((w) => !spokenSet.has(w)).length;
  return ratio >= 0.65 && novel <= 2;
}

export function isBargeIn(heard, spoken) {
  const words = normalizeWords(heard);
  if (words.length < 2) return false;
  return !isLikelyEcho(heard, spoken);
}

// Comandos curtos legítimos de uma palavra; o resto de uma palavra só é
// fragmento/ruído e não vira turno.
const SHORT_COMMANDS = new Set([
  'sim', 'nao', 'para', 'pare', 'cancela', 'cancelar', 'continua',
  'continuar', 'repete', 'repetir', 'obrigado', 'obrigada', 'oi', 'ola',
  'tchau', 'espera', 'aguarda', 'pronto', 'certo', 'entendi',
]);
const FILLER_WORDS = new Set(['hum', 'ah', 'eh', 'ta', 'ne', 'ai', 'oh', 'uhum']);

// Classifica um trecho final ouvido: 'echo' (descarta), 'uncertain'
// (pede repetição) ou 'turn' (pode entrar no buffer do turno).
export function classifyHeardTurn({ text, confidence = null, recentSpoken = '' } = {}) {
  const clean = String(text || '').trim();
  const words = normalizeWords(clean);
  if (!words.length) return { kind: 'echo', text: clean };
  if (recentSpoken && isLikelyEcho(clean, recentSpoken)) {
    return { kind: 'echo', text: clean };
  }
  if (words.every((w) => FILLER_WORDS.has(w))) {
    return { kind: 'uncertain', text: clean };
  }
  if (words.length < 2 && !SHORT_COMMANDS.has(words[0])) {
    return { kind: 'uncertain', text: clean };
  }
  if (confidence !== null && confidence !== undefined
    && Number(confidence) < VOICE_ENDPOINTING.minConfidence
    && words.length < 4) {
    return { kind: 'uncertain', text: clean };
  }
  return { kind: 'turn', text: clean };
}

// Junta trechos finais consecutivos do mesmo turno sem duplicar a
// sobreposição que o reconhecimento às vezes repete entre sessões.
export function mergeTurnSegments(existing, next) {
  const a = String(existing || '').trim();
  const b = String(next || '').trim();
  if (!a) return b;
  if (!b) return a;
  const aWords = normalizeWords(a);
  const bWords = normalizeWords(b);
  const maxOverlap = Math.min(aWords.length, bWords.length);
  for (let k = maxOverlap; k > 0; k -= 1) {
    if (aWords.slice(-k).join(' ') === bWords.slice(0, k).join(' ')) {
      const rest = b.split(/\s+/).slice(k).join(' ');
      return rest ? `${a} ${rest}` : a;
    }
  }
  return `${a} ${b}`;
}

// Buffer de endpointing: o turno só fecha depois de silêncio de verdade
// (VOICE_ENDPOINTING.silenceMs sem trecho novo). Interino novo enquanto
// há trecho guardado reinicia a espera — o usuário ainda está falando.
// Rapidez não pode custar precisão: nada é enviado no meio da frase.
export function createTurnBuffer({
  silenceMs = VOICE_ENDPOINTING.silenceMs,
  interimStableMs = VOICE_ENDPOINTING.interimStableMs,
  onTurn = () => {},
  setTimeoutFn = (fn, ms) => setTimeout(fn, ms),
  clearTimeoutFn = (id) => clearTimeout(id),
} = {}) {
  let finalText = '';
  let interimText = '';
  let timer = null;
  const candidate = () => mergeTurnSegments(finalText, interimText);
  const disarm = () => {
    if (timer !== null) { clearTimeoutFn(timer); timer = null; }
  };
  const fire = (source) => {
    timer = null;
    const turn = candidate().trim();
    finalText = '';
    interimText = '';
    if (turn) onTurn(turn, { source });
  };
  const arm = (ms, source) => {
    disarm();
    timer = setTimeoutFn(() => fire(source), ms);
  };
  return {
    pushFinal(segment) {
      const clean = String(segment || '').trim();
      if (!clean) return;
      finalText = mergeTurnSegments(finalText, clean);
      // O final substitui o interino do mesmo trecho.
      interimText = '';
      arm(silenceMs, 'final');
    },
    // Interino é fala em andamento E reserva de turno: aparelhos em que
    // o reconhecimento nunca entrega final (sessão contínua no Android)
    // não podem deixar a MI "Ouvindo" para sempre. Interino que parou
    // de mudar por interimStableMs fecha o turno como reserva; interino
    // crescendo reinicia a espera, sem responder no meio da frase.
    pushInterim(segment) {
      const clean = String(segment || '').trim();
      if (!clean) {
        if (finalText) arm(silenceMs, 'final');
        return;
      }
      if (clean === interimText && timer !== null) return; // estável: não adia
      interimText = clean;
      arm(interimStableMs, 'interim');
    },
    flush(source = 'manual') {
      disarm();
      const turn = candidate().trim();
      finalText = '';
      interimText = '';
      if (turn) onTurn(turn, { source });
      return turn;
    },
    clear() {
      disarm();
      finalText = '';
      interimText = '';
    },
    pending: () => candidate(),
    hasInterim: () => Boolean(interimText),
  };
}

// --- Texto para fala ---------------------------------------------------------

export function stripMarkdownForSpeech(text) {
  let out = String(text || '');
  out = out.replace(/```[\s\S]*?```/g, ' (trecho de código na tela) ');
  out = out.replace(/`([^`]+)`/g, '$1');
  out = out.replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1');
  out = out.replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '$1');
  out = out.replace(/https?:\/\/\S+/g, 'link na tela');
  out = out.split('\n').map((line) => {
    let l = line.trim();
    if (/^\|?[\s:|-]+\|?$/.test(l) && l.includes('-')) return '';
    if (/^\|.*\|$/.test(l)) l = l.replace(/^\||\|$/g, '').split('|').map((c) => c.trim()).filter(Boolean).join(', ');
    l = l.replace(/^#{1,6}\s+/, '');
    l = l.replace(/^[-*•]\s+/, '');
    l = l.replace(/^\d+[.)]\s+/, '');
    l = l.replace(/^>\s?/, '');
    return l;
  }).filter(Boolean).join('. ');
  out = out.replace(/\*\*([^*]+)\*\*/g, '$1').replace(/\*([^*]+)\*/g, '$1');
  out = out.replace(/_{1,2}([^_]+)_{1,2}/g, '$1');
  out = out.replace(/\s+/g, ' ').replace(/\.\s*\./g, '.').trim();
  return out;
}

const FULL_TEXT_NOTE = 'Deixei a resposta completa na tela.';

// Resposta falada: íntegra se curta; se longa, primeiras frases + aviso de
// que o texto completo está na tela (nunca corta no meio de uma palavra).
export function summarizeForSpeech(text, { maxChars = 420 } = {}) {
  const clean = stripMarkdownForSpeech(text);
  if (!clean) return '';
  if (clean.length <= maxChars) return clean;
  const budget = Math.max(80, maxChars - FULL_TEXT_NOTE.length - 1);
  const sentences = clean.match(/[^.!?…]+[.!?…]+["')\]]*\s*/g) || [clean];
  let spoken = '';
  for (const sentence of sentences) {
    const piece = sentence.trim();
    if (!piece) continue;
    if (spoken && (spoken.length + 1 + piece.length) > budget) break;
    if (!spoken && piece.length > budget) break;
    spoken = spoken ? `${spoken} ${piece}` : piece;
    if (spoken.length >= budget) break;
  }
  if (!spoken) {
    const cut = clean.slice(0, budget);
    const lastSpace = cut.lastIndexOf(' ');
    spoken = `${(lastSpace > 40 ? cut.slice(0, lastSpace) : cut).trim()}…`;
  }
  if (!/[.!?…]$/.test(spoken)) spoken = `${spoken}.`;
  return `${spoken} ${FULL_TEXT_NOTE}`;
}

// --- Escolha de voz pt-BR -----------------------------------------------------

export function pickPtBrVoice(voices) {
  const list = Array.isArray(voices) ? voices.filter(Boolean) : [];
  if (!list.length) return null;
  const score = (voice) => {
    const lang = String(voice.lang || '').toLowerCase().replace('_', '-');
    const name = String(voice.name || '').toLowerCase();
    let points = 0;
    if (lang === 'pt-br') points += 100;
    else if (lang.startsWith('pt')) points += 60;
    if (/brasil|brazil|portugu/.test(name)) points += 15;
    if (/maria|francisca|luciana|fernanda|camila|vitoria|vitória/.test(name)) points += 5;
    if (voice.localService) points += 3;
    if (voice.default) points += 1;
    return points;
  };
  const ranked = [...list].sort((a, b) => score(b) - score(a));
  return score(ranked[0]) > 0 ? ranked[0] : null;
}

// --- TTS por frases a partir do streaming ------------------------------------
// Recebe o texto acumulado do stream e devolve as frases completas prontas
// para falar (baixa latência: a MI começa a falar antes da resposta acabar)
// + o resto ainda incompleto. Com flush=true, o resto também vira frase.
export function splitSpeechSentences(text, { flush = false } = {}) {
  const clean = stripMarkdownForSpeech(text);
  if (!clean) return { sentences: [], rest: '' };
  const sentences = [];
  let rest = clean;
  for (;;) {
    // Fim de frase: . ! ? … seguido de espaço/fim (não corta "3.5" nem "OS.2001").
    const match = rest.match(/^([\s\S]*?[.!?…]+["')\]]*)(\s+|$)(?=[A-ZÀ-Ú0-9"“(]|$)/);
    if (!match || !match[1].trim()) break;
    const sentence = match[1].trim();
    // Frase curta demais ("Ok.") espera juntar com a próxima, salvo no flush.
    if (sentence.length < 12 && !flush && match[2]) break;
    sentences.push(sentence);
    rest = rest.slice(match[0].length);
    if (!rest.trim()) { rest = ''; break; }
  }
  rest = rest.trim();
  if (flush && rest) {
    sentences.push(/[.!?…]$/.test(rest) ? rest : `${rest}.`);
    rest = '';
  }
  return { sentences, rest };
}

// Motivo exato do fallback da voz da MI (ElevenLabs -> navegador).
// O backend devolve código seguro; a frase aqui é acionável e nunca
// expõe chave nem corpo bruto da API.
export const VOICE_REASON_MESSAGE = {
  missing_api_key: 'Chave da ElevenLabs não configurada no servidor; cadastre nos Secrets/ambiente e republice.',
  key_rejected: 'ElevenLabs recusou a chave configurada; confira a ELEVENLABS_API_KEY no servidor.',
  quota_exceeded: 'ElevenLabs sem crédito ou no limite do plano; confira o saldo da conta.',
  rate_limited: 'ElevenLabs no limite de uso agora; tente de novo em instantes.',
  voice_not_found: 'Voice ID da MI não encontrado na ElevenLabs; confira o ELEVENLABS_VOICE_ID.',
  invalid_request: 'ElevenLabs recusou o pedido de voz (configuração inválida).',
  disabled: 'Voz da MI desligada no servidor.',
  timeout: 'ElevenLabs demorou demais para responder (timeout).',
  network: 'Falha de rede entre o servidor e a ElevenLabs.',
  provider_error: 'ElevenLabs respondeu com erro.',
  empty_text: 'Texto vazio para a voz da MI.',
};

export function voiceReasonMessage(code, fallback) {
  return VOICE_REASON_MESSAGE[code] || fallback
    || 'Voz da MI indisponível no momento.';
}

// --- Autoplay: desbloquear no gesto, nunca pausar como falha de voz -------
// No celular, audio.play() chamado depois da busca assíncrona do TTS cai
// fora do gesto do usuário e o navegador recusa com NotAllowedError. Isso
// NÃO é falha da ElevenLabs: a frase fica na fila, a escuta continua e um
// toque libera o som. A mensagem é sempre em português, nunca o texto cru
// do navegador.
export const AUTOPLAY_BLOCKED_CODE = 'autoplay_blocked';
export const AUTOPLAY_BLOCKED_MESSAGE = 'O navegador bloqueou o som da chamada. Toque em Liberar som para ouvir a frase.';

export function isAutoplayBlockedError(error) {
  return error?.code === AUTOPLAY_BLOCKED_CODE
    || error?.name === 'NotAllowedError';
}

export function autoplayBlockedError() {
  const err = new Error(AUTOPLAY_BLOCKED_MESSAGE);
  err.code = AUTOPLAY_BLOCKED_CODE;
  return err;
}

const SILENT_WAV = 'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA=';

// Desbloqueia o ÚNICO elemento de áudio da chamada dentro do gesto que a
// inicia: toca um som silencioso curtíssimo e retoma o AudioContext (o
// mesmo do analisador do avatar). Depois disso as frases seguintes tocam
// sem novo gesto. Se uma frase já está carregada/pausada (bloqueio), não
// sobrescreve o src — quem retoma é a fila, no mesmo elemento.
export async function unlockAudioElement(audio, win) {
  if (!audio) return false;
  try {
    const Ctx = win?.AudioContext || win?.webkitAudioContext;
    if (Ctx && !audio._miAnalyser) {
      const ctx = new Ctx();
      const source = ctx.createMediaElementSource(audio);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      source.connect(analyser); analyser.connect(ctx.destination);
      audio._miAnalyser = analyser; audio._miCtx = ctx;
    }
    await audio._miCtx?.resume?.();
  } catch { /* sem analisador: o desbloqueio do elemento ainda vale */ }
  const playing = audio.src && !audio.paused && !audio.ended;
  if (playing) return true;
  const hasSentence = audio.src && !String(audio.src).startsWith('data:audio/wav');
  if (hasSentence) return true; // frase aguardando liberação: não trocar
  try {
    audio.src = SILENT_WAV;
    await audio.play();
    audio.pause();
    try { audio.currentTime = 0; } catch { /* ignore */ }
    return true;
  } catch {
    return false;
  }
}

// Extrai {code, message} do erro do endpoint TTS (detail estruturado ou
// texto legado), sem nunca mostrar corpo bruto de API.
export function parseVoiceError(detail, status) {
  if (detail && typeof detail === 'object') {
    const code = detail.code || 'provider_error';
    return { code, message: voiceReasonMessage(code, detail.message) };
  }
  if (typeof detail === 'string' && detail.trim()) {
    return { code: 'provider_error', message: detail.trim() };
  }
  return {
    code: status === 429 ? 'rate_limited' : 'provider_error',
    message: voiceReasonMessage(status === 429 ? 'rate_limited' : 'provider_error'),
  };
}

// --- ElevenLabs obrigatória na chamada --------------------------------------
// Regra do Felipe: dentro da chamada a voz é SEMPRE a da MI (ElevenLabs).
// Sem pular frase e sem cair para a voz do navegador. Falha transitória
// (rede, timeout, limite, erro do provedor) tenta de novo com backoff na
// MESMA frase; falha definitiva (chave, crédito, voice ID, desligado)
// pausa a chamada com o motivo exato e a frase continua na fila para o
// "Tentar de novo" manual.

export const TTS_MAX_ATTEMPTS = 4;
export const TTS_RETRY_BASE_MS = 500;
export const TTS_RETRY_MAX_MS = 8000;

const RETRYABLE_VOICE_CODES = new Set([
  'rate_limited', 'timeout', 'network', 'provider_error',
]);

export function isRetryableVoiceError(error) {
  if (isAutoplayBlockedError(error)) return false;
  const code = String(error?.code || '');
  if (RETRYABLE_VOICE_CODES.has(code)) return true;
  // Sem código (rede do navegador até o backend): transitório.
  return !code;
}

export function voiceRetryDelayMs(attempt, baseMs = TTS_RETRY_BASE_MS) {
  const exp = baseMs * (2 ** Math.max(0, attempt - 1));
  return Math.min(TTS_RETRY_MAX_MS, exp);
}

// Fila ordenada de frases faladas: pré-busca o áudio da próxima frase
// enquanto a atual toca (janela `prefetch`), toca sempre na ordem e
// nunca descarta frase por falha — no erro definitivo ela pausa com a
// frase na cabeça da fila e `resume()` tenta a mesma frase de novo.
// `cancel()` é a única forma de esvaziar (barge-in/X/nova conversa).
export function createSpeechQueue({
  fetchAudio,
  playAudio,
  sleep = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); }),
  maxAttempts = TTS_MAX_ATTEMPTS,
  retryBaseMs = TTS_RETRY_BASE_MS,
  prefetch = 2,
  onError = () => {},
  onBlocked = () => {},
  onDrained = () => {},
} = {}) {
  let items = []; // {text, status, audio, error, attempts, fetchPromise}
  let generation = 0;
  let playing = false;
  let pausedError = null;

  const fetchWithRetry = async (item, gen) => {
    for (;;) {
      item.attempts += 1;
      try {
        const audio = await fetchAudio(item.text);
        if (gen !== generation) return null;
        item.audio = audio;
        item.status = 'ready';
        return audio;
      } catch (error) {
        if (gen !== generation) return null;
        if (!isRetryableVoiceError(error) || item.attempts >= maxAttempts) {
          item.status = 'error';
          item.error = error;
          throw error;
        }
        await sleep(voiceRetryDelayMs(item.attempts, retryBaseMs));
        if (gen !== generation) return null;
      }
    }
  };

  const ensurePrefetch = () => {
    const gen = generation;
    let window = prefetch;
    for (const item of items) {
      if (window <= 0) break;
      window -= 1;
      if (item.status === 'queued') {
        item.status = 'fetching';
        item.fetchPromise = fetchWithRetry(item, gen);
        // O erro é tratado no loop de reprodução; aqui só evita
        // unhandled rejection da pré-busca.
        item.fetchPromise.catch(() => {});
      }
    }
  };

  const pump = async () => {
    if (playing || pausedError) return;
    playing = true;
    const gen = generation;
    try {
      while (items.length && gen === generation && !pausedError) {
        ensurePrefetch();
        const item = items[0];
        try {
          if (!item.audio) await item.fetchPromise;
        } catch (error) {
          if (gen !== generation) return;
          // Frase fica na cabeça da fila: nada é pulado.
          pausedError = error;
          onError(error, item);
          return;
        }
        if (gen !== generation) return;
        try {
          await playAudio(item.audio, item);
        } catch (error) {
          if (gen !== generation) return;
          if (isAutoplayBlockedError(error)) {
            // Autoplay bloqueado não é falha de voz: a frase e o áudio
            // ficam na cabeça da fila, a escuta não para e um toque em
            // "Liberar som" retoma a MESMA frase no mesmo elemento.
            const blocked = autoplayBlockedError();
            item.status = 'blocked';
            item.error = blocked;
            pausedError = blocked;
            onBlocked(blocked, item);
            return;
          }
          // Áudio não tocou (erro do elemento): busca e tenta a
          // mesma frase de novo, com o mesmo teto de tentativas.
          item.audio = null;
          item.status = 'queued';
          if (item.attempts >= maxAttempts) {
            item.status = 'error';
            item.error = error;
            pausedError = error;
            onError(error, item);
            return;
          }
          await sleep(voiceRetryDelayMs(item.attempts, retryBaseMs));
          continue;
        }
        if (gen !== generation) return;
        items.shift();
        ensurePrefetch();
      }
      if (!items.length && gen === generation && !pausedError) onDrained();
    } finally {
      playing = false;
    }
  };

  return {
    enqueue(text) {
      const clean = String(text || '').trim();
      if (!clean) return;
      items.push({
        text: clean, status: 'queued', audio: null, error: null,
        attempts: 0, fetchPromise: null,
      });
      ensurePrefetch();
      pump();
    },
    // "Tentar de novo" após pausa: mesma frase, tentativas zeradas.
    resume() {
      if (!pausedError) return false;
      const wasBlocked = isAutoplayBlockedError(pausedError);
      pausedError = null;
      const head = items[0];
      if (head && wasBlocked && head.audio) {
        // Toque que liberou o som: toca a frase já buscada, sem nova
        // busca assíncrona que cairia fora do gesto de novo.
        head.status = 'ready';
        head.error = null;
        head.attempts = 0;
      } else if (head) {
        head.status = 'queued';
        head.audio = null;
        head.error = null;
        head.attempts = 0;
        head.fetchPromise = null;
      }
      ensurePrefetch();
      pump();
      return true;
    },
    cancel() {
      generation += 1;
      items = [];
      pausedError = null;
      playing = false;
    },
    size: () => items.length,
    pendingTexts: () => items.map((item) => item.text),
    paused: () => Boolean(pausedError),
    pausedError: () => pausedError,
  };
}

// --- Watchdog da chamada: nenhum estado espera para sempre ------------------
// Pensando sem nenhuma atividade do stream por muito tempo volta a ouvir
// (a execução continua no servidor e o resultado entra no chat). Falando
// é vigiado pela fila de áudio; ouvindo, pela sessão de reconhecimento.
export const VOICE_WATCHDOG = {
  thinkingMs: 120000,
  listeningStaleMs: 45000,
  recognitionRestartMs: 5000,
};

export function voiceWatchdogAction(status, elapsedMs) {
  if (status === VOICE_STATUS.THINKING && elapsedMs >= VOICE_WATCHDOG.thinkingMs) {
    return { type: 'SEND_FAILED' };
  }
  return null;
}
