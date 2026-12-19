"""MI Local Agent for Windows. Outbound-only HTTPS; no browser extension."""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import logging
import threading
from pathlib import Path
from urllib.parse import urlparse
import keyring
import pystray
from PIL import Image, ImageDraw

import httpx
from playwright.sync_api import sync_playwright

# Build opcional com Chromium embutido (build_installer.ps1 -BundleChromium):
# o Playwright procura os navegadores dentro do pacote congelado.
if getattr(sys, "frozen", False):
    _bundled_browsers = Path(getattr(sys, "_MEIPASS", "")) / "ms-playwright"
    if _bundled_browsers.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH",
                              str(_bundled_browsers))

try:
    import mi_agent_update as agent_update
except ImportError:  # pacote .zip antigo sem o módulo: segue sem auto-update
    agent_update = None

AGENT_VERSION = "2.1.0"
CAPABILITIES = {
    "hybrid": True, "structured_snapshot": True, "downloads": True,
    "uploads": True, "tabs": True, "screenshot": True,
    "auto_update": agent_update is not None, "tray_diagnostics": True,
}
if os.name == "nt":
    LOG_DIR = Path(os.path.expandvars(os.path.join("%LOCALAPPDATA%", "Mastermaq", "MI")))
else:  # development/tests off Windows
    LOG_DIR = Path(os.getenv("MI_AGENT_DATA_DIR",
                             str(Path.home() / ".local" / "share" / "mastermaq-mi")))
LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=str(LOG_DIR / "agent.log"), level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("mi-local-agent")
STOP_EVENT = threading.Event()
TASK_ACTIVE = threading.Event()
TRAY_ICON = None
AGENT_STATE = "Iniciando"
UPDATE_STATE = {"last_check": None, "available": None, "staged": None,
                "error": None}
_UPDATE_LOCK = threading.Lock()


def _install_dir() -> Path:
    """Pasta do programa: ao lado do .exe (PyInstaller) ou do script."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _load_config() -> dict:
    try:
        data = json.loads((_install_dir() / "mi-agent-config.json")
                          .read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _backend_url() -> str:
    """Env wins; then mi-agent-config.json beside the exe/script (injected
    into the downloaded package/installer); then the production default."""
    env = (os.getenv("MI_BACKEND_URL") or "").strip()
    if env:
        return env.rstrip("/")
    url = str(_load_config().get("backend_url") or "").strip()
    if url:
        return url.rstrip("/")
    return "https://mastermaq-system.online"


BASE = _backend_url()
OBSERVE_TIMEOUT = max(120, int(os.getenv("MI_AGENT_OBSERVE_TIMEOUT", "300")))
HEARTBEAT_SECONDS = max(5, int(os.getenv("MI_AGENT_HEARTBEAT_SECONDS", "15")))
_LOCK_HANDLE = None


_MUTEX_HANDLE = None


def acquire_single_instance() -> bool:
    """Named mutex (Windows) + file lock: setup/start/autostart cannot run
    duplicate agents. The installer uses the same mutex (AppMutex) to ask
    for the agent to close before replacing the exe."""
    global _LOCK_HANDLE, _MUTEX_HANDLE
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.CreateMutexW(
                None, False, "MastermaqMIAgent")
            if not handle or ctypes.windll.kernel32.GetLastError() == 183:
                return False  # ERROR_ALREADY_EXISTS
            _MUTEX_HANDLE = handle
        except Exception:
            pass  # o lock de arquivo abaixo continua valendo
    lock_path = LOG_DIR / "agent.lock"
    handle = open(lock_path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _LOCK_HANDLE = handle
    return True


def _heartbeat_loop(headers):
    while not STOP_EVENT.wait(HEARTBEAT_SECONDS):
        try:
            with httpx.Client(headers=headers) as client:
                api(client, "POST", "/api/mi-local-agent/heartbeat", timeout=15,
                    json={"capabilities": CAPABILITIES,
                          "agent_version": AGENT_VERSION})
        except Exception:
            log.warning("Heartbeat falhou; tentando novamente no próximo ciclo.")
PROFILE = Path(os.path.expandvars(os.getenv("MI_AGENT_PROFILE_DIR", os.path.join(os.path.expandvars("%LOCALAPPDATA%"), "Mastermaq", "MI", "ChromeProfile"))))
KEYRING_SERVICE = "Mastermaq MI Local Agent"
KEYRING_USER = "device-token"
POLL_SECONDS = max(3, int(os.getenv("MI_AGENT_POLL_SECONDS", "5")))
VIEWPORT = {"width": 1365, "height": 900}


def load_token() -> str:
    return keyring.get_password(KEYRING_SERVICE, KEYRING_USER) or ""


def save_token(token: str):
    keyring.set_password(KEYRING_SERVICE, KEYRING_USER, token)


def api(client: httpx.Client, method: str, path: str, timeout=30, **kwargs):
    response = client.request(method, BASE + path, timeout=timeout, **kwargs)
    response.raise_for_status()
    return response.json() if response.content else {}


def pair():
    import tkinter as tk
    from tkinter import messagebox, simpledialog

    root = tk.Tk()
    root.withdraw()
    code = simpledialog.askstring(
        "Parear computador com a MI",
        "Gere um código na tela da MI e informe-o aqui.\nO código expira em 5 minutos.",
        parent=root,
    )
    if not code:
        root.destroy()
        raise RuntimeError("Pareamento cancelado pelo usuário.")
    name = simpledialog.askstring(
        "Identificar computador", "Nome deste computador:",
        initialvalue=os.getenv("COMPUTERNAME", "Meu computador"),
        parent=root,
    ) or os.getenv("COMPUTERNAME", "MI Windows")
    try:
        with httpx.Client() as client:
            data = api(client, "POST", "/api/mi-local-agent/pair",
                       json={"code": code.strip(), "device_name": name[:80],
                             "capabilities": CAPABILITIES,
                             "agent_version": AGENT_VERSION})
        save_token(data["token"])
        messagebox.showinfo(
            "Mastermaq MI", "Computador pareado com sucesso.\nA MI ficará disponível em segundo plano.",
            parent=root,
        )
    except Exception as exc:
        messagebox.showerror("Falha no pareamento", str(exc)[:1000], parent=root)
        root.destroy()
        raise
    root.destroy()


def _tray_image():
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(20, 48, 82, 255))
    draw.text((15, 17), "MI", fill=(255, 255, 255, 255))
    return image


def _notify(message, title="Mastermaq MI"):
    if TRAY_ICON:
        try:
            TRAY_ICON.notify(message, title)
        except Exception:
            pass


def _tray_status(icon, _item):
    icon.notify(
        f"Versão {AGENT_VERSION} — {AGENT_STATE}. "
        "Ele só chama o Meta Muse quando recebe uma tarefa.",
        "Mastermaq MI")


def _open_path(path: Path):
    try:
        if os.name == "nt":
            os.startfile(str(path))  # noqa: S606 (pasta de logs do próprio agente)
        else:
            import subprocess
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:
        log.exception("Não foi possível abrir %s", path)


def _tray_open_logs(_icon, _item):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _open_path(LOG_DIR)


def _tray_open_log_file(_icon, _item):
    log_file = LOG_DIR / "agent.log"
    _open_path(log_file if log_file.is_file() else LOG_DIR)


def _tray_check_update(icon, _item):
    threading.Thread(target=_check_for_update, kwargs={"manual": True},
                     daemon=True, name="mi-update-manual").start()
    icon.notify("Verificando atualização…", "Mastermaq MI")


def _previous_exe():
    if agent_update is None or not getattr(sys, "frozen", False):
        return None
    prev = agent_update.previous_exe_path(Path(sys.executable))
    return prev if prev.is_file() else None


def _tray_rollback(icon, _item):
    if _previous_exe() is None:
        icon.notify("Não há versão anterior guardada.", "Mastermaq MI")
        return
    try:
        agent_update.rollback(Path(sys.executable))
    except Exception as exc:
        log.exception("Rollback falhou")
        icon.notify(f"Não foi possível restaurar: {exc}"[:200], "Mastermaq MI")
        return
    icon.notify("Restaurando a versão anterior; o agente vai reiniciar.",
                "Mastermaq MI")
    STOP_EVENT.set()
    icon.stop()


def _tray_exit(icon, _item):
    STOP_EVENT.set()
    icon.stop()


def start_tray():
    global TRAY_ICON
    menu = pystray.Menu(
        pystray.MenuItem(lambda _item: f"Status: {AGENT_STATE} (v{AGENT_VERSION})",
                         _tray_status, enabled=False),
        pystray.MenuItem("Sobre consumo de IA", _tray_status),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Abrir pasta de logs", _tray_open_logs),
        pystray.MenuItem("Abrir arquivo de log", _tray_open_log_file),
        pystray.MenuItem("Verificar atualização", _tray_check_update,
                         visible=lambda _item: agent_update is not None),
        pystray.MenuItem("Restaurar versão anterior", _tray_rollback,
                         visible=lambda _item: _previous_exe() is not None),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Encerrar agente", _tray_exit),
    )
    TRAY_ICON = pystray.Icon("MastermaqMI", _tray_image(), "Mastermaq MI — Conectando", menu)
    TRAY_ICON.run_detached()


def set_tray_title(value):
    global AGENT_STATE
    AGENT_STATE = value
    if TRAY_ICON:
        try:
            TRAY_ICON.title = "Mastermaq MI — " + value
        except Exception:
            pass


# --- Auto-update -------------------------------------------------------------
# Verifica o manifesto, baixa com SHA-256 e aplica só com o agente ocioso.
# O token continua no Gerenciador de Credenciais; nada aqui o lê ou move.

def _update_config():
    if agent_update is None:
        return None
    return agent_update.load_update_config(config=_load_config(),
                                           backend_url=BASE)


def _apply_staged_update(staged: Path, version: str):
    """Espera ficar ocioso, lança o auxiliar de troca e encerra."""
    while TASK_ACTIVE.is_set() and not STOP_EVENT.wait(5):
        pass
    if STOP_EVENT.is_set():
        return
    log.info("Aplicando atualização para %s (agente ocioso).", version)
    _notify(f"Atualizando o agente MI para a versão {version}; "
            "ele reinicia em seguida.")
    agent_update.launch_apply_helper(staged, Path(sys.executable))
    STOP_EVENT.set()
    if TRAY_ICON:
        try:
            TRAY_ICON.stop()
        except Exception:
            pass


def _check_for_update(manual: bool = False):
    config = _update_config()
    if config is None or not config.enabled:
        if manual:
            _notify("Atualização automática desativada ou sem manifesto "
                    "configurado.")
        return None
    if not _UPDATE_LOCK.acquire(blocking=False):
        return None
    try:
        UPDATE_STATE["last_check"] = time.time()
        manifest = agent_update.check_for_update(
            config.manifest_url, AGENT_VERSION)
        if manifest is None:
            UPDATE_STATE.update(available=None, error=None)
            if manual:
                _notify(f"O agente já está na versão mais recente "
                        f"({AGENT_VERSION}).")
            return None
        UPDATE_STATE["available"] = manifest.version
        log.info("Atualização disponível: %s -> %s",
                 AGENT_VERSION, manifest.version)
        staged = agent_update.download_and_stage(
            manifest, LOG_DIR / "updates")
        UPDATE_STATE["staged"] = str(staged)
        UPDATE_STATE["error"] = None
        if config.mode == "notify" or not getattr(sys, "frozen", False):
            _notify(f"Versão {manifest.version} baixada e verificada. "
                    "Ela será aplicada na próxima instalação/atualização "
                    "manual." if not getattr(sys, "frozen", False) else
                    f"Versão {manifest.version} baixada e verificada; "
                    "aguardando aplicação.")
            return manifest
        threading.Thread(target=_apply_staged_update,
                         args=(staged, manifest.version), daemon=True,
                         name="mi-update-apply").start()
        return manifest
    except Exception as exc:
        UPDATE_STATE["error"] = str(exc)[:300]
        log.warning("Verificação de atualização falhou: %s", exc)
        if manual:
            _notify(f"Não foi possível verificar atualização: {exc}"[:220])
        return None
    finally:
        _UPDATE_LOCK.release()


def _update_loop():
    config = _update_config()
    if config is None or not config.enabled:
        log.info("Auto-update desativado (sem manifesto ou modo off).")
        return
    log.info("Auto-update ativo: manifesto %s, modo %s, a cada %ss.",
             config.manifest_url, config.mode, config.check_interval_seconds)
    if STOP_EVENT.wait(120):  # não compete com a largada/pareamento
        return
    while not STOP_EVENT.is_set():
        _check_for_update()
        if STOP_EVENT.wait(config.check_interval_seconds):
            return


def _safe_title(page) -> str:
    try:
        return page.title()
    except Exception:
        return ""


def _hybrid_error(code: str, message: str, retryable: bool = False) -> dict:
    return {"ok": False,
            "error": {"code": code, "message": str(message)[:1000],
                      "retryable": bool(retryable)}}


class BrowserDriver:
    def __init__(self, allowed_domains=None):
        self.allowed_domains = [str(x).lower().removeprefix("www.") for x in (allowed_domains or [])]
        self.play = sync_playwright().start()
        PROFILE.mkdir(parents=True, exist_ok=True)
        launch_args = {
            "user_data_dir": str(PROFILE), "headless": False, "viewport": VIEWPORT,
            "args": ["--disable-extensions", "--no-first-run", "--no-default-browser-check"],
        }
        try:
            self.context = self.play.chromium.launch_persistent_context(channel="chrome", **launch_args)
        except Exception:
            # Fallback to the bundled Chromium installed by setup.bat.
            self.context = self.play.chromium.launch_persistent_context(**launch_args)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self._elements = {}
        self._dialogs = []

        def _on_dialog(dialog):
            # Never auto-confirm dialogs; record and dismiss so the model
            # sees it in the next observation and can ask the user.
            self._dialogs.append(f"{dialog.type}: {dialog.message}"[:300])
            try:
                dialog.dismiss()
            except Exception:
                pass

        self.context.on("dialog", _on_dialog)

    def validate_page(self):
        url = self.page.url or "about:blank"
        if url == "about:blank":
            return
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if not host or not any(host == d or host.endswith("." + d) for d in self.allowed_domains):
            raise PermissionError("Navegação fora dos domínios autorizados: " + host)
        page_identity = parsed.netloc + parsed.path + parsed.query + " " + self.page.title()
        if "manual" in page_identity.lower() or "manuais" in page_identity.lower():
            raise PermissionError("Acesso a manual técnico bloqueado para proteger conteúdo confidencial.")

    def screenshot(self) -> bytes:
        self.validate_page()
        return self.page.screenshot(type="png", full_page=False)

    def execute(self, actions: list):
        for action in actions:
            kind = action.get("type")
            if kind == "click":
                button = action.get("button", "left")
                if button == "back":
                    self.page.go_back()
                elif button == "forward":
                    self.page.go_forward()
                else:
                    self.page.mouse.click(int(action["x"]), int(action["y"]),
                                          button="middle" if button == "wheel" else button)
            elif kind == "double_click":
                self.page.mouse.dblclick(int(action["x"]), int(action["y"]))
            elif kind == "move":
                self.page.mouse.move(int(action["x"]), int(action["y"]))
            elif kind == "drag":
                path = action.get("path") or []
                if path:
                    self.page.mouse.move(path[0]["x"], path[0]["y"])
                    self.page.mouse.down()
                    for point in path[1:]:
                        self.page.mouse.move(point["x"], point["y"])
                    self.page.mouse.up()
            elif kind == "scroll":
                self.page.mouse.move(int(action.get("x", 1)), int(action.get("y", 1)))
                self.page.mouse.wheel(int(action.get("scroll_x", 0)), int(action.get("scroll_y", 0)))
            elif kind == "keypress":
                keys = action.get("keys") or []
                if keys:
                    aliases = {"CTRL": "Control", "CMD": "Meta", "COMMAND": "Meta",
                               "OPTION": "Alt", "ALT": "Alt", "ESC": "Escape",
                               "RETURN": "Enter", "SPACE": "Space"}
                    normalized = [aliases.get(str(k).upper(), str(k)) for k in keys]
                    self.page.keyboard.press("+".join(normalized))
            elif kind == "type":
                self.page.keyboard.insert_text(str(action.get("text", "")))
            elif kind == "wait":
                self.page.wait_for_timeout(1000)
            elif kind == "screenshot":
                continue
            else:
                raise ValueError(f"Ação do Muse não suportada: {kind}")
            self.page.wait_for_timeout(250)
            self.validate_page()

    # -- hybrid structured executor -----------------------------------------
    SNAPSHOT_JS = r"""
    () => {
      const visible = (el) => {
        const r = el.getBoundingClientRect();
        const s = window.getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'
          && s.display !== 'none';
      };
      const labelFor = (el) => {
        if (el.id) {
          const lab = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
          if (lab) return lab.innerText.trim();
        }
        const wrap = el.closest('label');
        return wrap ? wrap.innerText.trim() : '';
      };
      const nameOf = (el) => (
        el.getAttribute('aria-label') || labelFor(el) ||
        el.getAttribute('placeholder') || el.getAttribute('title') ||
        (el.innerText || '').trim().split('\n')[0] || el.value || ''
      ).slice(0, 160);
      const roleOf = (el) => {
        const explicit = el.getAttribute('role');
        if (explicit) return explicit;
        const tag = el.tagName.toLowerCase();
        if (tag === 'a') return 'link';
        if (tag === 'button') return 'button';
        if (tag === 'select') return 'combobox';
        if (tag === 'textarea') return 'textbox';
        if (tag === 'input') {
          const t = (el.type || 'text').toLowerCase();
          if (t === 'checkbox') return 'checkbox';
          if (t === 'radio') return 'radio';
          if (['submit','button','reset'].includes(t)) return 'button';
          return 'textbox';
        }
        return tag;
      };
      document.querySelectorAll('[data-mi-ref]').forEach(
        (el) => el.removeAttribute('data-mi-ref'));
      const selector = 'a[href], button, input, select, textarea, '
        + '[role="button"], [role="link"], [role="tab"], [role="menuitem"], '
        + '[role="checkbox"], [role="radio"], [contenteditable="true"]';
      const elements = [];
      let seq = 0;
      for (const el of document.querySelectorAll(selector)) {
        if (elements.length >= 120 || !visible(el)) continue;
        seq += 1;
        const ref = 'e' + seq;
        el.setAttribute('data-mi-ref', ref);
        const item = {
          ref, role: roleOf(el), name: nameOf(el),
          type: (el.getAttribute('type') || el.tagName).toLowerCase(),
          value: el.type === 'password' ? '' : String(el.value ?? '').slice(0, 200),
          enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
          checked: (el.type === 'checkbox' || el.type === 'radio')
            ? !!el.checked : null,
        };
        if (el.tagName === 'SELECT') {
          item.options = Array.from(el.options).slice(0, 30)
            .map((o) => (o.text || o.value || '').trim());
        }
        elements.push(item);
      }
      const tables = [];
      document.querySelectorAll('table').forEach((table, ti) => {
        if (tables.length >= 6 || !visible(table)) return;
        const rows = Array.from(table.querySelectorAll('tr'));
        const cellText = (row) => Array.from(row.querySelectorAll('th,td'))
          .slice(0, 12).map((c) => (c.innerText || '').trim().slice(0, 120));
        const headerRow = rows.find((r) => r.querySelector('th'));
        tables.push({
          ref: 't' + (ti + 1),
          caption: (table.caption ? table.caption.innerText.trim() : '').slice(0, 160),
          headers: headerRow ? cellText(headerRow) : [],
          rows: rows.filter((r) => r !== headerRow).slice(0, 20).map(cellText),
          total_rows: rows.length,
        });
        table.setAttribute('data-mi-ref', 't' + (ti + 1));
      });
      return {
        url: location.href,
        title: document.title || '',
        text: (document.body ? document.body.innerText : '').slice(0, 6000),
        elements, tables,
      };
    }
    """

    def snapshot(self) -> dict:
        self.validate_page()
        data = self.page.evaluate(self.SNAPSHOT_JS)
        self._elements = {e["ref"]: e for e in data.get("elements") or []}
        data["tabs"] = [
            {"index": i, "url": p.url, "title": _safe_title(p),
             "active": p is self.page}
            for i, p in enumerate(self.context.pages)
        ]
        data["dialogs"] = list(getattr(self, "_dialogs", []))[-5:]
        return data

    def _locator(self, ref: str):
        """Resilient locator: stable ref, then role+name, label, text."""
        locator = self.page.locator(f'[data-mi-ref="{ref}"]')
        if locator.count() > 0:
            return locator.first
        element = (getattr(self, "_elements", {}) or {}).get(ref) or {}
        role, name = element.get("role"), element.get("name")
        if role and name:
            try:
                candidate = self.page.get_by_role(role, name=name)
                if candidate.count() > 0:
                    return candidate.first
            except Exception:
                pass
            for factory in (self.page.get_by_label, self.page.get_by_text):
                try:
                    candidate = factory(name)
                    if candidate.count() > 0:
                        return candidate.first
                except Exception:
                    continue
        raise LookupError(f"Elemento {ref} não encontrado; novo snapshot necessário.")

    def execute_hybrid(self, action: dict) -> dict:
        """Execute one structured action; returns a structured result."""
        kind = action.get("action")
        try:
            if kind == "open":
                url = str(action.get("url") or "")
                self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
            elif kind == "snapshot":
                pass
            elif kind == "click":
                self._locator(str(action["ref"])).click(timeout=10000)
                self.page.wait_for_load_state("domcontentloaded", timeout=10000)
            elif kind == "type":
                locator = self._locator(str(action["ref"]))
                locator.click(timeout=10000)
                try:
                    locator.fill(str(action.get("text") or ""), timeout=5000)
                except Exception:
                    self.page.keyboard.press("Control+A")
                    self.page.keyboard.insert_text(str(action.get("text") or ""))
                if action.get("submit"):
                    self.page.keyboard.press("Enter")
                    self.page.wait_for_load_state("domcontentloaded", timeout=10000)
            elif kind == "select":
                locator = self._locator(str(action["ref"]))
                value = str(action.get("value") or "")
                try:
                    locator.select_option(label=value, timeout=5000)
                except Exception:
                    locator.select_option(value=value, timeout=5000)
            elif kind == "press":
                self.page.keyboard.press(str(action.get("key") or "Enter"))
            elif kind == "scroll":
                amount = int(action.get("amount") or 600)
                if action.get("direction") == "up":
                    amount = -amount
                self.page.mouse.wheel(0, amount)
            elif kind == "wait_for":
                timeout = max(1, min(60, int(action.get("timeout_seconds") or 15))) * 1000
                if action.get("wait_text"):
                    self.page.get_by_text(str(action["wait_text"])).first.wait_for(
                        state="visible", timeout=timeout)
                elif action.get("url_contains"):
                    self.page.wait_for_url(
                        lambda u: str(action["url_contains"]) in u, timeout=timeout)
                elif action.get("network_idle"):
                    self.page.wait_for_load_state("networkidle", timeout=timeout)
                else:
                    self.page.wait_for_load_state("domcontentloaded", timeout=timeout)
            elif kind == "extract_table":
                ref = str(action.get("ref") or "")
                max_rows = max(1, min(200, int(action.get("max_rows") or 50)))
                rows = self.page.evaluate(
                    """([ref, maxRows]) => {
                      const table = document.querySelector(`[data-mi-ref="${ref}"]`)
                        || document.querySelector('table');
                      if (!table) return null;
                      return Array.from(table.querySelectorAll('tr'))
                        .slice(0, maxRows)
                        .map((r) => Array.from(r.querySelectorAll('th,td'))
                          .map((c) => (c.innerText || '').trim()));
                    }""", [ref, max_rows])
                if rows is None:
                    return _hybrid_error("table_not_found", "Tabela não encontrada.")
                self.validate_page()
                return {"ok": True, "action": kind, "table": rows}
            elif kind == "download":
                download_dir = LOG_DIR / "downloads"
                download_dir.mkdir(parents=True, exist_ok=True)
                with self.page.expect_download(timeout=30000) as info:
                    self._locator(str(action["ref"])).click(timeout=10000)
                download = info.value
                safe_name = Path(download.suggested_filename or "download").name
                target = download_dir / safe_name
                download.save_as(str(target))
                size = target.stat().st_size
                if size > 25 * 1024 * 1024:
                    target.unlink(missing_ok=True)
                    return _hybrid_error("download_too_large",
                                         "Download excede 25 MiB e foi descartado.")
                self.validate_page()
                return {"ok": True, "action": kind,
                        "download": {"file_name": safe_name, "size_bytes": size}}
            elif kind == "upload":
                # Only files the user placed in the authorized uploads folder.
                upload_dir = LOG_DIR / "uploads"
                upload_dir.mkdir(parents=True, exist_ok=True)
                name = Path(str(action.get("file_name") or "")).name
                candidate = upload_dir / name
                if not name or not candidate.is_file():
                    return _hybrid_error(
                        "upload_not_authorized",
                        "Arquivo não está na pasta autorizada de uploads da MI.")
                if candidate.stat().st_size > 10 * 1024 * 1024:
                    return _hybrid_error("upload_too_large", "Arquivo excede 10 MiB.")
                self._locator(str(action["ref"])).set_input_files(str(candidate))
            elif kind == "tabs":
                operation = action.get("operation") or "list"
                pages = self.context.pages
                if operation == "switch":
                    index = int(action.get("index") or 0)
                    if not 0 <= index < len(pages):
                        return _hybrid_error("tab_not_found", "Aba inexistente.")
                    self.page = pages[index]
                    self.page.bring_to_front()
                elif operation == "close":
                    index = int(action.get("index") or 0)
                    if not 0 <= index < len(pages) or len(pages) == 1:
                        return _hybrid_error("tab_not_found",
                                             "Aba inexistente ou última aba.")
                    closing = pages[index]
                    if closing is self.page:
                        self.page = pages[0] if index else pages[1]
                    closing.close()
            elif kind == "screenshot":
                shot = base64.b64encode(self.screenshot()).decode("ascii")
                return {"ok": True, "action": kind, "screenshot_b64": shot}
            else:
                return _hybrid_error("unknown_action", f"Ação desconhecida: {kind}")
            self.validate_page()
            return {"ok": True, "action": kind, "url": self.page.url}
        except PermissionError as exc:
            return _hybrid_error("policy_blocked", str(exc))
        except LookupError as exc:
            return _hybrid_error("element_not_found", str(exc), retryable=True)
        except Exception as exc:
            name = type(exc).__name__
            retryable = name in ("TimeoutError", "Timeout")
            return _hybrid_error("action_failed",
                                 f"{name}: {str(exc)[:500]}", retryable=retryable)

    def close(self):
        self.context.close()
        self.play.stop()


def run_hybrid_task(client, driver: BrowserDriver, task: dict, call_id):
    """Structured loop: snapshot -> backend/model -> action -> snapshot."""
    tid = task["id"]
    action_result = None
    screenshot_b64 = None
    if task.get("resume_approved") and task.get("pending_hybrid_action"):
        # The administrator approved this exact action; execute it once,
        # then report through the normal observation channel.
        action_result = driver.execute_hybrid(task["pending_hybrid_action"])
        screenshot_b64 = action_result.pop("screenshot_b64", None)
    while not STOP_EVENT.is_set():
        try:
            observation = driver.snapshot()
        except Exception as exc:
            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                json={"error": str(exc)[:1000], "call_id": call_id})
            log.exception("Snapshot bloqueado pela política local")
            return
        step = api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/observe-hybrid",
                   timeout=OBSERVE_TIMEOUT,
                   json={"observation": observation,
                         "action_result": action_result,
                         "call_id": call_id,
                         "screenshot_b64": screenshot_b64})
        action_result = None
        screenshot_b64 = None
        if step.get("done"):
            log.info("Tarefa híbrida encerrada: %s", step.get("message", ""))
            return
        if step.get("needs_approval"):
            log.warning("Tarefa híbrida aguardando aprovação.")
            if TRAY_ICON:
                TRAY_ICON.notify(
                    "A MI precisa de uma aprovação no painel do Mastermaq.",
                    "Mastermaq MI")
            STOP_EVENT.wait(5)
            return
        action = step.get("action")
        if not action:
            log.warning("Backend não retornou ação híbrida; encerrando tarefa.")
            return
        call_id = step.get("call_id") or action.get("call_id")
        action_result = driver.execute_hybrid(action)
        screenshot_b64 = action_result.pop("screenshot_b64", None)


def run():
    if not acquire_single_instance():
        log.warning("Outro agente MI já está em execução; encerrando esta instância.")
        return
    token = load_token()
    if not token:
        pair()
        token = load_token()
    if not token:
        raise RuntimeError("Token do dispositivo não encontrado após o pareamento.")

    headers = {"Authorization": "Bearer " + token}
    threading.Thread(target=_heartbeat_loop, args=(headers,), daemon=True,
                     name="mi-heartbeat").start()
    threading.Thread(target=_update_loop, daemon=True,
                     name="mi-update").start()
    driver = None
    start_tray()
    set_tray_title("Iniciando")
    log.info("Agente MI iniciado em segundo plano.")
    try:
        with httpx.Client(headers=headers) as client:
            while not STOP_EVENT.is_set():
                try:
                    payload = api(client, "GET", "/api/mi-local-agent/next")
                    set_tray_title("Conectado — aguardando tarefa")
                    task = payload.get("task")
                    if not task:
                        set_tray_title("Conectado — aguardando tarefa")
                        STOP_EVENT.wait(POLL_SECONDS)
                        continue

                    tid = task["id"]
                    TASK_ACTIVE.set()
                    set_tray_title("Executando tarefa")
                    log.info("Tarefa recebida: %s", tid)
                    # Approved resume executes pending actions; orphan resume
                    # only re-observes first (call_id continues the model
                    # conversation without re-executing anything).
                    call_id = (task.get("pending_call_id") if task.get("resume_approved")
                               else task.get("resume_call_id") if task.get("resume_orphan")
                               else None)
                    safety_acks = task.get("approved_safety_checks") or []
                    try:
                        driver = BrowserDriver(task.get("domains") or [])
                        if task.get("domains"):
                            driver.page.goto("https://" + task["domains"][0], wait_until="domcontentloaded", timeout=30000)
                            driver.validate_page()
                    except Exception as exc:
                        api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                            json={"error": "Não foi possível abrir o Chrome: " + str(exc)[:900], "call_id": call_id})
                        raise

                    if task.get("mode") == "hybrid":
                        run_hybrid_task(client, driver, task, call_id)
                        continue

                    if task.get("resume_approved"):
                        approved_actions = task.get("pending_actions") or []
                        try:
                            driver.execute(approved_actions)
                            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                                json={"ok": True, "call_id": call_id, "executed": len(approved_actions)})
                        except Exception as exc:
                            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                                json={"error": str(exc)[:1000], "call_id": call_id})
                            raise

                    while not STOP_EVENT.is_set():
                        try:
                            shot = base64.b64encode(driver.screenshot()).decode("ascii")
                        except Exception as exc:
                            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                                json={"error": str(exc)[:1000], "call_id": call_id})
                            log.exception("Captura bloqueada pela política local")
                            break
                        step = api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/observe",
                                   timeout=OBSERVE_TIMEOUT,
                                   json={"screenshot_b64": shot, "mime_type": "image/png", "page_url": driver.page.url, "page_title": driver.page.title(),
                                         "call_id": call_id, "acknowledged_safety_checks": safety_acks})
                        if step.get("done"):
                            log.info("Tarefa concluída: %s", step.get("message", ""))
                            break
                        if step.get("needs_approval"):
                            log.warning("Tarefa aguardando aprovação de segurança.")
                            if TRAY_ICON:
                                TRAY_ICON.notify("A MI precisa de uma aprovação no painel do Mastermaq.", "Mastermaq MI")
                            STOP_EVENT.wait(5)
                            break
                        actions = step.get("computer_calls") or []
                        if not actions:
                            log.warning("Muse não retornou ações; encerrando tarefa.")
                            break
                        call_id = step.get("call_id")
                        try:
                            driver.execute(actions)
                            safety_acks = []
                            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                                json={"ok": True, "call_id": call_id, "executed": len(actions)})
                        except Exception as exc:
                            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                                json={"error": str(exc)[:1000], "call_id": call_id})
                            log.exception("Falha executando ação do Muse")
                            break
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 401:
                        log.error("Token do agente recusado ou revogado. É necessário novo pareamento.")
                        if TRAY_ICON:
                            TRAY_ICON.notify("Dispositivo não autorizado. Solicite novo pareamento no Mastermaq.", "Mastermaq MI")
                        break
                    log.exception("Falha HTTP na comunicação com o backend")
                    set_tray_title("Reconectando")
                    STOP_EVENT.wait(5)
                except Exception:
                    log.exception("Falha na tarefa/comunicação")
                    set_tray_title("Reconectando")
                    STOP_EVENT.wait(5)
                finally:
                    TASK_ACTIVE.clear()
                    if driver:
                        driver.close()
                        driver = None
                    if not STOP_EVENT.is_set():
                        set_tray_title("Conectado — aguardando tarefa")
    finally:
        if driver:
            driver.close()
        if TRAY_ICON:
            TRAY_ICON.stop()
        log.info("Agente MI encerrado.")

if __name__ == "__main__":
    if "--apply-update" in sys.argv:
        # Processo auxiliar de troca: sem bandeja, sem pareamento, sem lock
        # de instância única (quem sai é o agente atual).
        raise SystemExit(agent_update.run_apply_cli(sys.argv[1:])
                         if agent_update is not None else 2)
    if "--version" in sys.argv:
        print(AGENT_VERSION)
        raise SystemExit(0)
    run()
