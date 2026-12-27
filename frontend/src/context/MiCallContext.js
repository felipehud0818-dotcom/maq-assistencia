import React, {
  createContext, useCallback, useContext, useEffect, useRef, useState,
} from 'react';
import axios from 'axios';
import { toast } from 'sonner';
import { useLocation } from 'react-router-dom';
import { useAuth } from './AuthContext';
import { VoiceCall } from '../components/mi/VoiceCall';
import { MiCallFab } from '../components/mi/MiCallFab';
import {
  VOICE_STATUS, createVoiceState, voiceReducer,
  voiceCapabilities, getRecognitionConstructor, extractTranscript,
  isLikelyEcho, isBargeIn, classifyHeardTurn, createTurnBuffer,
  VOICE_ENDPOINTING, summarizeForSpeech,
  classifyRecognitionError, recognitionErrorMessage, splitSpeechSentences,
  parseVoiceError, createSpeechQueue, voiceWatchdogAction, VOICE_WATCHDOG,
  AUTOPLAY_BLOCKED_CODE, isAutoplayBlockedError, autoplayBlockedError,
  unlockAudioElement,
} from '../lib/miVoice';

// Chamada de voz GLOBAL da MI.
//
// Este provedor é montado no App, fora das rotas, e é o ÚNICO dono do
// motor de voz (reconhecimento, TTS frase a frase, barge-in e o envio da
// fala). Por isso a chamada pode começar em qualquer tela autenticada com
// acesso à MI e continua ao navegar entre páginas: sair da tela da MI só
// minimiza para o miniplayer, nunca encerra. Só o botão de encerrar (X /
// telefone) termina a chamada. Contínua por padrão, sem botão de conversa
// contínua. O microfone só abre quando o usuário inicia a chamada
// (permissão sob demanda) e nenhum áudio é gravado/enviado: só a
// transcrição em texto segue pelo mesmo endpoint de streaming do chat.
//
// Conversa: a chamada é amarrada à conversa ABERTA na tela da MI, que a
// registra aqui (inclusive null = chat novo). Iniciar a voz num chat novo
// começa contexto novo automaticamente — nada de reusar a última conversa
// para sempre. Fora da tela da MI, vale a última conversa registrada nesta
// sessão (sem persistir entre aberturas do sistema).
//
// Logout ou troca de usuário encerra a chamada e limpa o estado; sem
// usuário (ou sem acesso à MI) não há botão flutuante nem microfone.

const API = `${process.env.REACT_APP_BACKEND_URL || ''}/api`;

// Páginas públicas: nunca mostrar o botão de chamada nelas, mesmo logado.
const PUBLIC_PATHS = ['/login', '/track/', '/sign/', '/os/', '/o/', '/os-view/', '/p/', '/produto/'];
const isPublicPath = (pathname) => PUBLIC_PATHS.some(
  (p) => pathname === p.replace(/\/$/, '') || pathname.startsWith(p),
);

const MiCallContext = createContext(null);

export const useMiCall = () => {
  const ctx = useContext(MiCallContext);
  if (!ctx) throw new Error('useMiCall must be used within a MiCallProvider');
  return ctx;
};

export const MiCallProvider = ({ children }) => {
  const { user, token } = useAuth();
  const location = useLocation();
  const userKey = user ? String(user.user_id || user.email || '') : '';
  const canUseMi = Boolean(user && (user.pages || []).includes('mi'));

  const [caps] = useState(() => (typeof window === 'undefined'
    ? { recognition: false, synthesis: false, supported: false }
    : voiceCapabilities(window)));
  const [voice, setVoice] = useState(() => createVoiceState());
  const [callOpen, setCallOpen] = useState(false);
  const [minimized, setMinimized] = useState(false);
  const [startedAt, setStartedAt] = useState(null);
  const [conversationId, setConversationId] = useState(null);
  const [callMessages, setCallMessages] = useState([]);
  const [voiceSending, setVoiceSending] = useState(false);
  const [streamText, setStreamText] = useState('');
  const [audioLevel, setAudioLevel] = useState(0); // nível da voz da MI (anel do avatar)
  const [voiceReason, setVoiceReason] = useState(null); // {code,message} da pausa da ElevenLabs

  const voiceRef = useRef(voice);
  const callOpenRef = useRef(false);
  const conversationIdRef = useRef(null);
  const userKeyRef = useRef('');
  const tokenRef = useRef(token);
  tokenRef.current = token;
  const recognitionRef = useRef(null);
  const recognitionActiveRef = useRef(false);
  const recognitionEndedAtRef = useRef(0);
  const restartTimerRef = useRef(null);
  const utteranceIdRef = useRef(0);
  const spokenTextRef = useRef('');
  const dispatchVoiceRef = useRef(null);
  const synthesisWarnedRef = useRef(false);
  const speechQueueRef = useRef(0); // frases TTS enfileiradas/falando
  const streamSpeechRef = useRef(null); // TTS por frases do streaming
  const sendingRef = useRef(false); // envio da fala em andamento
  const typedBusyRef = useRef(false); // envio digitado na tela da MI
  const currentRequestIdRef = useRef(null);
  const subscribersRef = useRef(new Set());
  const audioRef = useRef(null); // <audio> único da voz ElevenLabs
  const audioUnlockedRef = useRef(false); // desbloqueado no gesto inicial
  const fetchAbortsRef = useRef(new Set()); // buscas TTS em andamento
  const speechQueueObjRef = useRef(null); // fila de frases (ElevenLabs)
  const currentPlayRef = useRef(null); // resolve da frase tocando (barge-in)
  const levelRafRef = useRef(null);
  const registeredIdRef = useRef(null); // conversa aberta na tela da MI
  const registeredKnownRef = useRef(false); // a tela da MI já registrou?
  const callGenerationRef = useRef(0); // invalida envios de contexto antigo
  const recognitionStartedAtRef = useRef(0);
  const recognitionLastResultAtRef = useRef(0);
  const recognitionErrorsRef = useRef(0);
  const lastStreamActivityRef = useRef(0);
  const statusSinceRef = useRef(Date.now());
  // Anti-eco: frases que a MI falou há pouco. A transcrição final da
  // própria voz pode chegar DEPOIS do fim da fala; sem esta memória ela
  // virava "pergunta do usuário" e a MI respondia a si mesma.
  const recentSpokenRef = useRef([]); // [{text, at}]
  const turnBufferRef = useRef(null); // endpointing do turno do usuário
  const bargeCandidateRef = useRef(null); // {text, since, hits}
  const lastAskRepeatRef = useRef(0);

  // --- Conversa -----------------------------------------------------------

  const adoptConversation = useCallback((id) => {
    const next = id || null;
    conversationIdRef.current = next;
    registeredIdRef.current = next;
    registeredKnownRef.current = true;
    setConversationId(next);
  }, []);

  // A tela da MI registra a conversa ativa (inclusive null = conversa
  // nova). Com a chamada fechada, o registro vira o vínculo da próxima
  // chamada; com ela aberta, trocar de conversa não arrasta o histórico
  // (a tela encerra a chamada ao trocar, e o próximo início vincula a
  // conversa então aberta).
  const registerConversation = useCallback((id) => {
    const next = id || null;
    registeredIdRef.current = next;
    registeredKnownRef.current = true;
    if (!callOpenRef.current) adoptConversation(next);
  }, [adoptConversation]);

  const appendCallMessage = useCallback((message) => {
    if (!message) return;
    setCallMessages((prev) => (prev.some((m) => m.id === message.id)
      ? prev
      : [...prev, message].slice(-12)));
  }, []);

  // A tela da MI semeia as mensagens recentes da conversa ativa para a
  // tela de chamada mostrar o contexto (dedup por id no append).
  const seedCallMessages = useCallback((messages) => {
    if (!Array.isArray(messages) || !messages.length) return;
    setCallMessages(messages.slice(-12));
  }, []);

  const emitMessage = useCallback((message, convId) => {
    subscribersRef.current.forEach((cb) => {
      try { cb({ message, conversationId: convId || null }); } catch { /* assinante quebrado não derruba a chamada */ }
    });
  }, []);

  const subscribeMessages = useCallback((cb) => {
    subscribersRef.current.add(cb);
    return () => subscribersRef.current.delete(cb);
  }, []);

  // --- Motor de voz (único; movido da tela da MI sem duplicar) ------------

  const recentSpokenText = useCallback(() => {
    const cutoff = Date.now() - VOICE_ENDPOINTING.echoWindowMs;
    recentSpokenRef.current = recentSpokenRef.current
      .filter((entry) => entry.at >= cutoff);
    return recentSpokenRef.current.map((entry) => entry.text).join(' ');
  }, []);

  const askRepeat = useCallback(() => {
    if (Date.now() - lastAskRepeatRef.current <= 8000) return;
    lastAskRepeatRef.current = Date.now();
    streamSpeechRef.current = {
      buffer: '', spoken: 1, finished: true, cancelled: false,
    };
    dispatchVoiceRef.current?.({ type: 'ASK_REPEAT' });
  }, []);

  // Buffer de endpointing: junta finais consecutivos e só fecha o turno
  // após silêncio de verdade — nada de responder no meio da frase. Se o
  // aparelho nunca entregar final, o interino estável fecha o turno
  // como reserva (classificado aqui: eco descarta, incerto pede
  // repetição, fala real vira turno).
  const getTurnBuffer = useCallback(() => {
    if (!turnBufferRef.current) {
      turnBufferRef.current = createTurnBuffer({
        onTurn: (text, meta) => {
          if (voiceRef.current.status !== VOICE_STATUS.LISTENING) return;
          const heard = classifyHeardTurn({
            text, recentSpoken: recentSpokenText(),
          });
          if (heard.kind === 'echo') return;
          if (heard.kind === 'uncertain' && meta?.source === 'interim') {
            askRepeat();
            return;
          }
          dispatchVoiceRef.current?.({ type: 'FINAL', text });
        },
      });
    }
    return turnBufferRef.current;
  }, [recentSpokenText, askRepeat]);

  const stopRecognition = useCallback(() => {
    if (restartTimerRef.current) { clearTimeout(restartTimerRef.current); restartTimerRef.current = null; }
    try { recognitionRef.current?.stop(); } catch { /* já parado */ }
  }, []);

  const cancelSpeech = useCallback(() => {
    utteranceIdRef.current += 1; // invalida callbacks da fala interrompida
    speechQueueRef.current = 0;
    spokenTextRef.current = '';
    if (streamSpeechRef.current) streamSpeechRef.current.cancelled = true;
    speechQueueObjRef.current?.cancel();
    fetchAbortsRef.current.forEach((c) => { try { c.abort(); } catch { /* já abortado */ } });
    fetchAbortsRef.current.clear();
    if (currentPlayRef.current) { currentPlayRef.current(); currentPlayRef.current = null; }
    if (audioRef.current) {
      try { audioRef.current.pause(); audioRef.current.removeAttribute('src'); } catch { /* ignore */ }
    }
    setAudioLevel(0);
  }, []);

  const startRecognition = useCallback(() => {
    const status = voiceRef.current.status;
    if (status !== VOICE_STATUS.LISTENING && status !== VOICE_STATUS.SPEAKING) return;
    if (recognitionActiveRef.current) return;
    // Evita loop apertado de reabertura após silêncio/erro do navegador;
    // erros seguidos espaçam a reabertura (backoff até 5s).
    const minGap = Math.min(800, 250 * (2 ** recognitionErrorsRef.current));
    const sinceEnd = Date.now() - recognitionEndedAtRef.current;
    if (recognitionEndedAtRef.current && sinceEnd < minGap) {
      if (restartTimerRef.current) clearTimeout(restartTimerRef.current);
      restartTimerRef.current = setTimeout(() => startRecognition(), minGap - sinceEnd);
      return;
    }
    const Recognition = getRecognitionConstructor(window);
    if (!Recognition) return;
    const recognition = new Recognition();
    recognition.lang = 'pt-BR';
    recognition.interimResults = true;
    // Sessão curta (continuous=false): no Android a sessão contínua
    // frequentemente nunca entrega resultado final e a MI ficava
    // "Ouvindo" para sempre. Finais consecutivos são juntados pelo
    // buffer de endpointing e a sessão reabre entre trechos; interino
    // estável é a reserva se nem assim vier final.
    recognition.continuous = false;
    recognition.maxAlternatives = 3;
    recognition.onstart = () => {
      recognitionActiveRef.current = true;
      recognitionStartedAtRef.current = Date.now();
    };
    recognition.onresult = (event) => {
      recognitionLastResultAtRef.current = Date.now();
      recognitionErrorsRef.current = 0;
      const { finalText, interimText, finalConfidence } = extractTranscript(event);
      const current = voiceRef.current.status;
      const recent = recentSpokenText();
      const buffer = getTurnBuffer();
      if (current === VOICE_STATUS.SPEAKING) {
        // Ouvido de interrupção com anti-eco: a própria voz nunca gera
        // turno. Barge-in só com fala claramente diferente e sustentada
        // (interinos crescentes), cortando o áudio e ouvindo o restante.
        if (interimText && isBargeIn(interimText, recent)) {
          const now = Date.now();
          const candidate = bargeCandidateRef.current;
          if (candidate && interimText.length >= candidate.text.length) {
            candidate.text = interimText;
            candidate.hits += 1;
          } else {
            bargeCandidateRef.current = { text: interimText, since: now, hits: 1 };
          }
          const c = bargeCandidateRef.current;
          if (c.hits >= 2 || now - c.since >= VOICE_ENDPOINTING.bargeInSustainMs) {
            bargeCandidateRef.current = null;
            dispatchVoiceRef.current?.({ type: 'BARGE_IN' });
            dispatchVoiceRef.current?.({ type: 'INTERIM', text: interimText });
          }
          return;
        }
        if (interimText) bargeCandidateRef.current = null; // era eco
        if (finalText) {
          const heard = classifyHeardTurn({
            text: finalText, confidence: finalConfidence, recentSpoken: recent,
          });
          const words = finalText.trim().split(/\s+/).length;
          // Final diferente e substancial durante a fala também é
          // interrupção; fragmento solto é tratado como eco/ruído.
          if (heard.kind === 'turn' && words >= 3) {
            bargeCandidateRef.current = null;
            dispatchVoiceRef.current?.({ type: 'BARGE_IN' });
            buffer.pushFinal(finalText);
          }
        }
        return;
      }
      if (current !== VOICE_STATUS.LISTENING) return;
      if (interimText) {
        // Mostra o que está sendo ouvido (o usuário vê que ela escuta);
        // só entra no buffer se não for eco da própria voz.
        dispatchVoiceRef.current?.({ type: 'INTERIM', text: interimText });
        if (!isLikelyEcho(interimText, recent)) {
          buffer.pushInterim(interimText);
        }
      }
      if (finalText) {
        const heard = classifyHeardTurn({
          text: finalText, confidence: finalConfidence, recentSpoken: recent,
        });
        if (heard.kind === 'echo') return; // própria voz: nunca vira turno
        if (heard.kind === 'uncertain') {
          if (buffer.pending()) { buffer.pushFinal(finalText); return; }
          // Incerto/curto demais: pede repetição em vez de interpretar
          // errado. Cooldown evita loop de pedidos.
          askRepeat();
          return;
        }
        buffer.pushFinal(finalText);
      }
    };
    recognition.onerror = (event) => {
      const kind = classifyRecognitionError(event);
      // no-speech/aborted são o ciclo normal entre sessões: não podem
      // espaçar a reabertura e deixar a MI surda por segundos.
      if (!['no-speech', 'aborted'].includes(kind)) {
        recognitionErrorsRef.current += 1;
      }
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
  }, [recentSpokenText, getTurnBuffer, askRepeat]);

  // Desbloqueio de autoplay: chamado SINCRONAMENTE no gesto que inicia/
  // expande a chamada ou toca "Liberar som". Cria/reusa o único elemento
  // de áudio e toca um som silencioso nele; as frases da ElevenLabs, que
  // chegam depois de busca assíncrona, tocam então sem novo gesto.
  const unlockCallAudio = useCallback(() => {
    if (!audioRef.current) audioRef.current = new Audio();
    unlockAudioElement(audioRef.current, window)
      .then((ok) => { if (ok) audioUnlockedRef.current = true; })
      .catch(() => {});
  }, []);

  // Voz da MI na chamada é SEMPRE ElevenLabs (regra do Felipe): sem
  // pular frase e sem cair para a voz do navegador. A fila busca o áudio
  // da próxima frase enquanto a atual toca, tenta de novo com backoff na
  // mesma frase em falha transitória e, na falha definitiva, pausa a
  // chamada com o motivo exato — a frase fica na fila para o
  // "Tentar de novo". A chave nunca vem para o navegador.
  const fetchSentenceAudio = useCallback(async (spoken) => {
    const controller = new AbortController();
    fetchAbortsRef.current.add(controller);
    try {
      const res = await fetch(`${API}/mi/voice/tts`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tokenRef.current}` },
        body: JSON.stringify({ text: spoken }),
        signal: controller.signal,
      });
      if (!res.ok) {
        let detail = null;
        try { detail = (await res.json())?.detail || null; } catch { /* sem corpo */ }
        const parsed = parseVoiceError(detail, res.status);
        const err = new Error(parsed.message);
        err.code = parsed.code;
        throw err;
      }
      return await res.blob();
    } catch (e) {
      if (e?.name === 'AbortError') {
        const err = new Error('Busca de voz interrompida.');
        err.code = 'aborted';
        throw err;
      }
      throw e;
    } finally {
      fetchAbortsRef.current.delete(controller);
    }
  }, []);

  const playSentenceAudio = useCallback((blob) => new Promise((resolve, reject) => {
    const objectUrl = URL.createObjectURL(blob);
    const audio = audioRef.current || new Audio();
    audioRef.current = audio;
    audio.src = objectUrl;
    let settled = false;
    // Frase tem no máximo ~600 caracteres; se o áudio não termina, a
    // fila busca e tenta a mesma frase de novo em vez de travar falando.
    const timer = setTimeout(() => finish(new Error('O áudio da voz não terminou.')), 75000);
    const finish = (error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (currentPlayRef.current === finishOk) currentPlayRef.current = null;
      setAudioLevel(0);
      URL.revokeObjectURL(objectUrl);
      if (error) reject(error); else resolve();
    };
    const finishOk = () => {
      setVoiceReason((prev) => (prev?.code === AUTOPLAY_BLOCKED_CODE ? null : prev));
      finish(null);
    };
    currentPlayRef.current = finishOk;
    audio.onended = finishOk;
    audio.onerror = () => finish(new Error('O áudio da voz falhou ao tocar.'));
    // Nível aproximado do áudio para o anel do avatar.
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx && !audio._miAnalyser) {
        const ctx = new Ctx();
        const source = ctx.createMediaElementSource(audio);
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 256;
        source.connect(analyser); analyser.connect(ctx.destination);
        audio._miAnalyser = analyser; audio._miCtx = ctx;
      }
      const analyser = audio._miAnalyser;
      if (analyser) {
        audio._miCtx?.resume?.();
        const data = new Uint8Array(analyser.frequencyBinCount);
        const tick = () => {
          if (settled || audio.paused || audio.ended) { setAudioLevel(0); return; }
          analyser.getByteTimeDomainData(data);
          let sum = 0;
          for (let i = 0; i < data.length; i += 1) { const v = (data[i] - 128) / 128; sum += v * v; }
          setAudioLevel(Math.min(1, Math.sqrt(sum / data.length) * 3));
          levelRafRef.current = requestAnimationFrame(tick);
        };
        tick();
      }
    } catch { /* sem analisador: anel pulsa pelo estado */ }
    audio.play().catch((e) => {
      // NotAllowedError = autoplay fora do gesto: vira aviso em português
      // pedindo um toque, nunca o texto cru do navegador nem falha de voz.
      if (isAutoplayBlockedError(e)) { finish(autoplayBlockedError()); return; }
      finish(e instanceof Error ? e : new Error('Não foi possível tocar a voz da MI.'));
    });
  }), []);

  const getSpeechQueue = useCallback(() => {
    if (!speechQueueObjRef.current) {
      speechQueueObjRef.current = createSpeechQueue({
        fetchAudio: fetchSentenceAudio,
        playAudio: playSentenceAudio,
        onError: (error) => {
          // Pausa clara com o motivo exato; a frase continua na fila.
          const reason = {
            code: error?.code || 'provider_error',
            message: error?.message || 'Voz da MI indisponível no momento.',
          };
          setVoiceReason(reason);
          toast.error(`Voz da MI pausada: ${reason.message}`);
          dispatchVoiceRef.current?.({ type: 'VOICE_ERROR', error: reason.code });
        },
        onBlocked: (error) => {
          // Som bloqueado pelo navegador: aviso curto em português e a
          // escuta CONTINUA (sem VOICE_ERROR); a frase fica na fila para
          // o toque em "Liberar som".
          setVoiceReason({ code: AUTOPLAY_BLOCKED_CODE, message: error.message });
          toast.info(error.message);
        },
        onDrained: () => {
          speechQueueRef.current = 0;
          const stream = streamSpeechRef.current;
          if (!stream || stream.finished) {
            spokenTextRef.current = '';
            dispatchVoiceRef.current?.({ type: 'SPEECH_ENDED' });
          }
        },
      });
    }
    return speechQueueObjRef.current;
  }, [fetchSentenceAudio, playSentenceAudio]);

  // Enfileira uma frase sem cancelar as anteriores: é assim que a
  // resposta do streaming é falada frase a frase, com baixa latência.
  // SPEECH_ENDED só dispara quando a fila esvazia E o stream terminou.
  const enqueueSentence = useCallback((sentence) => {
    const spoken = String(sentence || '').trim();
    if (!spoken) return;
    spokenTextRef.current = `${spokenTextRef.current} ${spoken}`.trim();
    recentSpokenRef.current = [
      ...recentSpokenRef.current.slice(-11),
      { text: spoken, at: Date.now() },
    ];
    const queue = getSpeechQueue();
    queue.enqueue(spoken);
    speechQueueRef.current = queue.size();
  }, [getSpeechQueue]);

  const speakText = useCallback((text) => {
    const spoken = summarizeForSpeech(text);
    if (!spoken) {
      dispatchVoiceRef.current?.({ type: 'SPEECH_ENDED' });
      return;
    }
    // Primeira frase do streaming já entra na fila; as seguintes são
    // enfileiradas pelo streaming. Fora do streaming, fala o resumo.
    enqueueSentence(spoken);
  }, [enqueueSentence]);

  // --- Envio da fala: mesmo streaming do chat, TTS por frases, fallback ---

  // Acompanha uma execução pelo servidor até terminar (pausa enquanto a tela está oculta).
  const recoverRun = useCallback(async (requestId) => {
    const started = Date.now();
    while (Date.now() - started < 15 * 60 * 1000) {
      if (document.hidden) {
        await new Promise((r) => { const on = () => { document.removeEventListener('visibilitychange', on); r(); }; document.addEventListener('visibilitychange', on); });
      }
      try {
        const { data: p } = await axios.get(`${API}/mi/progress/${requestId}`, {
          headers: { Authorization: `Bearer ${tokenRef.current}` },
        });
        if (p?.status === 'completed' && p.conversation_id) {
          const { data: list } = await axios.get(`${API}/mi/conversations/${p.conversation_id}/messages`, {
            headers: { Authorization: `Bearer ${tokenRef.current}` },
          });
          // Pronto só com a resposta final (a confirmação prévia da
          // frente 1 entra antes e não conta como conclusão).
          const finals = list.filter((m) => m.role === 'assistant'
            && m.kind !== 'confirmation');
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
      await new Promise((r) => setTimeout(r, 2000));
    }
    throw new Error('A MI ainda está trabalhando — o resultado aparece no chat e por notificação.');
  }, []);

  const completeExchange = useCallback((completed, generation) => {
    if (generation !== undefined && generation !== callGenerationRef.current) {
      // Conversa nova/encerrada no meio: o resultado fica no histórico
      // da conversa antiga no servidor, sem arrastar o contexto atual.
      return { content: '', actions: [] };
    }
    if (completed?.conversation_id) adoptConversation(completed.conversation_id);
    if (completed?.message) {
      appendCallMessage(completed.message);
      emitMessage(completed.message, completed.conversation_id || conversationIdRef.current);
    }
    return {
      content: completed?.message?.content || '',
      actions: completed?.message?.actions || [],
    };
  }, [adoptConversation, appendCallMessage, emitMessage]);

  const tryStreamVoiceChat = useCallback(async (msg, requestId, hooks = {}) => {
    let response;
    try {
      response = await fetch(`${API}/mi/chat/stream`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${tokenRef.current}` },
        body: JSON.stringify({
          message: msg, conversation_id: conversationIdRef.current, request_id: requestId, attachments: [],
        }),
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
      let chunkRead;
      // Celular em segundo plano / rede caiu: a execução continua no servidor.
      try { chunkRead = await reader.read(); } catch { break; }
      const { done, value } = chunkRead;
      if (done) break;
      lastStreamActivityRef.current = Date.now();
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split('\n\n');
      buffer = chunks.pop() || '';
      for (const chunk of chunks) {
        const eventLine = chunk.split('\n').find((l) => l.startsWith('event:'));
        const dataLine = chunk.split('\n').find((l) => l.startsWith('data:'));
        if (!dataLine) continue;
        const data = JSON.parse(dataLine.slice(5).trim());
        const event = eventLine ? eventLine.slice(6).trim() : '';
        if (event === 'task.confirmation' || event === 'task.steering') {
          // Frente 1: confirmação de entendimento chega antes de
          // qualquer ferramenta — fala na hora e libera a conversa; a
          // tarefa segue em segundo plano e avisa ao terminar.
          if (data.message && hooks.generation === callGenerationRef.current) {
            appendCallMessage(data.message);
            emitMessage(data.message,
              data.conversation_id || conversationIdRef.current);
          }
          hooks.onConfirmation?.(data);
        } else if (event === 'text.delta') {
          setStreamText((prev) => prev + (data.text || ''));
          // Voz: fala frase a frase conforme o texto chega (baixa
          // latência), sem esperar a resposta inteira.
          const stream = streamSpeechRef.current;
          const voiceStatus = voiceRef.current.status;
          if (stream && !stream.cancelled && !stream.background
            && (voiceStatus === VOICE_STATUS.THINKING
              || voiceStatus === VOICE_STATUS.SPEAKING)) {
            stream.buffer += data.text || '';
            const { sentences, rest } = splitSpeechSentences(stream.buffer);
            stream.buffer = rest;
            sentences.forEach((sentence) => {
              stream.spoken += 1;
              if (stream.spoken === 1) {
                // Primeira frase: entra em "falando" e arma o ouvido de
                // barge-in (reconhecimento durante a fala).
                dispatchVoiceRef.current?.({ type: 'RESPONSE', text: sentence });
              } else {
                enqueueSentence(sentence);
              }
            });
          }
        } else if (event === 'run.completed') {
          completed = data;
          const stream = streamSpeechRef.current;
          if (stream && !stream.cancelled && stream.spoken > 0) {
            const { sentences } = splitSpeechSentences(stream.buffer, { flush: true });
            stream.buffer = '';
            sentences.forEach((sentence) => { stream.spoken += 1; enqueueSentence(sentence); });
          }
        } else if (event === 'run.failed') {
          failed = data.cancelled ? 'Solicitação cancelada.' : (data.detail || 'Erro ao falar com a Mi');
        }
      }
    }
    if (failed) throw new Error(failed);
    if (!completed) {
      // Conexão caiu antes do fim: retoma pelo servidor, sem reenviar o
      // pedido e sem duplicar execução.
      completed = await recoverRun(requestId);
    }
    return completeExchange(completed, hooks.generation);
  }, [enqueueSentence, recoverRun, completeExchange,
    appendCallMessage, emitMessage]);

  // Frente 1: falar de novo nunca espera a tarefa anterior (nem envio
  // digitado). Tarefa confirma na hora ("Entendi. Vou...") e segue em
  // segundo plano; a conversa libera e, ao terminar, a MI avisa falando.
  // Pergunta simples segue o caminho direto de sempre.
  const sendVoiceMessage = useCallback(async (text) => {
    const msg = String(text || '').trim();
    if (!msg) return null;
    const generation = callGenerationRef.current;
    lastStreamActivityRef.current = Date.now();
    const requestId = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    currentRequestIdRef.current = requestId;
    sendingRef.current = true;
    setVoiceSending(true);
    const userMessage = { id: `tmp-${requestId}`, role: 'user', content: msg };
    appendCallMessage(userMessage);
    emitMessage(userMessage, conversationIdRef.current);
    let detached = false;
    let resolveEarly;
    const early = new Promise((resolve) => { resolveEarly = resolve; });
    const run = (async () => {
      try {
        const streamed = await tryStreamVoiceChat(msg, requestId, {
          onConfirmation: (data) => {
            if (generation !== callGenerationRef.current) return;
            detached = true;
            const stream = streamSpeechRef.current;
            if (stream) {
              stream.background = true; // delta não fala por cima
              stream.finished = true;
            }
            setVoiceSending(false);
            resolveEarly(data);
          },
          generation,
        });
        const result = streamed || completeExchange(await (async () => {
          const res = await axios.post(`${API}/mi/chat`, {
            message: msg, conversation_id: conversationIdRef.current,
            request_id: requestId, attachments: [],
          }, { headers: { Authorization: `Bearer ${tokenRef.current}` } });
          return { conversation_id: res.data.conversation_id,
                   message: res.data.message };
        })(), generation);
        if (detached && result?.content && callOpenRef.current) {
          // Aviso de conclusão da tarefa em segundo plano.
          const pending = (result.actions || [])
            .some((a) => a.status === 'pending');
          const notice = pending
            ? `Terminei e há uma ação aguardando sua confirmação na tela. ${result.content}`
            : `Terminei. ${result.content}`;
          const { sentences } = splitSpeechSentences(notice, { flush: true });
          if (sentences.length) {
            streamSpeechRef.current = { buffer: '', spoken: sentences.length,
              finished: true, cancelled: false, background: true };
            if (voiceRef.current.status === VOICE_STATUS.LISTENING
              || voiceRef.current.status === VOICE_STATUS.THINKING) {
              dispatchVoiceRef.current?.({ type: 'RESPONSE', text: sentences[0] });
              sentences.slice(1).forEach((sentence) => enqueueSentence(sentence));
            } else {
              sentences.forEach((sentence) => enqueueSentence(sentence));
            }
          }
        }
        return result;
      } catch (e) {
        const detail = e?.response?.data?.detail || e?.message || 'Erro ao falar com a Mi';
        toast.error(detail);
        return null;
      } finally {
        sendingRef.current = false;
        if (!detached) setVoiceSending(false);
        if (currentRequestIdRef.current === requestId) {
          currentRequestIdRef.current = null;
        }
      }
    })();
    const first = await Promise.race([
      run,
      early.then((data) => ({ content: data.text || '', actions: [],
        background: true, task_id: data.task_id || requestId })),
    ]);
    return first;
  }, [appendCallMessage, emitMessage, tryStreamVoiceChat, completeExchange,
    enqueueSentence]);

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
          // Frente 1: nova fala NÃO espera tarefa/envio anterior — o
          // backend encaixa como complemento, tarefa paralela ou
          // resposta rápida, e a confirmação é falada na hora.
          if (!callOpenRef.current) return;
          streamSpeechRef.current = { buffer: '', spoken: 0, finished: false, cancelled: false };
          const result = await sendVoiceMessage(effect.text);
          const stream = streamSpeechRef.current;
          if (result?.content) {
            const pending = (result.actions || []).some((a) => a.status === 'pending');
            if (stream && stream.spoken > 0 && !stream.cancelled) {
              // Já falou frase a frase durante o streaming.
              if (pending) enqueueSentence('Há uma ação aguardando sua confirmação na tela.');
              stream.finished = true;
              if (speechQueueRef.current === 0) {
                dispatchVoiceRef.current?.({ type: 'SPEECH_ENDED' });
              }
            } else {
              if (stream) stream.finished = true;
              dispatchVoiceRef.current?.({
                type: 'RESPONSE',
                // Aviso primeiro: não some no resumo de respostas longas.
                text: pending
                  ? `Há uma ação aguardando sua confirmação na tela. ${result.content}`
                  : result.content,
              });
            }
          } else {
            if (stream) stream.finished = true;
            dispatchVoiceRef.current?.({ type: 'SEND_FAILED' });
          }
        })();
      }
    }
  }, [startRecognition, stopRecognition, cancelSpeech, speakText, enqueueSentence, sendVoiceMessage]);

  useEffect(() => { dispatchVoiceRef.current = dispatchVoice; }, [dispatchVoice]);

  useEffect(() => () => {
    if (restartTimerRef.current) clearTimeout(restartTimerRef.current);
    try { recognitionRef.current?.abort(); } catch { /* já parado */ }
  }, []);

  // --- Ciclo de vida da chamada -------------------------------------------

  const endCall = useCallback(() => {
    callOpenRef.current = false;
    callGenerationRef.current += 1; // resultado tardio não reabre contexto
    turnBufferRef.current?.clear();
    bargeCandidateRef.current = null;
    recentSpokenRef.current = [];
    dispatchVoiceRef.current?.({ type: 'DEACTIVATE' });
    setCallOpen(false);
    setMinimized(false);
    setStartedAt(null);
    setCallMessages([]);
    setStreamText('');
    setVoiceReason(null);
  }, []);

  // Inicia (ou expande) a chamada de qualquer tela, amarrada à conversa
  // aberta na tela da MI: chat novo (null) começa contexto novo na hora,
  // sem reusar conversa antiga. Sem suporte de reconhecimento, abre a
  // tela cheia com o aviso claro, sem microfone.
  const canUseMiRef = useRef(false);
  canUseMiRef.current = canUseMi;
  const startCall = useCallback(() => {
    if (!userKeyRef.current || !canUseMiRef.current) return;
    unlockCallAudio(); // dentro do gesto: libera o som das frases seguintes
    if (!callOpenRef.current) {
      callOpenRef.current = true;
      callGenerationRef.current += 1;
      setStartedAt(Date.now());
      setCallMessages([]);
      setStreamText('');
      setVoiceReason(null);
      if (registeredKnownRef.current) {
        conversationIdRef.current = registeredIdRef.current;
        setConversationId(registeredIdRef.current);
      }
    }
    setCallOpen(true);
    setMinimized(false);
    if (!caps.recognition) return;
    // Chamada pausada pela ElevenLabs: expandir não descarta a frase da
    // fila; quem retoma é o "Tentar de novo" na tela da chamada.
    if (speechQueueObjRef.current?.paused()) return;
    if (voiceRef.current.status === VOICE_STATUS.IDLE
      || voiceRef.current.status === VOICE_STATUS.ERROR) {
      dispatchVoiceRef.current?.({ type: 'ACTIVATE' });
    }
  }, [caps.recognition, unlockCallAudio]);

  // Botão "nova conversa" dentro da chamada: contexto novo na hora, sem
  // encerrar a chamada. O reinício automático ao iniciar a voz num chat
  // novo continua valendo; este botão é o atalho manual.
  const startNewConversation = useCallback(() => {
    unlockCallAudio();
    callGenerationRef.current += 1;
    turnBufferRef.current?.clear();
    bargeCandidateRef.current = null;
    recentSpokenRef.current = [];
    cancelSpeech();
    adoptConversation(null);
    setCallMessages([]);
    setStreamText('');
    setVoiceReason(null);
    subscribersRef.current.forEach((cb) => {
      try { cb({ type: 'conversation-reset', conversationId: null }); } catch { /* ignore */ }
    });
    if (callOpenRef.current && caps.recognition) {
      dispatchVoiceRef.current?.({ type: 'ACTIVATE' });
    }
  }, [adoptConversation, cancelSpeech, caps.recognition, unlockCallAudio]);

  const minimizeCall = useCallback(() => setMinimized(true), []);
  const expandCall = useCallback(() => {
    unlockCallAudio();
    setMinimized(false);
  }, [unlockCallAudio]);
  // "Tentar de novo": se a ElevenLabs pausou a chamada, retoma a MESMA
  // frase da fila; senão, reativa o microfone.
  const retryCall = useCallback(() => {
    unlockCallAudio(); // gesto do toque libera o elemento antes de retomar
    const queue = speechQueueObjRef.current;
    if (queue?.paused()) {
      const blocked = isAutoplayBlockedError(queue.pausedError());
      setVoiceReason(null);
      // Bloqueio de som nunca parou a escuta: retoma a frase sem mexer
      // no estado. Pausa de voz de verdade volta via SPEECH_RESUMED.
      if (!blocked) dispatchVoiceRef.current?.({ type: 'SPEECH_RESUMED' });
      queue.resume();
      return;
    }
    dispatchVoiceRef.current?.({ type: 'ACTIVATE' });
  }, [unlockCallAudio]);

  const cancelVoiceSend = useCallback(() => {
    const requestId = currentRequestIdRef.current;
    if (!requestId) return;
    fetch(`${API}/mi/chat/stream/${requestId}/cancel`, {
      method: 'POST', headers: { Authorization: `Bearer ${tokenRef.current}` },
    }).catch(() => {});
  }, []);

  // Compatibilidade: envio digitado não bloqueia a fala.
  const setTypedBusy = useCallback(() => { typedBusyRef.current = false; }, []);

  // Watchdog: nenhum estado da chamada espera para sempre.
  // - Pensando sem atividade do stream: volta a ouvir (a execução segue
  //   no servidor e o resultado entra no chat).
  // - Ouvindo/falando sem sessão de reconhecimento viva: reabre.
  // - Sessão de reconhecimento pendurada sem resultado: reinicia.
  useEffect(() => {
    if (!callOpen) return undefined;
    statusSinceRef.current = Date.now();
    const timer = setInterval(() => {
      const status = voiceRef.current.status;
      const now = Date.now();
      if (status === VOICE_STATUS.THINKING) {
        const last = Math.max(lastStreamActivityRef.current, statusSinceRef.current);
        const action = voiceWatchdogAction(status, now - last);
        if (action) {
          toast.info('A MI continua trabalhando em segundo plano; pode falar de novo.');
          dispatchVoiceRef.current?.(action);
        }
        return;
      }
      if (status !== VOICE_STATUS.LISTENING && status !== VOICE_STATUS.SPEAKING) return;
      if (!recognitionActiveRef.current) {
        if (now - recognitionEndedAtRef.current >= VOICE_WATCHDOG.recognitionRestartMs) {
          startRecognition();
        }
        return;
      }
      const lastHeard = Math.max(
        recognitionStartedAtRef.current, recognitionLastResultAtRef.current);
      if (status === VOICE_STATUS.LISTENING) {
        // Há fala guardada e nada novo chegou: fecha o turno em vez de
        // ficar "Ouvindo" com o usuário já tendo falado.
        if (turnBufferRef.current?.pending()
          && recognitionLastResultAtRef.current
          && now - recognitionLastResultAtRef.current >= 2500) {
          turnBufferRef.current.flush('interim');
          return;
        }
        // Sessão viva mas muda há muito tempo: reinicia sem perder o
        // buffer (o que foi dito continua guardado).
        if (now - lastHeard >= 15000) {
          try { recognitionRef.current?.abort(); } catch { /* já parado */ }
          recognitionActiveRef.current = false;
          recognitionEndedAtRef.current = now;
          startRecognition();
        }
      }
    }, 4000);
    return () => clearInterval(timer);
  }, [callOpen, voice.status, startRecognition]);

  // Sair da tela da MI com chamada ativa vira miniplayer automaticamente;
  // navegar entre páginas nunca encerra a chamada.
  useEffect(() => {
    if (callOpen && location.pathname !== '/mi') setMinimized(true);
  }, [callOpen, location.pathname]);

  // Login/logout/troca de usuário: encerra a chamada e limpa tudo,
  // inclusive o vínculo de conversa. Sem usuário, nada de microfone.
  useEffect(() => {
    const prevKey = userKeyRef.current;
    if (prevKey === userKey) return;
    if (prevKey) endCall();
    userKeyRef.current = userKey;
    setCallMessages([]);
    setStreamText('');
    conversationIdRef.current = null;
    registeredIdRef.current = null;
    registeredKnownRef.current = false;
    setConversationId(null);
  }, [userKey, endCall]);

  // Perdeu o acesso à MI com a chamada aberta: encerra (sem microfone).
  useEffect(() => {
    if (!canUseMi && callOpenRef.current) endCall();
  }, [canUseMi, endCall]);

  const showFab = canUseMi && !callOpen
    && location.pathname !== '/mi' && !isPublicPath(location.pathname);

  const value = {
    voice,
    caps,
    callOpen,
    minimized,
    conversationId,
    voiceSending,
    streamText,
    audioLevel,
    voiceReason,
    startCall,
    endCall,
    startNewConversation,
    expandCall,
    minimizeCall,
    registerConversation,
    seedCallMessages,
    subscribeMessages,
    cancelVoiceSend,
    setTypedBusy,
  };

  return (
    <MiCallContext.Provider value={value}>
      {children}
      {showFab && <MiCallFab onStart={startCall} />}
      {callOpen && canUseMi && (
        <VoiceCall
          voice={voice}
          caps={caps}
          audioLevel={audioLevel}
          voiceReason={voiceReason}
          messages={callMessages}
          minimized={minimized}
          startedAt={startedAt}
          onMinimize={minimizeCall}
          onExpand={expandCall}
          onClose={endCall}
          onRetry={retryCall}
          onNewConversation={startNewConversation}
          onPipClose={() => {
            // Fechou a janela PiP pelo sistema: na tela da MI volta à tela
            // cheia; fora dela, segue no miniplayer dentro do sistema.
            if (location.pathname === '/mi') setMinimized(false);
          }}
        />
      )}
    </MiCallContext.Provider>
  );
};
