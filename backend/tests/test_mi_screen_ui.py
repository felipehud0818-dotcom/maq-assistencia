"""Fatia 3 (tela): layout, voz dinâmica, memória, proatividade/push,
WhatsApp automático e tarefas pelo celular em segundo plano.

Padrão dos testes frontend existentes: comportamento das libs puras
(miVoice.js/miScreen.js) executado no node + marcadores estáticos da
tela (MiPage.js), do service worker e do manifest. Contratos das
fatias 1–2: backend/MI_INTELIGENCIA_PROATIVIDADE.md e
backend/MI_WHATSAPP_WEB_E_CELULAR.md.
"""
import json
import pathlib
import shutil
import subprocess
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
PAGE = (REPO / "frontend" / "src" / "pages" / "MiPage.js") \
    .read_text(encoding="utf-8")
SW = (REPO / "frontend" / "public" / "service-worker.js") \
    .read_text(encoding="utf-8")
MANIFEST = json.loads((REPO / "frontend" / "public" / "manifest.json")
                      .read_text(encoding="utf-8"))


@unittest.skipUnless(shutil.which("node"), "node não disponível")
class TestMiScreenLogicJs(unittest.TestCase):
    def run_js(self, script):
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_voice_continuous_by_default_and_sentence_tts(self):
        voice = (REPO / "frontend" / "src" / "lib" / "miVoice.js").as_uri()
        out = self.run_js("""
import { createVoiceState, voiceReducer, splitSpeechSentences }
  from %s;
const out = {};
// Contínua por padrão, sem botão: fala -> ouve de novo; X (DEACTIVATE) encerra.
let s = createVoiceState();
out.defaultContinuous = s.continuous;
const seq = [];
for (const a of [{type:'ACTIVATE'},
                 {type:'FINAL', text:'quantas OSs?'},
                 {type:'RESPONSE', text:'São 3 OSs aguardando peças.'},
                 {type:'BARGE_IN'},
                 {type:'FINAL', text:'e as de hoje?'},
                 {type:'RESPONSE', text:'Duas.'},
                 {type:'SPEECH_ENDED'},
                 {type:'DEACTIVATE'}]) {
  const r = voiceReducer(s, a); s = r.state;
  seq.push([a.type, s.status, r.effects.map(e => e.type)]);
}
out.seq = seq;
// TTS por frases do streaming: frase completa sai, resto espera.
out.split = splitSpeechSentences(
  'São 3 OSs aguardando peças. Duas são da Hisense e uma');
out.flush = splitSpeechSentences(
  'São 3 OSs aguardando peças. Duas são da Hisense e uma', {flush: true});
out.decimal = splitSpeechSentences('O valor é 3.5 mil reais e vence amanhã');
console.log(JSON.stringify(out));
""" % json.dumps(voice))
        self.assertTrue(out["defaultContinuous"])
        self.assertEqual([row[1] for row in out["seq"]],
                         ["listening", "thinking", "speaking", "listening",
                          "thinking", "speaking", "listening", "idle"])
        # Barge-in corta o TTS na hora; falando arma o ouvido de interrupção.
        self.assertIn("cancel-speech", out["seq"][3][2])
        self.assertIn("start-recognition", out["seq"][2][2])
        # X encerra: para reconhecimento e corta a fala.
        self.assertIn("stop-recognition", out["seq"][7][2])
        self.assertIn("cancel-speech", out["seq"][7][2])
        self.assertEqual(out["split"]["sentences"],
                         ["São 3 OSs aguardando peças."])
        self.assertEqual(out["split"]["rest"], "Duas são da Hisense e uma")
        self.assertEqual(len(out["flush"]["sentences"]), 2)
        self.assertEqual(out["decimal"]["sentences"], [])

    def test_voice_queue_retry_no_skip_no_fallback_watchdog(self):
        # ElevenLabs obrigatória: retry na mesma frase, ordem garantida,
        # pré-busca, pausa com a frase na fila e watchdog de estado.
        voice = (REPO / "frontend" / "src" / "lib" / "miVoice.js").as_uri()
        out = self.run_js("""
import { createVoiceState, voiceReducer, createSpeechQueue,
  isRetryableVoiceError, voiceRetryDelayMs, voiceWatchdogAction,
  VOICE_WATCHDOG, isAutoplayBlockedError, autoplayBlockedError,
  unlockAudioElement, AUTOPLAY_BLOCKED_MESSAGE } from %s;
const out = {};
const noSleep = async () => {};
const err = (code) => Object.assign(new Error(code), { code });

// 1) Falha transitória tenta a MESMA frase de novo; nada é pulado e a
// ordem de reprodução é a ordem de entrada.
{
  const attempts = {}; const played = []; const fetched = [];
  const queue = createSpeechQueue({
    sleep: noSleep,
    fetchAudio: async (text) => {
      fetched.push(text);
      attempts[text] = (attempts[text] || 0) + 1;
      if (text === 'segunda' && attempts[text] < 3) throw err('network');
      return 'audio:' + text;
    },
    playAudio: async (audio) => { played.push(audio); },
  });
  queue.enqueue('primeira'); queue.enqueue('segunda'); queue.enqueue('terceira');
  await new Promise((r) => setTimeout(r, 50));
  out.retryPlayed = played;
  out.retryAttempts = attempts['segunda'];
  out.retryPending = queue.pendingTexts();
}

// 2) Pré-busca: o áudio da próxima é buscado enquanto a atual toca.
{
  const events = [];
  let releaseFirst;
  const queue = createSpeechQueue({
    sleep: noSleep,
    fetchAudio: async (text) => { events.push('fetch:' + text); return text; },
    playAudio: async (audio) => {
      events.push('play:start:' + audio);
      if (audio === 'um') await new Promise((r) => { releaseFirst = r; });
      events.push('play:end:' + audio);
    },
  });
  queue.enqueue('um'); queue.enqueue('dois');
  await new Promise((r) => setTimeout(r, 20));
  out.prefetchBeforeRelease = [...events];
  releaseFirst();
  await new Promise((r) => setTimeout(r, 20));
  out.prefetchEvents = events;
}

// 3) Falha definitiva pausa SEM pular a frase; resume retoma a mesma.
{
  let fail = true; const played = []; let pausedWith = null;
  const queue = createSpeechQueue({
    sleep: noSleep,
    fetchAudio: async (text) => {
      if (fail && text === 'frase presa') throw err('quota_exceeded');
      return 'audio:' + text;
    },
    playAudio: async (audio) => { played.push(audio); },
    onError: (error, item) => { pausedWith = [error.code, item.text]; },
  });
  queue.enqueue('frase presa'); queue.enqueue('depois dela');
  await new Promise((r) => setTimeout(r, 30));
  out.pausedWith = pausedWith;
  out.pausedPending = queue.pendingTexts();
  out.pausedPlayed = [...played];
  fail = false;
  out.resumed = queue.resume();
  await new Promise((r) => setTimeout(r, 30));
  out.afterResumePlayed = played;
  out.afterResumePending = queue.pendingTexts();
}

// 4) Transitório que não recupera também pausa com a frase na fila
// (teto de tentativas), nunca descarta.
{
  let tries = 0; let pausedCode = null;
  const queue = createSpeechQueue({
    sleep: noSleep, maxAttempts: 3,
    fetchAudio: async () => { tries += 1; throw err('timeout'); },
    playAudio: async () => {},
    onError: (error) => { pausedCode = error.code; },
  });
  queue.enqueue('nunca some');
  await new Promise((r) => setTimeout(r, 30));
  out.exhausted = [tries, pausedCode, queue.pendingTexts()];
}

// 5) Classificação de retry e backoff crescente com teto.
out.retryable = ['network', 'timeout', 'rate_limited', 'provider_error']
  .map((code) => isRetryableVoiceError(err(code)));
out.definitive = ['missing_api_key', 'key_rejected', 'quota_exceeded',
  'voice_not_found', 'disabled'].map((code) => isRetryableVoiceError(err(code)));
out.delays = [1, 2, 3, 9].map((a) => voiceRetryDelayMs(a, 500));

// 6) Reducer: VOICE_ERROR pausa; SPEECH_RESUMED volta a falar.
let st = createVoiceState();
st = voiceReducer(st, { type: 'ACTIVATE' }).state;
st = voiceReducer(st, { type: 'FINAL', text: 'oi' }).state;
st = voiceReducer(st, { type: 'RESPONSE', text: 'Olá.' }).state;
const paused = voiceReducer(st, { type: 'VOICE_ERROR', error: 'quota_exceeded' });
out.voiceError = [paused.state.status, paused.state.error,
  paused.effects.map((e) => e.type)];
const resumed = voiceReducer(paused.state, { type: 'SPEECH_RESUMED' });
out.speechResumed = [resumed.state.status, resumed.state.error];

// 7) Watchdog: pensando parado volta a ouvir; demais estados, não.
out.watchdog = [
  voiceWatchdogAction('thinking', VOICE_WATCHDOG.thinkingMs)?.type || null,
  voiceWatchdogAction('thinking', 1000),
  voiceWatchdogAction('listening', VOICE_WATCHDOG.thinkingMs * 2),
  voiceWatchdogAction('speaking', VOICE_WATCHDOG.thinkingMs * 2),
];
// 8) Autoplay bloqueado (NotAllowedError fora do gesto): não é falha de
// voz, não busca de novo, frase e áudio ficam na fila; o toque retoma a
// MESMA frase já buscada. Mensagem sempre em português.
{
  let blocked = true; let fetches = 0; const played = [];
  let blockedWith = null; let errored = null;
  const queue = createSpeechQueue({
    sleep: noSleep,
    fetchAudio: async (text) => { fetches += 1; return 'audio:' + text; },
    playAudio: async (audio) => {
      if (blocked) {
        const e = new Error('The request is not allowed by the user agent');
        e.name = 'NotAllowedError'; throw e;
      }
      played.push(audio);
    },
    onBlocked: (error, item) => { blockedWith = [error.code, error.message, item.text]; },
    onError: (error) => { errored = error.code; },
  });
  queue.enqueue('Olá! Sou a Mi.'); queue.enqueue('Como posso ajudar?');
  await new Promise((r) => setTimeout(r, 30));
  out.autoplay = [blockedWith, errored, queue.pendingTexts(), fetches, played.length];
  blocked = false;
  out.autoplayResumed = queue.resume();
  await new Promise((r) => setTimeout(r, 30));
  out.autoplayAfter = [played, queue.pendingTexts(), fetches];
  out.autoplayClass = [
    isAutoplayBlockedError(Object.assign(new Error('x'), { name: 'NotAllowedError' })),
    isAutoplayBlockedError(autoplayBlockedError()),
    isRetryableVoiceError(autoplayBlockedError()),
    AUTOPLAY_BLOCKED_MESSAGE.includes('Liberar som'),
  ];
}

// 9) Desbloqueio no gesto: toca som silencioso no elemento único e retoma
// o AudioContext; frase carregada não é sobrescrita.
{
  const calls = [];
  const audio = { src: '', paused: true, ended: false, currentTime: 5,
    play: async () => { calls.push('play:' + audio.src.slice(0, 15)); audio.paused = false; },
    pause: () => { calls.push('pause'); audio.paused = true; } };
  class FakeCtx {
    createMediaElementSource() { return { connect() {} }; }
    createAnalyser() { return { fftSize: 0, connect() {} }; }
    async resume() { calls.push('ctx-resume'); }
  }
  out.unlock = [await unlockAudioElement(audio, { AudioContext: FakeCtx }), calls];
  const loaded = { src: 'blob:frase', paused: true, ended: false,
    play: async () => { calls.push('play-loaded'); }, pause: () => {} };
  out.unlockLoaded = [await unlockAudioElement(loaded, {}), loaded.src, calls.includes('play-loaded')];
}
console.log(JSON.stringify(out));
""" % json.dumps(voice))
        self.assertEqual(out["retryPlayed"],
                         ["audio:primeira", "audio:segunda", "audio:terceira"])
        self.assertEqual(out["retryAttempts"], 3)
        self.assertEqual(out["retryPending"], [])
        self.assertIn("fetch:dois", out["prefetchBeforeRelease"])
        self.assertNotIn("play:end:um", out["prefetchBeforeRelease"])
        self.assertEqual(out["pausedWith"], ["quota_exceeded", "frase presa"])
        self.assertEqual(out["pausedPending"], ["frase presa", "depois dela"])
        self.assertEqual(out["pausedPlayed"], [])
        self.assertTrue(out["resumed"])
        self.assertEqual(out["afterResumePlayed"],
                         ["audio:frase presa", "audio:depois dela"])
        self.assertEqual(out["afterResumePending"], [])
        self.assertEqual(out["exhausted"], [3, "timeout", ["nunca some"]])
        self.assertEqual(out["retryable"], [True, True, True, True])
        self.assertEqual(out["definitive"], [False] * 5)
        self.assertEqual(out["delays"], [500, 1000, 2000, 8000])
        self.assertEqual(out["voiceError"],
                         ["error", "quota_exceeded", ["stop-recognition"]])
        self.assertEqual(out["speechResumed"], ["speaking", None])
        self.assertEqual(out["watchdog"],
                         ["SEND_FAILED", None, None, None])
        # Autoplay: aviso em português, sem onError, frase na fila e
        # retomada da mesma frase sem nova busca.
        self.assertEqual(out["autoplay"][0][0], "autoplay_blocked")
        self.assertIn("Liberar som", out["autoplay"][0][1])
        self.assertNotIn("not allowed", out["autoplay"][0][1])
        self.assertEqual(out["autoplay"][0][2], "Olá! Sou a Mi.")
        self.assertIsNone(out["autoplay"][1])
        self.assertEqual(out["autoplay"][2],
                         ["Olá! Sou a Mi.", "Como posso ajudar?"])
        self.assertEqual(out["autoplay"][4], 0)
        self.assertTrue(out["autoplayResumed"])
        self.assertEqual(out["autoplayAfter"][0],
                         ["audio:Olá! Sou a Mi.", "audio:Como posso ajudar?"])
        self.assertEqual(out["autoplayAfter"][1], [])
        self.assertEqual(out["autoplayAfter"][2], out["autoplay"][3])
        self.assertEqual(out["autoplayClass"], [True, True, False, True])
        # Desbloqueio no gesto + frase carregada preservada.
        self.assertTrue(out["unlock"][0])
        self.assertIn("ctx-resume", out["unlock"][1])
        self.assertTrue(any(c.startswith("play:data:audio/wav")
                            for c in out["unlock"][1]))
        self.assertEqual(out["unlockLoaded"], [True, "blob:frase", False])

    def test_voice_anti_echo_endpointing_uncertain_barge(self):
        # Relato do Felipe: a MI ouvia a própria voz e respondia a si
        # mesma; interpretava mal e já saía falando. Eco tardio (após o
        # fim da fala) é descartado, o turno espera silêncio juntando
        # finais, fragmento incerto pede repetição e barge-in real passa.
        voice = (REPO / "frontend" / "src" / "lib" / "miVoice.js").as_uri()
        ctx = (REPO / "frontend" / "src" / "context"
               / "MiCallContext.js").read_text(encoding="utf-8")
        out = self.run_js("""
import { createVoiceState, voiceReducer, classifyHeardTurn,
  createTurnBuffer, mergeTurnSegments, isBargeIn, isLikelyEcho,
  extractTranscript, VOICE_ENDPOINTING } from %s;
const out = {};
const spoken = 'São três ordens aguardando peças na Hisense hoje.';
// Eco exato, eco parcial e eco com palavra trocada: descartados mesmo
// ouvidos DEPOIS que ela terminou de falar (estado ouvindo).
out.echoKinds = [
  classifyHeardTurn({ text: spoken, recentSpoken: spoken }).kind,
  classifyHeardTurn({ text: 'aguardando peças na Hisense',
    recentSpoken: spoken }).kind,
  classifyHeardTurn({ text: 'são três ordens aguardando pessas',
    recentSpoken: spoken }).kind,
];
// Fala real do usuário não é eco; fragmento/confiança baixa é incerto;
// comando curto legítimo vira turno.
out.turnKinds = [
  classifyHeardTurn({ text: 'e quantas são da HQ?', recentSpoken: spoken }).kind,
  classifyHeardTurn({ text: 'hum', recentSpoken: spoken }).kind,
  classifyHeardTurn({ text: 'geladeira', confidence: 0.3,
    recentSpoken: spoken }).kind,
  classifyHeardTurn({ text: 'sim', recentSpoken: spoken }).kind,
  classifyHeardTurn({ text: 'para', recentSpoken: spoken }).kind,
];
// Barge-in real: fala diferente passa; eco não interrompe.
out.barge = [
  isBargeIn('espera, muda para amanhã', spoken),
  isBargeIn('aguardando peças na Hisense', spoken),
  isLikelyEcho('são três ordens', spoken),
];
// Endpointing com timers falsos: finais consecutivos juntam, interino
// segura o fechamento e o turno só sai após o silêncio.
{
  let timerFn = null; const turns = [];
  const buffer = createTurnBuffer({
    silenceMs: VOICE_ENDPOINTING.silenceMs,
    setTimeoutFn: (fn) => { timerFn = fn; return 1; },
    clearTimeoutFn: () => { timerFn = null; },
    onTurn: (t) => turns.push(t),
  });
  buffer.pushFinal('quero saber das ordens');
  buffer.pushInterim('da Hisense'); // ainda falando: não fecha no meio
  buffer.pushFinal('da Hisense de hoje');
  out.pendingBeforeSilence = [buffer.pending(), [...turns]];
  timerFn(); // silêncio cumprido
  out.turnsAfterSilence = turns;
  out.mergeOverlap = mergeTurnSegments('ordens da Hisense', 'da Hisense hoje');
}
// ASK_REPEAT: ouvindo -> falando o pedido de repetição, sem enviar turno.
{
  let s = voiceReducer(createVoiceState(), { type: 'ACTIVATE' }).state;
  const r = voiceReducer(s, { type: 'ASK_REPEAT' });
  out.askRepeat = [r.state.status, r.effects.map((e) => e.type),
    r.effects[0].text.includes('repetir')];
}
// Alternativa de maior confiança e confiança do final exposta.
out.transcript = extractTranscript({ resultIndex: 0, results: [
  Object.assign(
    [{ transcript: 'ordens da hisense', confidence: 0.4 },
     { transcript: 'ordens da Hisense', confidence: 0.9 }],
    { isFinal: true })] });
console.log(JSON.stringify(out));
""" % json.dumps(voice))
        self.assertEqual(out["echoKinds"], ["echo"] * 3)
        self.assertEqual(out["turnKinds"],
                         ["turn", "uncertain", "uncertain", "turn", "turn"])
        self.assertEqual(out["barge"], [True, False, True])
        self.assertEqual(out["pendingBeforeSilence"],
                         ["quero saber das ordens da Hisense de hoje", []])
        self.assertEqual(out["turnsAfterSilence"],
                         ["quero saber das ordens da Hisense de hoje"])
        self.assertEqual(out["mergeOverlap"], "ordens da Hisense hoje")
        self.assertEqual(out["askRepeat"],
                         ["speaking", ["speak", "start-recognition"], True])
        self.assertEqual(out["transcript"]["finalText"],
                         "ordens da Hisense")
        self.assertAlmostEqual(out["transcript"]["finalConfidence"], 0.9)
        # Motor da chamada: memória anti-eco aplicada também ouvindo,
        # endpointing e barge-in sustentado. Regressão pós anti-eco
        # ("fica pra sempre Ouvindo"): nada de stream de microfone
        # auxiliar competindo com o reconhecimento, sessão curta e
        # interino estável como reserva de turno.
        for needle in ("recentSpokenRef", "classifyHeardTurn",
                       "createTurnBuffer", "bargeCandidateRef",
                       "ASK_REPEAT", "recognition.continuous = false",
                       "buffer.pushInterim(interimText)"):
            self.assertIn(needle, ctx)
        self.assertNotIn("getUserMedia", ctx)
        self.assertNotIn("recognition.continuous = true", ctx)

    def test_voice_real_speech_closes_turn_regression(self):
        # Regressão relatada pelo Felipe após o anti-eco: "a MI não
        # escuta o que o usuário fala, fica pra sempre Ouvindo". Fala
        # real fecha turno mesmo sem final (interino estável), eco
        # continua descartado e fala diferente reaproveitando termos
        # dela não é descartada.
        voice = (REPO / "frontend" / "src" / "lib" / "miVoice.js").as_uri()
        out = self.run_js("""
import { classifyHeardTurn, createTurnBuffer, isLikelyEcho }
  from %s;
const out = {};
const spoken = 'São três ordens aguardando peças na Hisense hoje.';
// Só interinos, nenhum final: interino estável vira turno no timeout,
// repetição do mesmo interino não adia o fechamento.
{
  let timerFn = null; let timerMs = null; const turns = [];
  const buffer = createTurnBuffer({
    setTimeoutFn: (fn, ms) => { timerFn = fn; timerMs = ms; return 1; },
    clearTimeoutFn: () => { timerFn = null; },
    onTurn: (t, meta) => turns.push([t, meta.source]),
  });
  buffer.pushInterim('quero saber das ordens');
  buffer.pushInterim('quero saber das ordens da Hisense');
  const armed = timerFn;
  buffer.pushInterim('quero saber das ordens da Hisense'); // estável
  out.interimStable = [timerFn === armed, timerMs, buffer.pending()];
  timerFn();
  out.interimTurns = turns;
}
// Final + interino do trecho seguinte juntam num turno só.
{
  let timerFn = null; const turns = [];
  const buffer = createTurnBuffer({
    setTimeoutFn: (fn) => { timerFn = fn; return 1; },
    clearTimeoutFn: () => { timerFn = null; },
    onTurn: (t, meta) => turns.push([t, meta.source]),
  });
  buffer.pushFinal('quero saber das ordens');
  buffer.pushInterim('da Hisense de hoje');
  timerFn();
  out.mixedTurns = turns;
}
// Eco segue descartado; fala real com palavras novas passa mesmo
// citando termos do que ela acabou de falar.
out.kinds = [
  classifyHeardTurn({ text: 'aguardando peças na Hisense',
    recentSpoken: spoken }).kind,
  classifyHeardTurn({
    text: 'e as ordens aguardando peças na HQ, quantas são amanhã?',
    recentSpoken: spoken }).kind,
  isLikelyEcho('me mostra o roteiro de amanhã cedo', spoken),
];
console.log(JSON.stringify(out));
""" % json.dumps(voice))
        self.assertEqual(out["interimStable"],
                         [True, 1800, "quero saber das ordens da Hisense"])
        self.assertEqual(out["interimTurns"],
                         [["quero saber das ordens da Hisense", "interim"]])
        self.assertEqual(out["mixedTurns"],
                         [["quero saber das ordens da Hisense de hoje",
                           "interim"]])
        self.assertEqual(out["kinds"], ["echo", "turn", False])

    def test_screen_helpers(self):
        screen = (REPO / "frontend" / "src" / "lib" / "miScreen.js").as_uri()
        out = self.run_js("""
import { normalizeSuggestedActions, groupMemories,
         learnedMemoriesFromMessage, summarizeTasks, taskButtons,
         whatsappAutoState, urlBase64ToUint8Array, pushState }
  from %s;
const out = {};
out.suggested = normalizeSuggestedActions({suggested_actions: [
  {id: 'reagendar', label: 'Reagendar no próximo roteiro',
   kind: 'chat_prompt', payload: {prompt: 'Reagende as OSs 2001'}},
  {id: 'sync', label: 'Sincronizar agora', kind: 'mi_action',
   payload: {action: {type: 'sync_orders'}}},
  {id: 'browser', label: 'Conferir no Telecontrol', kind: 'mi_action',
   payload: {action: {type: 'browser_task', task: 'Confira a OS 2001',
                      domains: ['posvenda.telecontrol.com.br']}}},
  {id: 'quebrada', label: '', kind: 'chat_prompt', payload: {}},
]});
out.groups = groupMemories([
  {id: '1', kind: 'regra', fact: 'a'}, {id: '2', kind: 'fato', fact: 'b'},
  {id: '3', kind: 'regra', fact: 'c'}]).map(g => [g.kind, g.items.length]);
out.learned = learnedMemoriesFromMessage({actions: [
  {type: 'remember', memory_id: 'm1', summary: 'Guardado: x',
   kind: 'regra', scope: 'company'}, {type: 'other'}]});
out.tasks = summarizeTasks([{status: 'running'},
  {status: 'awaiting_safety_approval', needs_approval: true},
  {status: 'paused', resumable: true}, {status: 'done'}]);
out.buttonsApproval = taskButtons(
  {status: 'awaiting_safety_approval', needs_approval: true});
out.buttonsPaused = taskButtons({status: 'paused', resumable: true});
out.whatsapp = whatsappAutoState({
  channel: 'whatsapp_web', api_enabled: false, in_window_now: true,
  config: {enabled: true, paused: true, start_hour: 8, end_hour: 19},
  conversations: [{state: 'collecting'}, {state: 'known'}],
  queued_outbox: [{}]});
out.vapidBytes = Array.from(urlBase64ToUint8Array('AQIDBA'));
out.pushNotConfigured = pushState({status: {configured: false},
  permission: 'default', subscribed: false, supported: true}).mode;
out.pushOn = pushState({status: {configured: true},
  permission: 'granted', subscribed: true, supported: true}).mode;
out.pushDenied = pushState({status: {configured: true},
  permission: 'denied', subscribed: false, supported: true}).mode;
console.log(JSON.stringify(out));
""" % json.dumps(screen))
        self.assertEqual([a["id"] for a in out["suggested"]],
                         ["reagendar", "sync", "browser"])
        self.assertEqual(out["suggested"][0]["prompt"], "Reagende as OSs 2001")
        self.assertIn("Sincronize", out["suggested"][1]["prompt"])
        self.assertEqual(out["suggested"][2]["prompt"], "Confira a OS 2001")
        self.assertEqual(out["groups"], [["regra", 2], ["fato", 1]])
        self.assertEqual(out["learned"][0]["id"], "m1")
        self.assertEqual((out["tasks"]["active"], out["tasks"]["needsUser"],
                          out["tasks"]["running"]), (3, 2, 1))
        self.assertTrue(out["buttonsApproval"]["approve"])
        self.assertTrue(out["buttonsPaused"]["continue"])
        self.assertTrue(out["buttonsPaused"]["finish"])
        self.assertEqual(out["whatsapp"]["label"], "Pausado por você")
        self.assertEqual(out["whatsapp"]["inAttendance"], 1)
        self.assertEqual(out["whatsapp"]["queued"], 1)
        self.assertFalse(out["whatsapp"]["apiEnabled"])
        self.assertEqual(out["vapidBytes"], [1, 2, 3, 4])
        self.assertEqual(out["pushNotConfigured"], "not-configured")
        self.assertEqual(out["pushOn"], "on")
        self.assertEqual(out["pushDenied"], "denied")


class TestMiScreenWiring(unittest.TestCase):
    def assertMarkers(self, markers, text=PAGE):
        for marker in markers:
            self.assertIn(marker, text, marker)

    def test_layout_history_main_tools_collapsed_by_default(self):
        self.assertMarkers([
            # Histórico principal com scroll próprio; composer sempre visível.
            'data-testid="mi-chat-main"',
            'data-testid="mi-messages"',
            "flex-1 min-h-0 overflow-y-auto",
            'data-testid="mi-composer"',
            "shrink-0",
            # Ferramentas recolhidas por padrão, scroll interno, gaveta mobile.
            "const [toolsOpen, setToolsOpen] = useState(false);",
            'data-testid="mi-tools-toggle-btn"',
            'data-testid="mi-tools-panel"',
            'data-testid="mi-tools-scroll"',
            "max-w-[88vw]",
            # Lista de conversas recolhível com scroll próprio.
            'data-testid="mi-history-toggle-btn"',
            'data-testid="mi-conversation-list"',
            'data-testid="mi-conversation-list-scroll"',
            'data-testid="mi-drawer-backdrop"',
            # Seções dentro das ferramentas.
            'testId="mi-tools-section-tasks"',
            'testId="mi-tools-section-whatsapp"',
            'testId="mi-tools-section-memory"',
            'testId="mi-tools-section-notifications"',
            'testId="mi-tools-section-agent"',
            'data-testid="mi-vault-open-btn"',
            'data-testid="mi-local-agent-pair-btn"',
            'data-testid="mi-local-agent-download-btn"',
        ])

    def test_voice_overlay_continuous_no_button_x_barge_in(self):
        # Chamada global: overlay em VoiceCall, motor no provedor do App.
        call = (REPO / "frontend" / "src" / "components" / "mi"
                / "VoiceCall.js").read_text(encoding="utf-8")
        ctx = (REPO / "frontend" / "src" / "context" / "MiCallContext.js") \
            .read_text(encoding="utf-8")
        for marker in ('data-testid="mi-voice-overlay"',
                       'data-testid="mi-voice-close-btn"',
                       'mi-voice-indicator',
                       'data-testid="mi-voice-unsupported"',
                       'data-testid="mi-voice-recent"',
                       'data-testid="mi-voice-reason"',
                       'bg-neutral-950'):
            self.assertIn(marker, call)
        for marker in ("DEACTIVATE",
                       # TTS por frases a partir do streaming.
                       "splitSpeechSentences(stream.buffer)",
                       "enqueueSentence(sentence)",
                       "streamSpeechRef"):
            self.assertIn(marker, ctx)
        # Chamada escura, sem fundo azul; motivo exato da pausa.
        self.assertNotIn("#0a1f8f", call)
        self.assertIn("voiceReason.message", call)
        self.assertIn("parseVoiceError", ctx)
        # ElevenLabs obrigatória: nada de voz do navegador na chamada.
        self.assertNotIn("speakBrowser", ctx)
        self.assertNotIn("speechSynthesis", ctx)
        self.assertNotIn("Voz do navegador", call)
        self.assertIn("createSpeechQueue", ctx)
        self.assertIn("VOICE_ERROR", ctx)
        # Conversa nova automática: sem reusar a última conversa
        # persistida; vínculo é a conversa aberta (null = chat novo) e
        # há botão de nova conversa dentro da chamada.
        self.assertNotIn("mi:lastConversationId", ctx)
        self.assertNotIn("localStorage", ctx)
        self.assertIn("registeredIdRef", ctx)
        self.assertIn("startNewConversation", ctx)
        self.assertIn('data-testid="mi-call-new-conversation-btn"', call)
        self.assertIn("conversation-reset", PAGE)
        # Watchdog: nenhum estado espera para sempre.
        self.assertIn("voiceWatchdogAction", ctx)
        # Avatar flutuante no chat (cabeçalho e estado vazio), sem
        # rótulo de texto "Mi" como avatar.
        for marker in ('data-testid="mi-header-avatar-btn"',
                       'data-testid="mi-empty-avatar-btn"',
                       "<MiAvatar"):
            self.assertIn(marker, PAGE)
        self.assertNotIn(">Mi</div>", PAGE)
        # Sem botão/checkbox de conversa contínua (é o padrão).
        self.assertNotIn("mi-voice-continuous", PAGE)
        self.assertNotIn("SET_CONTINUOUS", PAGE)

    def test_memory_crud_and_learned_card(self):
        self.assertMarkers([
            'data-testid="mi-memory-panel"',
            'data-testid="mi-memory-form"',
            'data-testid="mi-memory-add-btn"',
            'data-testid="mi-memory-edit-save-btn"',
            "axios.get(`${API}/mi/memories`",
            "axios.post(`${API}/mi/memories`",
            "axios.put(`${API}/mi/memories/${editing.id}`",
            "axios.delete(`${API}/mi/memories/${row.id}`",
            'data-testid="mi-learned-memory-card"',
            "learnedMemoriesFromMessage(m)",
        ])

    def test_proactivity_suggested_actions_and_push_subscribe(self):
        self.assertMarkers([
            'data-testid="mi-suggested-actions"',
            "mi-suggested-action-${action.id}",
            "onSuggested={(prompt) => send(prompt)}",
            # Push: status, permissão, subscribe com VAPID, teste, desativar.
            'data-testid="mi-notifications-panel"',
            'data-testid="mi-notifications-enable-btn"',
            'data-testid="mi-notifications-test-btn"',
            "axios.get(`${API}/mi-notifications/status`",
            "window.Notification.requestPermission()",
            "pushManager.subscribe({",
            "applicationServerKey: urlBase64ToUint8Array(status.public_key)",
            "axios.post(`${API}/mi-notifications/subscribe`, sub.toJSON()",
            "axios.post(`${API}/mi-notifications/unsubscribe`",
            "Push não configurado no servidor",
        ])

    def test_whatsapp_auto_status_pause_web_not_api(self):
        self.assertMarkers([
            'data-testid="mi-whatsapp-panel"',
            'data-testid="mi-whatsapp-auto-status"',
            'data-testid="mi-whatsapp-auto-pause-btn"',
            'data-testid="mi-whatsapp-auto-resume-btn"',
            'data-testid="mi-whatsapp-conversations"',
            "axios.get(`${API}/mi/whatsapp/auto/status`",
            "axios.post(`${API}/mi/whatsapp/auto/pause`, { paused }",
            "/mi/whatsapp/auto/conversations/${encodeURIComponent(conv.phone || conv.id)}/pause",
            "WhatsApp Web",
            "não a API oficial",
            'data-testid="mi-whatsapp-connect-btn"',
        ])

    def test_mobile_background_tasks(self):
        self.assertMarkers([
            'data-testid="mi-background-indicator"',
            'data-testid="mi-background-tasks-panel"',
            'data-testid="mi-background-note"',
            "axios.get(`${API}/mi/tasks`",
            "mi-background-approve-${task.id}",
            "mi-background-continue-${task.id}",
            "mi-background-finish-${task.id}",
            "Pode fechar a tela",
        ])

    def test_service_worker_push_and_manifest_pwa(self):
        for marker in ("addEventListener('push'",
                       "addEventListener('notificationclick'",
                       "showNotification", "openWindow",
                       "payload.data.url"):
            self.assertIn(marker, SW, marker)
        self.assertEqual(MANIFEST["display"], "standalone")
        self.assertEqual(MANIFEST["scope"], "/")
        shortcuts = MANIFEST.get("shortcuts") or []
        self.assertTrue(any(s.get("url") == "/mi" for s in shortcuts))


class TestMiPinnedNotices(unittest.TestCase):
    def run_js(self, script):
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    @unittest.skipUnless(shutil.which("node"), "node não disponível")
    def test_notices_helpers_reopen_and_summary(self):
        screen = (REPO / "frontend" / "src" / "lib" / "miScreen.js").as_uri()
        out = self.run_js("""
import { noticesSummary, shouldReopenNotices, noticeTimeLabel }
  from %s;
const out = {};
const rows = [
  {id: 'n2', status: 'new', unread: true},
  {id: 'n1', status: 'read', unread: false},
];
out.summary = noticesSummary(rows);
out.empty = noticesSummary([]);
// Recolhido + aviso novo nunca visto: reabre.
out.reopenNew = shouldReopenNotices({knownIds: ['n1'], notices: rows,
  collapsed: true, initialized: true});
// Sem novidade, respeita o recolhido lembrado.
out.reopenNone = shouldReopenNotices({knownIds: ['n1', 'n2'],
  notices: rows, collapsed: true, initialized: true});
// Primeira carga não força abertura.
out.reopenFirstLoad = shouldReopenNotices({knownIds: [], notices: rows,
  collapsed: true, initialized: false});
// Aberto continua aberto.
out.reopenOpen = shouldReopenNotices({knownIds: [], notices: rows,
  collapsed: false, initialized: true});
const now = new Date('2026-12-27T15:00:00');
out.today = noticeTimeLabel('2026-12-27T11:30:00', now);
out.yesterday = noticeTimeLabel('2026-12-26T09:05:00', now);
out.old = noticeTimeLabel('2026-12-20T09:05:00', now);
out.invalid = noticeTimeLabel('lixo', now);
console.log(JSON.stringify(out));
""" % json.dumps(screen))
        self.assertEqual(out["summary"]["total"], 2)
        self.assertEqual(out["summary"]["unread"], 1)
        self.assertEqual(out["empty"]["total"], 0)
        self.assertTrue(out["reopenNew"])
        self.assertFalse(out["reopenNone"])
        self.assertFalse(out["reopenFirstLoad"])
        self.assertFalse(out["reopenOpen"])
        self.assertTrue(out["today"].startswith("hoje às "))
        self.assertTrue(out["yesterday"].startswith("ontem às "))
        self.assertTrue(out["old"].startswith("20/12 às "))
        self.assertEqual(out["invalid"], "")

    def test_pinned_notices_block_wiring(self):
        for marker in (
                # Bloco fixado acima do histórico, recolhível, contador.
                'data-testid="mi-pinned-notices"',
                'data-testid="mi-pinned-notices-toggle"',
                'data-testid="mi-pinned-notices-unread"',
                'data-testid="mi-pinned-notices-list"',
                "max-h-[34dvh] overflow-y-auto",
                "Avisos da MI",
                # Cada aviso: horário, ações recomendadas, lido/concluir/
                # dispensar; marcar todos como lidos no cabeçalho.
                "noticeTimeLabel(notice.created_at)",
                "mi-pinned-notice-read-${notice.id}",
                "mi-pinned-notice-done-${notice.id}",
                "mi-pinned-notice-dismiss-${notice.id}",
                'data-testid="mi-pinned-notices-read-all"',
                # APIs por usuário + polling + reabrir com novidade.
                "axios.get(`${API}/mi/notices`",
                "/mi/notices/${encodeURIComponent(notice.id)}/${action}",
                "axios.post(`${API}/mi/notices/read-all`",
                "axios.put(`${API}/mi/notices/prefs`",
                "shouldReopenNotices({",
                "setInterval(refreshNotices, 15000)",
                # Sem avisos o bloco some; histórico/composer intactos.
                "if (!summary.total) return null;",
                'data-testid="mi-messages"',
                'data-testid="mi-composer"',
        ):
            self.assertIn(marker, PAGE, marker)
        # O bloco fica acima do histórico na árvore da tela.
        self.assertLess(PAGE.index("<PinnedNotices"),
                        PAGE.index('data-testid="mi-messages"'))


if __name__ == "__main__":
    unittest.main()
