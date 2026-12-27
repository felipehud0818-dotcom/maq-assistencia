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
        # Chamada escura, sem fundo azul; motivo exato do fallback.
        self.assertNotIn("#0a1f8f", call)
        self.assertIn("voiceReason.message", call)
        self.assertIn("parseVoiceError", ctx)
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
