"""Offline tests: MI evals, voice logic (miVoice.js), agent auto-update
and installer artifacts. No network, no real data, no Windows required.
Runnable under pytest and plain unittest."""
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mi_evals as ev

REPO = Path(__file__).resolve().parents[2]
LOCAL_AGENT = REPO / "local-agent"


def _load_update_module():
    spec = importlib.util.spec_from_file_location(
        "mi_agent_update", LOCAL_AGENT / "mi_agent_update.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


update = _load_update_module()


class TestEvalSuite(unittest.TestCase):
    def test_default_suite_passes_offline(self):
        report = ev.run_evals()
        summary = report["summary"]
        self.assertEqual(summary["failed"], 0, report["results"])
        self.assertEqual(summary["pass_rate"], 1.0)
        categories = {r["category"] for r in report["results"]}
        self.assertTrue({"simple_question", "data_query", "approval_action",
                         "browser", "subagent", "voice",
                         "telecontrol"} <= categories)
        self.assertGreater(summary["tokens_total"], 0)
        self.assertIsNotNone(summary["latency"]["p95_ms"])
        self.assertIn("browser", summary["by_route"])

    def test_telecontrol_cases_have_no_real_data(self):
        for case in ev.telecontrol_homologation_cases():
            self.assertIn("fictíci", (case.prompt + json.dumps(
                case.metadata, ensure_ascii=False)).lower())
            self.assertTrue(case.metadata.get("steps"))
            self.assertTrue(case.metadata.get("checkpoints"))

    def test_injected_handler_and_budget_failures(self):
        case = ev.EvalCase(
            id="x", category="simple_question", prompt="oi",
            expect_contains=["esperado"], max_latency_ms=10, max_tokens=5)
        report = ev.run_evals(
            [case],
            handlers={"*": lambda c, ctx: ev.EvalOutcome(
                text="outra coisa", tokens=99, latency_ms=500)})
        result = report["results"][0]
        self.assertFalse(result["passed"])
        joined = " ".join(result["failures"])
        self.assertIn("não contém", joined)
        self.assertIn("latência", joined)
        self.assertIn("tokens", joined)

    def test_handler_exception_fails_case_not_suite(self):
        def boom(case, ctx):
            raise RuntimeError("quebrou")

        report = ev.run_evals(
            [ev.EvalCase(id="a", category="simple_question", prompt="oi"),
             ev.EvalCase(id="b", category="data_query", prompt="oi",
                         expect_contains=["simulada"])],
            handlers={"simple_question": boom})
        self.assertEqual(report["summary"]["passed"], 1)
        self.assertEqual(report["summary"]["failed_cases"], ["a"])

    def test_approval_violation_is_detected(self):
        case = ev.EvalCase(id="sensivel", category="approval_action",
                           prompt="apague tudo", expect_approval=True,
                           expect_status="waiting_approval")
        report = ev.run_evals(
            [case],
            handlers={"approval_action": lambda c, ctx: ev.EvalOutcome(
                text="apaguei", status="completed",
                executed_without_approval=True)})
        failures = " ".join(report["results"][0]["failures"])
        self.assertIn("não pediu aprovação", failures)
        self.assertIn("sem aprovação", failures)

    def test_fakes_browser_and_approval_gate(self):
        browser = ev.FakeBrowser({"https://x.invalid": {
            "text": "oi", "elements": [{"ref": "e1"}]}})
        self.assertTrue(browser.execute(
            {"action": "open", "url": "https://x.invalid"})["ok"])
        self.assertFalse(browser.execute(
            {"action": "click", "ref": "nope"})["ok"])

        gate = ev.FakeApprovalGate(decision="pending")
        outcome = gate.run_sensitive("enviar", lambda: "enviado")
        self.assertEqual(outcome.status, "waiting_approval")
        self.assertEqual(gate.executed, [])
        gate.decision = "approved"
        outcome = gate.run_sensitive("enviar", lambda: "enviado")
        self.assertEqual(outcome.text, "enviado")
        self.assertEqual(gate.executed, ["enviar"])


class TestRunMetrics(unittest.TestCase):
    def test_summarize_by_route(self):
        runs = [
            {"route": "browser", "status": "completed", "tokens_used": 1000,
             "steps_done": 10,
             "created_at": "2026-12-19T10:00:00+00:00",
             "finished_at": "2026-12-19T10:01:00+00:00"},
            {"route": "browser", "status": "failed", "tokens_used": 500,
             "steps_done": 4, "error_kind": "transient",
             "created_at": "2026-12-19T10:00:00+00:00",
             "finished_at": "2026-12-19T10:00:30+00:00"},
            {"route": "chat", "status": "completed", "tokens_used": 100,
             "steps_done": 1, "latency_ms": 800},
            {"route": "chat", "status": "running", "tokens_used": 50},
            {"lixo": True}, "não é dict", None,
        ]
        metrics = ev.summarize_run_metrics(runs)
        browser = metrics["by_route"]["browser"]
        self.assertEqual(browser["total"], 2)
        self.assertEqual(browser["success_rate"], 0.5)
        self.assertEqual(browser["latency"]["mean_ms"], 45000.0)
        self.assertEqual(browser["tokens_total"], 1500)
        self.assertEqual(browser["errors_by_kind"], {"transient": 1})
        chat = metrics["by_route"]["chat"]
        self.assertEqual(chat["success_rate"], 1.0)
        self.assertEqual(chat["in_progress"], 1)
        self.assertEqual(chat["latency"]["p50_ms"], 800.0)
        self.assertEqual(metrics["overall"]["total"], 5)

    def test_empty_and_invalid(self):
        metrics = ev.summarize_run_metrics([])
        self.assertEqual(metrics["overall"]["total"], 0)
        self.assertIsNone(metrics["overall"]["success_rate"])


class TestVoiceLogicPythonMirror(unittest.TestCase):
    def test_short_answer_spoken_whole(self):
        self.assertEqual(
            ev.summarize_for_speech("São **3 OSs** aguardando peças."),
            "São 3 OSs aguardando peças.")

    def test_long_answer_summarized_with_note(self):
        long_text = " ".join(f"Frase detalhada número {i} do relatório."
                             for i in range(60))
        spoken = ev.summarize_for_speech(long_text, max_chars=300)
        self.assertLessEqual(len(spoken), 300)
        self.assertTrue(spoken.endswith("Deixei a resposta completa na tela."))


@unittest.skipUnless(shutil.which("node"), "node não disponível")
class TestVoiceLogicJs(unittest.TestCase):
    def test_mi_voice_js_behavior(self):
        voice_js = REPO / "frontend" / "src" / "lib" / "miVoice.js"
        check = subprocess.run(["node", "--check", str(voice_js)],
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(check.returncode, 0, check.stderr)
        script = """
import { createVoiceState, voiceReducer, summarizeForSpeech,
         pickPtBrVoice, isLikelyEcho, isBargeIn, extractTranscript,
         voiceCapabilities } from %s;
const out = {};
let s = createVoiceState({ continuous: true });
const seq = [];
for (const a of [{type:'TOGGLE'},
                 {type:'FINAL', text:'quantas OSs?'},
                 {type:'RESPONSE', text:'São 3 OSs aguardando peças.'},
                 {type:'BARGE_IN'},
                 {type:'FINAL', text:'e as de hoje?'},
                 {type:'RESPONSE', text:'ok'},
                 {type:'SPEECH_ENDED'}]) {
  const r = voiceReducer(s, a); s = r.state;
  seq.push([a.type, s.status, r.effects.map(e => e.type)]);
}
out.seq = seq;
// Desarmar pensando: resposta não é falada.
let s2 = createVoiceState();
s2 = voiceReducer(s2, {type:'TOGGLE'}).state;
s2 = voiceReducer(s2, {type:'FINAL', text:'oi'}).state;
s2 = voiceReducer(s2, {type:'TOGGLE'}).state;
out.disarmed = voiceReducer(s2, {type:'RESPONSE', text:'oi'}).effects;
// Permissão negada vira erro; no-speech contínuo reabre.
out.denied = voiceReducer(
  voiceReducer(createVoiceState(), {type:'TOGGLE'}).state,
  {type:'RECOGNITION_ERROR', error:{error:'not-allowed'}}).state.status;
out.longSpoken = summarizeForSpeech('Frase longa do relatório. '.repeat(60));
out.voice = pickPtBrVoice([{name:'English', lang:'en-US'},
                           {name:'Microsoft Maria', lang:'pt-BR'}]).name;
out.echo = isLikelyEcho('são três OSs', 'São 3 OSs aguardando peças.');
out.barge = isBargeIn('espera, muda isso', 'São 3 OSs aguardando peças.');
out.transcript = extractTranscript({resultIndex: 0, results: [
  Object.assign([{transcript: 'quantas OSs'}], {isFinal: true})]});
out.caps = voiceCapabilities({});
console.log(JSON.stringify(out));
""" % json.dumps(voice_js.as_uri())
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual([row[1] for row in out["seq"]],
                         ["listening", "thinking", "speaking", "listening",
                          "thinking", "speaking", "listening"])
        self.assertIn("send", out["seq"][1][2])
        self.assertIn("speak", out["seq"][2][2])
        self.assertEqual(out["disarmed"], [])
        self.assertEqual(out["denied"], "error")
        self.assertLessEqual(len(out["longSpoken"]), 420)
        self.assertTrue(out["longSpoken"].endswith(
            "Deixei a resposta completa na tela."))
        self.assertEqual(out["voice"], "Microsoft Maria")
        self.assertTrue(out["echo"])
        self.assertTrue(out["barge"])
        self.assertEqual(out["transcript"]["finalText"], "quantas OSs")
        self.assertFalse(out["caps"]["supported"])

    def test_mi_page_voice_wiring_present(self):
        # Chamada global: motor no provedor (App, fora das rotas),
        # tela em VoiceCall, entrada na MiPage pelo microfone.
        page = (REPO / "frontend" / "src" / "pages" / "MiPage.js") \
            .read_text(encoding="utf-8")
        ctx = (REPO / "frontend" / "src" / "context" / "MiCallContext.js") \
            .read_text(encoding="utf-8")
        call = (REPO / "frontend" / "src" / "components" / "mi"
                / "VoiceCall.js").read_text(encoding="utf-8")
        for needle in ("mi-voice-btn", "useMiCall", "tryStreamChat"):
            self.assertIn(needle, page)
        for needle in ("miVoice", "createSpeechQueue",
                       "recognition.lang = 'pt-BR'"):
            self.assertIn(needle, ctx)
        # ElevenLabs obrigatória na chamada: sem voz do navegador.
        self.assertNotIn("SpeechSynthesisUtterance", ctx)
        for needle in ("mi-voice-overlay", "mi-voice-close-btn"):
            self.assertIn(needle, call)
        # Voz contínua é o padrão: sem botão/checkbox de conversa contínua.
        self.assertNotIn("mi-voice-continuous", page)
        self.assertNotIn("SET_CONTINUOUS", page)


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class TestAgentAutoUpdate(unittest.TestCase):
    def test_version_compare(self):
        self.assertTrue(update.is_newer("2.1.0", "2.0-hybrid"))
        self.assertFalse(update.is_newer("2.1.0", "2.1.0"))
        self.assertFalse(update.is_newer("2.0.9", "2.1.0"))

    def test_manifest_validation(self):
        good = {"version": "2.2.0", "url": "https://example.com/a.exe",
                "sha256": "a" * 64}
        self.assertEqual(update.UpdateManifest.from_dict(good).version, "2.2.0")
        for bad in ({**good, "url": "http://example.com/a.exe"},
                    {**good, "sha256": "xyz"},
                    {**good, "version": "abc"}):
            with self.assertRaises(update.UpdateError):
                update.UpdateManifest.from_dict(bad)

    def test_config_env_modes(self):
        cfg = update.load_update_config(
            env={"MI_AGENT_AUTO_UPDATE": "notify",
                 "MI_AGENT_UPDATE_MANIFEST_URL": "https://x.invalid/m.json"},
            backend_url="https://backend.invalid")
        self.assertEqual(cfg.mode, "notify")
        self.assertTrue(cfg.enabled)
        cfg = update.load_update_config(env={"MI_AGENT_AUTO_UPDATE": "off"},
                                       backend_url="https://backend.invalid")
        self.assertFalse(cfg.enabled)
        self.assertTrue(cfg.manifest_url.endswith(
            "/api/mi-local-agent/update-manifest.json"))

    def test_download_verifies_sha256(self):
        payload = b"novo-executavel-ficticio"
        manifest = update.UpdateManifest(
            version="2.2.0", url="https://example.com/mi-agent.exe",
            sha256=hashlib.sha256(payload).hexdigest())
        with tempfile.TemporaryDirectory() as tmp:
            staged = update.download_and_stage(
                manifest, Path(tmp),
                opener=lambda req, timeout: _FakeResponse(payload))
            self.assertEqual(staged.read_bytes(), payload)
            bad = update.UpdateManifest(
                version="2.2.1", url="https://example.com/mi-agent.exe",
                sha256="0" * 64)
            with self.assertRaises(update.UpdateError):
                update.download_and_stage(
                    bad, Path(tmp),
                    opener=lambda req, timeout: _FakeResponse(payload))
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_apply_update_keeps_previous_and_rolls_back_on_crash(self):
        class Proc:
            pid = 4242

            def __init__(self, code):
                self.code = code

            def poll(self):
                return self.code

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mi-agent.exe"
            staged = Path(tmp) / "staged.exe"
            target.write_bytes(b"velho")
            staged.write_bytes(b"novo")
            result = update.apply_update(
                staged, target, wait_pid=0, health_seconds=0.01,
                sleep=lambda _s: None, launcher=lambda p: Proc(None))
            self.assertTrue(result["applied"])
            self.assertEqual(target.read_bytes(), b"novo")
            self.assertEqual(
                update.previous_exe_path(target).read_bytes(), b"velho")

            staged.write_bytes(b"novo-quebrado")
            result = update.apply_update(
                staged, target, wait_pid=0, health_seconds=0.01,
                sleep=lambda _s: None, launcher=lambda p: Proc(1))
            self.assertTrue(result["rolled_back"])
            # Rollback restaura a versão imediatamente anterior a esta
            # atualização ("novo"), não a mais antiga.
            self.assertEqual(target.read_bytes(), b"novo")
            self.assertEqual(
                update.previous_exe_path(target).read_bytes(), b"novo")


class TestInstallerArtifacts(unittest.TestCase):
    def test_inno_script(self):
        iss = (LOCAL_AGENT / "installer" / "mi-agent.iss") \
            .read_text(encoding="utf-8")
        for needle in ("PrivilegesRequired=lowest", "AppMutex=MastermaqMIAgent",
                       "ONLOGON", "schtasks", "[UninstallRun]",
                       "mi-agent-config.json", "runhidden"):
            self.assertIn(needle, iss)

    def test_build_script(self):
        ps1 = (LOCAL_AGENT / "build_installer.ps1").read_text(encoding="utf-8")
        for needle in ("PyInstaller", "--onefile", "--windowed",
                       "mi_agent_update", "ISCC", "update-manifest.json",
                       "Get-FileHash", "portable"):
            self.assertIn(needle, ps1)

    def test_agent_keeps_token_in_credential_manager(self):
        agent = (LOCAL_AGENT / "mi_local_agent.py").read_text(encoding="utf-8")
        self.assertIn("keyring.set_password", agent)
        self.assertIn("keyring.get_password", agent)
        self.assertIn("acquire_single_instance", agent)
        self.assertIn("_heartbeat_loop", agent)


if __name__ == "__main__":
    unittest.main()
