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
  isLikelyEcho, isBargeIn, summarizeForSpeech, pickPtBrVoice,
  classifyRecognitionError, recognitionErrorMessage, splitSpeechSentences,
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
// Conversa: o provedor guarda o conversationId (última conversa persistida
// em localStorage, por usuário). A tela da MI registra a conversa ativa e
// assina as mensagens da chamada para mostrá-las no histórico em tempo
// real; chamada iniciada fora da MI usa a última conversa (ou cria uma
// nova) e as mensagens ficam no histórico ao abrir a MI.
//
// Logout ou troca de usuário encerra a chamada e limpa o estado; sem
// usuário (ou sem acesso à MI) não há botão flutuante nem microfone.

const API = `${process.env.REACT_APP_BACKEND_URL || ''}/api`;
const STORAGE_PREFIX = 'mi:lastConversationId:';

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

  // --- Conversa -----------------------------------------------------------

  const persistConversation = useCallback((id) => {
    const key = userKeyRef.current;
    if (!key) return;
    try {
      if (id) localStorage.setItem(`${STORAGE_PREFIX}${key}`, String(id));
      else localStorage.removeItem(`${STORAGE_PREFIX}${key}`);
    } catch { /* localStorage indisponível: segue só em memória */ }
  }, []);

  const adoptConversation = useCallback((id) => {
    const next = id || null;
    conversationIdRef.current = next;
    setConversationId(next);
    persistConversation(next);
  }, [persistConversation]);

  // A tela da MI registra a conversa ativa (inclusive null = conversa nova).
  const registerConversation = useCallback((id) => {
    const next = id || null;
    const current = conversationIdRef.current;
    if (String(next || '') === String(current || '')) return;
    adoptConversation(next);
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

  const stopRecognition = useCallback(() => {
    if (restartTimerRef.current) { clearTimeout(restartTimerRef.current); restartTimerRef.current = null; }
    try { recognitionRef.current?.stop(); } catch { /* já parado */ }
  }, []);

  const cancelSpeech = useCallback(() => {
    utteranceIdRef.current += 1; // invalida onend da fala interrompida
    speechQueueRef.current = 0;
    spokenTextRef.current = '';
    if (streamSpeechRef.current) streamSpeechRef.current.cancelled = true;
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

  // Enfileira uma frase no TTS sem cancelar as anteriores: é assim que a
  // resposta do streaming é falada frase a frase, com baixa latência.
  // SPEECH_ENDED só dispara quando a fila esvazia E o stream terminou.
  const enqueueSentence = useCallback((sentence) => {
    const spoken = String(sentence || '').trim();
    if (!spoken || !caps.synthesis) return;
    const utterance = new SpeechSynthesisUtterance(spoken);
    utterance.lang = 'pt-BR';
    const voicePtBr = pickPtBrVoice(window.speechSynthesis.getVoices?.() || []);
    if (voicePtBr) utterance.voice = voicePtBr;
    utterance.rate = 1.02;
    spokenTextRef.current = `${spokenTextRef.current} ${spoken}`.trim();
    const id = utteranceIdRef.current;
    speechQueueRef.current += 1;
    const finish = () => {
      if (utteranceIdRef.current !== id) return; // interrompida (barge-in/X)
      speechQueueRef.current = Math.max(0, speechQueueRef.current - 1);
      const stream = streamSpeechRef.current;
      if (speechQueueRef.current === 0 && (!stream || stream.finished)) {
        spokenTextRef.current = '';
        dispatchVoiceRef.current?.({ type: 'SPEECH_ENDED' });
      }
    };
    utterance.onend = finish;
    utterance.onerror = finish;
    window.speechSynthesis.speak(utterance);
  }, [caps.synthesis]);

  const speakText = useCallback((text) => {
    const spoken = summarizeForSpeech(text);
    if (!spoken || !caps.synthesis) {
      if (spoken && !caps.synthesis && !synthesisWarnedRef.current) {
        synthesisWarnedRef.current = true;
        toast.info('Este navegador não lê respostas em voz alta; a resposta está na tela.');
      }
      dispatchVoiceRef.current?.({ type: 'SPEECH_ENDED' });
      return;
    }
    // Primeira frase do streaming já entra na fila; as seguintes são
    // enfileiradas pelo streaming. Fora do streaming, fala o resumo.
    enqueueSentence(spoken);
  }, [caps.synthesis, enqueueSentence]);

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
          // Pronto só quando a resposta já foi gravada depois da pergunta.
          const last = list[list.length - 1];
          if (last?.role === 'assistant') return { conversation_id: p.conversation_id, message: last };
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

  const completeExchange = useCallback((completed) => {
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

  const tryStreamVoiceChat = useCallback(async (msg, requestId) => {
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
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split('\n\n');
      buffer = chunks.pop() || '';
      for (const chunk of chunks) {
        const eventLine = chunk.split('\n').find((l) => l.startsWith('event:'));
        const dataLine = chunk.split('\n').find((l) => l.startsWith('data:'));
        if (!dataLine) continue;
        const data = JSON.parse(dataLine.slice(5).trim());
        const event = eventLine ? eventLine.slice(6).trim() : '';
        if (event === 'text.delta') {
          setStreamText((prev) => prev + (data.text || ''));
          // Voz: fala frase a frase conforme o texto chega (baixa
          // latência), sem esperar a resposta inteira.
          const stream = streamSpeechRef.current;
          const voiceStatus = voiceRef.current.status;
          if (stream && !stream.cancelled && caps.synthesis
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
    return completeExchange(completed);
  }, [caps.synthesis, enqueueSentence, recoverRun, completeExchange]);

  const sendVoiceMessage = useCallback(async (text) => {
    const msg = String(text || '').trim();
    if (!msg || sendingRef.current) return null;
    const requestId = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    currentRequestIdRef.current = requestId;
    sendingRef.current = true;
    setVoiceSending(true);
    setStreamText('');
    const userMessage = { id: `tmp-${Date.now()}`, role: 'user', content: msg };
    appendCallMessage(userMessage);
    emitMessage(userMessage, conversationIdRef.current);
    try {
      // Streaming completo; fallback para /mi/chat apenas se a conexão de
      // streaming nem abrir (mesma regra do envio digitado).
      const streamed = await tryStreamVoiceChat(msg, requestId);
      if (streamed) return streamed;
      const res = await axios.post(`${API}/mi/chat`, {
        message: msg, conversation_id: conversationIdRef.current, request_id: requestId, attachments: [],
      }, { headers: { Authorization: `Bearer ${tokenRef.current}` } });
      return completeExchange({ conversation_id: res.data.conversation_id, message: res.data.message });
    } catch (e) {
      const detail = e?.response?.data?.detail || e?.message || 'Erro ao falar com a Mi';
      toast.error(detail);
      return null;
    } finally {
      sendingRef.current = false;
      setVoiceSending(false);
      setStreamText('');
      currentRequestIdRef.current = null;
    }
  }, [appendCallMessage, emitMessage, tryStreamVoiceChat, completeExchange]);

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
          // Barge-in durante o streaming anterior (ou envio digitado na
          // tela da MI): espera terminar para não perder o comando falado
          // por cima nem duplicar envio.
          for (let i = 0; i < 240 && (sendingRef.current || typedBusyRef.current); i += 1) {
            await new Promise((r) => setTimeout(r, 500));
          }
          if (!callOpenRef.current) return; // encerrou enquanto esperava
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

  // Pré-carrega a lista de vozes (alguns navegadores só a populam depois).
  // Não abre microfone: permissão só ao iniciar a chamada.
  useEffect(() => {
    if (!caps.synthesis) return undefined;
    window.speechSynthesis.getVoices?.();
    const onVoices = () => window.speechSynthesis.getVoices?.();
    window.speechSynthesis.addEventListener?.('voiceschanged', onVoices);
    return () => window.speechSynthesis.removeEventListener?.('voiceschanged', onVoices);
  }, [caps.synthesis]);

  useEffect(() => () => {
    if (restartTimerRef.current) clearTimeout(restartTimerRef.current);
    try { recognitionRef.current?.abort(); } catch { /* já parado */ }
    try { window.speechSynthesis?.cancel(); } catch { /* sem síntese */ }
  }, []);

  // --- Ciclo de vida da chamada -------------------------------------------

  const endCall = useCallback(() => {
    callOpenRef.current = false;
    dispatchVoiceRef.current?.({ type: 'DEACTIVATE' });
    setCallOpen(false);
    setMinimized(false);
    setStartedAt(null);
  }, []);

  // Inicia (ou expande) a chamada de qualquer tela. Sem suporte de
  // reconhecimento, abre a tela cheia com o fallback claro, sem microfone.
  const canUseMiRef = useRef(false);
  canUseMiRef.current = canUseMi;
  const startCall = useCallback(() => {
    if (!userKeyRef.current || !canUseMiRef.current) return;
    if (!callOpenRef.current) {
      callOpenRef.current = true;
      setStartedAt(Date.now());
    }
    setCallOpen(true);
    setMinimized(false);
    if (!caps.recognition) return;
    if (voiceRef.current.status === VOICE_STATUS.IDLE
      || voiceRef.current.status === VOICE_STATUS.ERROR) {
      dispatchVoiceRef.current?.({ type: 'ACTIVATE' });
    }
  }, [caps.recognition]);

  const minimizeCall = useCallback(() => setMinimized(true), []);
  const expandCall = useCallback(() => setMinimized(false), []);
  const retryCall = useCallback(() => dispatchVoiceRef.current?.({ type: 'ACTIVATE' }), []);

  const cancelVoiceSend = useCallback(() => {
    const requestId = currentRequestIdRef.current;
    if (!requestId) return;
    fetch(`${API}/mi/chat/stream/${requestId}/cancel`, {
      method: 'POST', headers: { Authorization: `Bearer ${tokenRef.current}` },
    }).catch(() => {});
  }, []);

  // A tela da MI avisa quando há envio digitado em andamento, para a fala
  // (barge-in) esperar em vez de duplicar envio.
  const setTypedBusy = useCallback((busy) => { typedBusyRef.current = Boolean(busy); }, []);

  // Sair da tela da MI com chamada ativa vira miniplayer automaticamente;
  // navegar entre páginas nunca encerra a chamada.
  useEffect(() => {
    if (callOpen && location.pathname !== '/mi') setMinimized(true);
  }, [callOpen, location.pathname]);

  // Login/logout/troca de usuário: encerra a chamada, limpa o estado e
  // carrega a última conversa do novo usuário. Sem usuário, nada de
  // microfone.
  useEffect(() => {
    const prevKey = userKeyRef.current;
    if (prevKey === userKey) return;
    if (prevKey) {
      endCall();
      try { localStorage.removeItem(`${STORAGE_PREFIX}${prevKey}`); } catch { /* ignore */ }
    }
    userKeyRef.current = userKey;
    setCallMessages([]);
    setStreamText('');
    conversationIdRef.current = null;
    setConversationId(null);
    if (userKey) {
      try {
        const saved = localStorage.getItem(`${STORAGE_PREFIX}${userKey}`);
        if (saved) {
          conversationIdRef.current = saved;
          setConversationId(saved);
        }
      } catch { /* ignore */ }
    }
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
    startCall,
    endCall,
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
          messages={callMessages}
          minimized={minimized}
          startedAt={startedAt}
          onMinimize={minimizeCall}
          onExpand={expandCall}
          onClose={endCall}
          onRetry={retryCall}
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
