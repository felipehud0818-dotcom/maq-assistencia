"""MI Local Agent for Windows. Outbound-only HTTPS; no browser extension."""
from __future__ import annotations

import base64
import json
import os
import re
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

AGENT_VERSION = "2.6.0"
CAPABILITIES = {
    "hybrid": True, "structured_snapshot": True, "downloads": True,
    "uploads": True, "tabs": True, "screenshot": True,
    "auto_update": agent_update is not None, "tray_diagnostics": True,
    "login_wait": True, "login_session": True, "vault_fill": True,
    "persistent_browser": True, "task_checkpoint": True,
    "whatsapp_web": True, "whatsapp_monitor": True,
    "whatsapp_open_chat": True, "action_verification": True,
}
LOGIN_WAIT_MESSAGE = (
    "Faça login na janela aberta do navegador e clique em "
    "'Já entrei, continuar' (ou aguarde a retomada automática)")
WHATSAPP_QR_MESSAGE = (
    "Escaneie o QR code do WhatsApp Web com o celular "
    "(Aparelhos conectados > Conectar um aparelho). A janela continua "
    "aberta; a MI retoma sozinha quando conectar.")
WHATSAPP_URL = "https://web.whatsapp.com/"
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
# Tray "Abrir navegador para login": the tray thread only records the
# request; the main loop opens the browser when idle (Playwright and the
# persistent profile are single-owner).
TRAY_LOGIN_REQUEST = threading.Event()
TRAY_LOGIN_URL = {"url": ""}
TRAY_CLOSE_BROWSER_REQUEST = threading.Event()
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
                          "agent_version": AGENT_VERSION,
                          "browser_session": BROWSER_SESSION.status()})
        except Exception:
            log.warning("Heartbeat falhou; tentando novamente no próximo ciclo.")
PROFILE = Path(os.path.expandvars(os.getenv("MI_AGENT_PROFILE_DIR", os.path.join(os.path.expandvars("%LOCALAPPDATA%"), "Mastermaq", "MI", "ChromeProfile"))))
KEYRING_SERVICE = "Mastermaq MI Local Agent"
KEYRING_USER = "device-token"
POLL_SECONDS = max(3, int(os.getenv("MI_AGENT_POLL_SECONDS", "5")))
WHATSAPP_POLL_SECONDS = max(
    20, int(os.getenv("MI_WHATSAPP_POLL_SECONDS", "60")))
WHATSAPP_MONITOR_ENABLED = os.getenv(
    "MI_WHATSAPP_MONITOR", "1").strip().lower() not in (
        "0", "false", "nao", "off")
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


def _tray_close_browser(icon, _item):
    """Explicit user request: the ONLY tray path that closes the browser."""
    if TASK_ACTIVE.is_set():
        icon.notify("A MI está executando uma tarefa; o navegador fica "
                    "aberto até ela terminar ou ser cancelada.",
                    "Mastermaq MI")
        return
    TRAY_CLOSE_BROWSER_REQUEST.set()
    icon.notify("Fechando o navegador da MI a seu pedido.", "Mastermaq MI")


def _tray_exit(icon, _item):
    STOP_EVENT.set()
    icon.stop()


def _tray_open_login(icon, _item):
    """Ask for a login URL and queue it for the main loop (idle only)."""
    if TASK_ACTIVE.is_set():
        icon.notify("A MI está executando uma tarefa; aguarde ela terminar "
                    "para abrir o navegador de login.", "Mastermaq MI")
        return
    url = (os.getenv("MI_LOGIN_URL") or
           str(_load_config().get("login_url") or "")).strip()
    if not url:
        try:
            import tkinter as tk
            from tkinter import simpledialog
            root = tk.Tk()
            root.withdraw()
            url = simpledialog.askstring(
                "Abrir navegador para login",
                "URL https do site (ex.: Telecontrol):\n"
                "A janela ficará aberta para você fazer login.",
                parent=root) or ""
            root.destroy()
        except Exception:
            url = ""
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname \
            or parsed.username or parsed.password:
        icon.notify("Informe uma URL https válida, ou abra o login pelo "
                    "painel da MI.", "Mastermaq MI")
        return
    TRAY_LOGIN_URL["url"] = url
    TRAY_LOGIN_REQUEST.set()
    icon.notify("Abrindo o navegador para login; a janela ficará aberta.",
                "Mastermaq MI")



def _tray_open_whatsapp(icon, _item):
    # Abre o WhatsApp Web na janela persistente (QR uma vez).
    if TASK_ACTIVE.is_set():
        icon.notify("A MI está executando uma tarefa; aguarde ela "
                    "terminar para abrir o WhatsApp Web.",
                    "Mastermaq MI")
        return
    TRAY_LOGIN_URL["url"] = WHATSAPP_URL
    TRAY_LOGIN_REQUEST.set()
    icon.notify("Abrindo o WhatsApp Web; escaneie o QR code com o "
                "celular se aparecer. A janela ficará aberta.",
                "Mastermaq MI")


def start_tray():
    global TRAY_ICON
    menu = pystray.Menu(
        pystray.MenuItem(lambda _item: f"Status: {AGENT_STATE} (v{AGENT_VERSION})",
                         _tray_status, enabled=False),
        pystray.MenuItem("Sobre consumo de IA", _tray_status),
        pystray.MenuItem("Abrir navegador para login", _tray_open_login),
        pystray.MenuItem("Abrir WhatsApp Web", _tray_open_whatsapp),
        pystray.MenuItem("Fechar navegador da MI", _tray_close_browser),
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


import re as _re
_LOGIN_SUBMIT_RE = _re.compile(r"(entrar|login|logar|acessar|sign[ -]?in)",
                               _re.IGNORECASE)


def host_of(url: str) -> str:
    return (urlparse(str(url or "")).hostname or "").lower() \
        .removeprefix("www.")


def domain_matches(host: str, stored_domain: str) -> bool:
    host = (host or "").lower().removeprefix("www.").strip(".")
    stored = (stored_domain or "").lower().removeprefix("www.").strip(".")
    return bool(host and stored and (host == stored
                                     or host.endswith("." + stored)))


def observation_has_password(observation) -> bool:
    return any((e.get("type") or "").lower() == "password"
               for e in ((observation or {}).get("elements") or [])
               if isinstance(e, dict))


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
        + '[role="checkbox"], [role="radio"], [role="listitem"], '
        + '[role="option"], [contenteditable="true"]';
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
          value: el.type === 'password' ? '' : String(el.value ?? (el.isContentEditable ? el.innerText : '') ?? '').slice(0, 200),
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
        if host_of(data.get("url") or "") == "web.whatsapp.com":
            current = self.whatsapp_current_chat()
            if current:
                data["current_chat"] = current
                data["is_group"] = bool(current.get("is_group"))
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
            elif kind == "whatsapp_open_chat":
                return self.whatsapp_open_chat(
                    str(action.get("contact") or ""),
                    str(action.get("phone") or ""))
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
            return {"ok": True, "action": kind, "url": self.page.url,
                    "verified": self._verify_action(kind, action)}
        except PermissionError as exc:
            return _hybrid_error("policy_blocked", str(exc))
        except LookupError as exc:
            return _hybrid_error("element_not_found", str(exc), retryable=True)
        except Exception as exc:
            name = type(exc).__name__
            retryable = name in ("TimeoutError", "Timeout")
            return _hybrid_error("action_failed",
                                 f"{name}: {str(exc)[:500]}", retryable=retryable)

    # -- login waiting / vault fill -----------------------------------------
    def bring_to_front(self):
        try:
            self.page.bring_to_front()
        except Exception:
            pass

    def is_closed(self) -> bool:
        try:
            if hasattr(self.page, "is_closed") and self.page.is_closed():
                return True
        except Exception:
            return True
        try:
            return not self.context.pages
        except Exception:
            return True

    @property
    def current_url(self) -> str:
        try:
            return self.page.url or ""
        except Exception:
            return ""

    def login_state(self) -> dict:
        """Lightweight local login check (never sent to the model).

        Deliberately skips domain/manual validation: during manual login
        the user may pass through an SSO domain; only the resumed
        observation is validated before anything reaches the model.
        """
        url = self.current_url
        has_password = None
        try:
            has_password = bool(self.page.evaluate(
                """() => Array.from(
                     document.querySelectorAll('input[type="password"]'))
                   .some((el) => {
                     const r = el.getBoundingClientRect();
                     const s = window.getComputedStyle(el);
                     return r.width > 0 && r.height > 0
                       && s.visibility !== 'hidden'
                       && s.display !== 'none' && !el.disabled;
                   })"""))
        except Exception:
            has_password = None
        if has_password is None:
            elements = (getattr(self, "_elements", {}) or {}).values()
            has_password = any((e.get("type") or "").lower() == "password"
                               for e in elements)
        return {"url": url, "has_password": has_password,
                "closed": self.is_closed()}


    def _verify_action(self, kind, action):
        """Conferência pós-ação (observar→agir→conferir)."""
        try:
            if kind == "type" and not action.get("submit"):
                value = self._locator(str(action["ref"])).input_value(timeout=2000)
                return {"checked": "field_value",
                        "ok": value == str(action.get("text") or "")}
            if kind in ("click", "open", "press"):
                return {"checked": "page_ready", "url": self.page.url}
        except Exception:
            return {"checked": "field_value", "ok": False}
        return {"checked": "none", "ok": True}

    def whatsapp_current_chat(self):
        """Conversa aberta pelo cabeçalho #main (nome + grupo)."""
        try:
            return self.page.evaluate(
                "() => { const h = document.querySelector('#main header');"
                " if (!h) return null;"
                " const t = h.querySelector('span[title]');"
                " const name = t ? (t.getAttribute('title') || '').trim() : '';"
                " if (!name) return null;"
                " return {name, is_group: /participantes|participants/i"
                ".test(h.innerText || '')}; }")
        except Exception:
            return None

    @staticmethod
    def _fold_name(text):
        import unicodedata as _ud
        return "".join(c for c in _ud.normalize(
            "NFKD", str(text or "").lower()) if not _ud.combining(c)).strip()

    def _whatsapp_wait_open(self, contact, phone, timeout_ms=8000):
        """Espera a conversa certa abrir; retorna current_chat ou None."""
        import difflib as _dl
        deadline = time.time() + timeout_ms / 1000
        wanted = self._fold_name(contact)
        digits = re.sub(r"\D", "", phone or "")
        while time.time() < deadline:
            current = self.whatsapp_current_chat()
            if current and current.get("name"):
                opened = self._fold_name(current["name"])
                opened_digits = re.sub(r"\D", "", current["name"])
                if wanted and (opened == wanted or wanted in opened
                               or _dl.SequenceMatcher(
                                   None, wanted, opened).ratio() >= 0.82):
                    return current
                if digits and opened_digits and \
                        digits[-8:] == opened_digits[-8:]:
                    return current
            self.page.wait_for_timeout(400)
        return None

    def whatsapp_open_chat(self, contact, phone=""):
        """Abre a conversa pelo nome/telefone e confere o cabeçalho.

        Rota 1: linha da lista (tolerante a acento/grafia). Rota 2:
        busca do WhatsApp + Enter/clique no resultado. Só retorna ok
        com a conversa certa aberta; senão erro nomeado, sem digitar.
        """
        if host_of(self.current_url) != "web.whatsapp.com":
            self.page.goto(WHATSAPP_URL, wait_until="domcontentloaded",
                           timeout=30000)
        state = self.whatsapp_state()
        if state != "connected":
            return _hybrid_error(
                "whatsapp_not_connected",
                "WhatsApp Web não está conectado nesta janela "
                f"(estado: {state}). Escaneie o QR code e tente de novo.",
                retryable=True)
        current = self._whatsapp_wait_open(contact, phone, 1200)
        if current:
            return {"ok": True, "action": "whatsapp_open_chat",
                    "current_chat": current, "verified": True}
        # Espera a lista de conversas ficar pronta.
        try:
            self.page.wait_for_selector(
                '#pane-side [role="listitem"], #pane-side [role="row"], '
                '[data-testid="cell-frame-container"]', timeout=10000)
        except Exception:
            pass
        rows = []
        try:
            rows = self.page.evaluate(
                "() => Array.from(document.querySelectorAll("
                "'#pane-side [role=\"listitem\"], #pane-side [role=\"row\"], '"
                "+ '[data-testid=\"cell-frame-container\"]'))"
                ".map((row, i) => { row.setAttribute('data-mi-wa-row', i);"
                " const t = row.querySelector('span[title]');"
                " return {index: i, name: t ? "
                "(t.getAttribute('title') || '').trim() : ''}; })"
                ".filter(r => r.name)") or []
        except Exception:
            rows = []
        import difflib as _dl
        wanted = self._fold_name(contact)
        digits = re.sub(r"\D", "", phone or "")
        scored = []
        for row in rows:
            name = self._fold_name(row.get("name"))
            score = _dl.SequenceMatcher(None, wanted, name).ratio() \
                if wanted else 0
            if wanted and (name == wanted or wanted in name):
                score = max(score, 0.95)
            row_digits = re.sub(r"\D", "", str(row.get("name") or ""))
            if digits and row_digits and digits[-8:] == row_digits[-8:]:
                score = 1.0
            if score >= 0.72:
                scored.append((score, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.04:
            names = ", ".join(str(r.get("name")) for _s, r in scored[:4])
            return _hybrid_error(
                "whatsapp_contact_ambiguous",
                f"Mais de uma conversa parecida com '{contact}': {names}. "
                "Pergunte ao usuário qual é a certa; não clique no escuro.",
                retryable=False)
        if scored:
            index = scored[0][1]["index"]
            try:
                self.page.locator(
                    f'[data-mi-wa-row="{index}"]').first.click(timeout=8000)
            except Exception:
                pass
            current = self._whatsapp_wait_open(contact, phone)
            if current:
                return {"ok": True, "action": "whatsapp_open_chat",
                        "current_chat": current, "verified": True}
        # Rota alternativa legítima: busca interna + primeiro resultado.
        try:
            search = self.page.locator(
                '#side [contenteditable="true"], '
                '[data-testid="chat-list-search"] [contenteditable="true"], '
                'div[title="Caixa de texto de pesquisa"], '
                'div[title="Search input textbox"]').first
            search.click(timeout=5000)
            self.page.keyboard.press("Control+A")
            self.page.keyboard.insert_text(contact or phone)
            self.page.wait_for_timeout(1200)
            result = self.page.locator(
                '#pane-side [role="listitem"], #pane-side [role="row"], '
                '[data-testid="cell-frame-container"]').first
            result.click(timeout=5000)
        except Exception:
            pass
        current = self._whatsapp_wait_open(contact, phone)
        if current:
            return {"ok": True, "action": "whatsapp_open_chat",
                    "current_chat": current, "verified": True}
        opened = self.whatsapp_current_chat() or {}
        return _hybrid_error(
            "whatsapp_chat_not_opened",
            f"Não consegui abrir a conversa de '{contact or phone}' "
            "no WhatsApp Web (a lista foi tentada e a busca também; "
            f"conversa aberta agora: '{opened.get('name') or 'nenhuma'}'). "
            "Nada foi digitado nem enviado. Confira se o contato "
            "existe nesta conta e tente de novo.",
            retryable=True)

    def whatsapp_state(self) -> str:
        # Estado local da sessão do WhatsApp (nunca vai ao modelo):
        # connected | awaiting_qr | expired | unknown, só pelos
        # marcadores de sessão da tela.
        if host_of(self.current_url) != "web.whatsapp.com":
            return "unknown"
        try:
            text = str(self.page.evaluate(
                "() => (document.body ? document.body.innerText : '')"
                ".slice(0, 4000)") or "")
        except Exception:
            text = ""
        import unicodedata as _ud
        folded = "".join(
            c for c in _ud.normalize("NFKD", text.lower())
            if not _ud.combining(c))
        if _re.search(r"(sessao expirada|session expired|"
                      r"voce foi desconectado|telefone desconectado|"
                      r"clique para recarregar|usar aqui|use here)",
                      folded):
            return "expired"
        if _re.search(r"(escaneie|scan|qr code|codigo qr|"
                      r"aparelhos conectados|conectar um aparelho|"
                      r"entrar com (o )?numero de telefone)", folded):
            return "awaiting_qr"
        if _re.search(r"(digite uma mensagem|type a message|"
                      r"pesquisar ou comecar uma nova conversa|"
                      r"search or start new chat)", folded):
            return "connected"
        return "unknown"

    WHATSAPP_CHATS_JS = r"""
    () => {
      const rows = Array.from(document.querySelectorAll(
        '#pane-side [role="listitem"], #pane-side [role="row"], '
        + '[data-testid="cell-frame-container"]'));
      const seen = new Set();
      const chats = [];
      for (const row of rows) {
        const titleEl = row.querySelector('span[title]');
        const name = titleEl ? (titleEl.getAttribute('title') || '').trim() : '';
        if (!name || seen.has(name)) continue;
        seen.add(name);
        let unread = 0;
        const badge = row.querySelector(
          'span[aria-label*="não lida"], span[aria-label*="nao lida"], '
          + 'span[aria-label*="unread"]');
        if (badge) {
          const m = (badge.getAttribute('aria-label') || '').match(/\d+/);
          unread = m ? parseInt(m[0], 10) : 1;
        }
        const spans = Array.from(row.querySelectorAll('span[title]'))
          .map((el) => (el.getAttribute('title') || '').trim())
          .filter((t) => t && t !== name);
        const preview = spans.length ? spans[spans.length - 1] : '';
        const isGroup = !!row.querySelector(
          '[data-icon="default-group"], [data-icon="group"]')
          || /grupo/i.test(row.getAttribute('aria-label') || '');
        chats.push({name, unread, preview, is_group: isGroup,
                    messages: []});
        if (chats.length >= 40) break;
      }
      return chats;
    }
    """

    WHATSAPP_MESSAGES_JS = r"""
    () => {
      const out = [];
      const nodes = document.querySelectorAll(
        '#main div.message-in, #main [data-id] div.message-in');
      for (const node of nodes) {
        const textEl = node.querySelector(
          'span.selectable-text, span[dir="ltr"], span[dir="auto"]');
        const text = textEl ? (textEl.innerText || '').trim() : '';
        if (!text) continue;
        const holder = node.closest('[data-id]');
        out.push({id: holder ? holder.getAttribute('data-id') : '',
                  text, from_me: false});
      }
      return out.slice(-10);
    }
    """

    def whatsapp_chats(self) -> dict:
        """Lista de conversas + mensagens novas (monitor, sem fechar).

        Só lê a aba do WhatsApp Web já aberta na sessão residente.
        Conversa não lida é aberta para ler as mensagens recebidas
        (é o atendimento automático autorizado); grupo não é aberto
        para resposta, só reportado. Nada é enviado aqui.
        """
        if host_of(self.current_url) != "web.whatsapp.com":
            return {"state": "unknown", "chats": []}
        state = self.whatsapp_state()
        if state != "connected":
            return {"state": state, "chats": []}
        try:
            chats = self.page.evaluate(self.WHATSAPP_CHATS_JS) or []
        except Exception:
            return {"state": state, "chats": []}
        for chat in chats:
            if not chat.get("unread"):
                continue
            try:
                row = self.page.locator(
                    '#pane-side [role="listitem"], '
                    '#pane-side [role="row"]').filter(
                        has_text=str(chat.get("name") or "")).first
                row.click(timeout=5000)
                self.page.wait_for_timeout(700)
                chat["messages"] = self.page.evaluate(
                    self.WHATSAPP_MESSAGES_JS) or []
                header = ""
                try:
                    header = self.page.evaluate(
                        "() => { const h = document.querySelector("
                        "'#main header'); return h ? h.innerText : ''; }")
                except Exception:
                    pass
                if header and re.search(
                        r"\b(participantes|participants)\b",
                        header, re.IGNORECASE):
                    chat["is_group"] = True
            except Exception:
                # Preview já vai no relatório; backend deduplica.
                chat["messages"] = []
        return {"state": state, "chats": chats}

    def fill_credential(self, username, password, username_ref=None,
                        password_ref=None, expected_domain=None,
                        submit_ref=None) -> dict:
        """Fill a vault credential directly in the driver.

        The secret arrives from the device-auth vault-fill endpoint after
        human approval, is typed into the approved refs only when the
        current host matches the stored domain, and is never logged or
        returned. Errors are generic (Playwright messages can echo the
        typed value).
        """
        host = (urlparse(self.current_url).hostname or "").lower() \
            .removeprefix("www.")
        if expected_domain and not domain_matches(host, expected_domain):
            raise PermissionError(
                "Domínio atual não confere com o domínio da credencial.")
        if self.allowed_domains and not any(
                domain_matches(host, d) for d in self.allowed_domains):
            raise PermissionError("Navegação fora dos domínios autorizados.")
        elements = getattr(self, "_elements", {}) or {}
        if not password_ref:
            password_ref = next(
                (ref for ref, e in elements.items()
                 if (e.get("type") or "").lower() == "password"), None)
        if not username_ref:
            for ref, element in elements.items():
                if ref == password_ref:
                    break
                if (element.get("type") or "").lower() in (
                        "text", "email", "tel", "number"):
                    username_ref = ref
                    break
        if not password_ref:
            raise LookupError("Campo de senha não encontrado na tela.")
        try:
            if username_ref:
                user_locator = self._locator(str(username_ref))
                user_locator.click(timeout=10000)
                user_locator.fill(str(username or ""), timeout=5000)
            pass_locator = self._locator(str(password_ref))
            pass_locator.click(timeout=10000)
            pass_locator.fill(str(password or ""), timeout=5000)
            if not submit_ref:
                submit_ref = next(
                    (ref for ref, e in elements.items()
                     if (e.get("type") or "").lower() == "submit"
                     or _LOGIN_SUBMIT_RE.search(e.get("name") or "")), None)
            submitted = False
            if submit_ref:
                self._locator(str(submit_ref)).click(timeout=10000)
                submitted = True
                try:
                    self.page.wait_for_load_state("domcontentloaded",
                                                  timeout=10000)
                except Exception:
                    pass
        except (PermissionError, LookupError):
            raise
        except Exception:
            raise RuntimeError(
                "Falha ao preencher a credencial no navegador.") from None
        finally:
            username = password = None
        log.info("Credencial do cofre preenchida em %s (submit=%s).",
                 host, submitted)
        return {"ok": True, "action": "vault_fill", "submitted": submitted,
                "url": self.current_url}

    def reset_task_state(self):
        self._elements = {}
        self._dialogs = []

    def set_domains(self, allowed_domains):
        self.allowed_domains = [str(x).lower().removeprefix("www.")
                                for x in (allowed_domains or [])]

    def ensure_page(self):
        """Reuse the open window/tab; only recreate a page the user closed."""
        if self.is_closed():
            raise RuntimeError("browser_closed_by_user")
        try:
            if self.page.is_closed():
                pages = [pg for pg in self.context.pages
                         if not pg.is_closed()]
                self.page = pages[0] if pages else self.context.new_page()
        except Exception:
            pages = self.context.pages
            if not pages:
                raise RuntimeError("browser_closed_by_user")
            self.page = pages[0]
        return self.page

    def close(self, reason: str = "completed"):
        if getattr(self, "_closed", False):
            return
        self._closed = True
        log.info("Fechando navegador: %s.", reason)
        try:
            self.context.close()
        except Exception:
            pass
        try:
            self.play.stop()
        except Exception:
            pass


class PersistentBrowserSession:
    """The MI browser is a resident session, never a per-task window.

    Felipe's rule (19/12/2026): "Ele nunca deve ser fechado." The driver
    is created once, reused by every task (same window, tabs and logged
    session), and only closed when the user asks explicitly (tray menu),
    closes the window manually, or the agent itself stops. Task
    completion, errors, cancellation and wait expiry NEVER close it.
    """

    def __init__(self, driver_factory=None):
        self._factory = driver_factory or BrowserDriver
        self.driver = None
        self.opened_at = None
        self.last_close_reason = ""
        self.last_task_id = None
        self._lock = threading.Lock()
        self._cached = {"open": False, "url": "",
                        "last_close_reason": "", "persistent": True}

    def _publish(self):
        # Called only from the main thread (Playwright owner); the
        # heartbeat thread reads the cached snapshot.
        driver = self.driver
        alive = driver is not None and not driver.is_closed()
        self._cached = {
            "open": bool(alive),
            "url": (driver.current_url if alive else "")[:300],
            "last_close_reason": self.last_close_reason,
            "persistent": True,
        }
        if alive and host_of(driver.current_url) == "web.whatsapp.com":
            try:
                self._cached["whatsapp"] = {
                    "state": driver.whatsapp_state()}
            except Exception:
                pass

    def ensure(self, domains=None, task_id=None):
        with self._lock:
            if self.driver is not None and not self.driver.is_closed():
                self.driver.set_domains(domains or [])
                self.driver.reset_task_state()
                self.driver.ensure_page()
                self._publish()
                self.last_task_id = task_id
                log.info("Reusando a janela aberta do navegador da MI "
                         "(tarefa %s).", task_id)
                return self.driver
            if self.driver is not None:
                # Window was open before and is gone: the user (or the OS)
                # closed it. Record it, then reopen the persistent profile.
                self.last_close_reason = "closed_by_user"
                log.warning("Janela do navegador estava fechada "
                            "(closed_by_user); reabrindo no perfil "
                            "persistente.")
                try:
                    self.driver.close(reason="closed_by_user")
                except Exception:
                    pass
                self.driver = None
            self.driver = self._factory(domains or [])
            self.opened_at = time.time()
            self.last_task_id = task_id
            self._publish()
            return self.driver

    def close_explicit(self, reason="closed_by_user_request"):
        with self._lock:
            if self.driver is not None:
                self.driver.close(reason=reason)
                self.driver = None
                self.last_close_reason = reason
                self.opened_at = None
                self._publish()

    def status(self):
        return dict(self._cached)

    def refresh_status(self):
        with self._lock:
            self._publish()
        return self.status()


BROWSER_SESSION = PersistentBrowserSession()


# --- Waiting with the browser window open ----------------------------------
# Root cause of the production bug: needs_user/needs_approval used to end
# the task loop, and the finally in run() closed the driver seconds after
# opening it, leaving no time to log in. Now the agent keeps the window
# open and visible, polls the backend control endpoint (renewing the task
# lease) and the page itself, and only closes on completion, cancellation,
# denial, expiry or error -- always recording the reason.

def _control(client, task_id, event="heartbeat", **fields):
    if not task_id:
        return {}
    try:
        return api(client, "POST",
                   f"/api/mi-local-agent/tasks/{task_id}/control",
                   timeout=30, json={"event": event, **fields})
    except Exception:
        log.warning("Controle da tarefa %s falhou (%s); tentando de novo.",
                    task_id, event)
        return {}


def report_close(client, task_id, reason):
    """Record why the browser is closing, locally and in task progress."""
    log.info("Encerrando navegador da tarefa %s: %s.", task_id, reason)
    if task_id:
        _control(client, task_id, "closed", reason=reason)


def wait_for_user(client, driver, task_id, *, wait_seconds=600,
                  reason="login", initial_url="",
                  initial_has_password=None, auto_resume=True,
                  poll_seconds=2.0, sleep=None, clock=None,
                  stop_event=None):
    """Keep the window open until login/approval resolves or expires.

    Returns {"outcome": resumed_auto|continue|approved|vault_fill|denied|
    cancelled|expired|closed_by_user|stopped, "control": {...}}.
    Activity (URL change) renews the deadline, capped at 4x the wait so a
    forgotten window still closes eventually with a recorded reason.
    """
    sleep = sleep or (lambda seconds: STOP_EVENT.wait(seconds))
    clock = clock or time.monotonic
    stop_event = stop_event or STOP_EVENT
    wait_seconds = max(1, int(wait_seconds or 600))
    started = clock()
    deadline = started + wait_seconds
    hard_deadline = started + wait_seconds * 4
    driver.bring_to_front()
    set_tray_title("Aguardando login/aprovação — janela aberta")
    _notify(WHATSAPP_QR_MESSAGE if reason == "whatsapp_qr"
            else LOGIN_WAIT_MESSAGE if reason in (
                "login", "mfa_captcha", "login_session")
            else "A MI precisa de uma aprovação no painel do Mastermaq; "
                 "a janela do navegador continua aberta.")
    log.info("Aguardando %s com a janela aberta por até %ss (tarefa %s).",
             reason, wait_seconds, task_id)
    last_url = initial_url or driver.current_url
    had_password = initial_has_password
    clear_polls = 0
    while not stop_event.is_set():
        if driver.is_closed():
            log.info("Janela fechada pelo usuário durante a espera (%s).",
                     reason)
            if task_id and reason != "login_session":
                _control(client, task_id, "closed",
                         reason="closed_by_user")
            return {"outcome": "closed_by_user", "control": {}}
        state = {}
        try:
            state = driver.login_state()
        except Exception:
            state = {}
        url = state.get("url") or driver.current_url
        has_password = state.get("has_password")
        if had_password is None and has_password:
            had_password = True
        if url and last_url and url != last_url:
            # Activity: the human is progressing (SSO steps, MFA...).
            deadline = min(hard_deadline, clock() + wait_seconds)
            log.info("Atividade na janela (URL mudou); espera renovada.")
            clear_polls = 0
        last_url = url or last_url
        wa_state = ""
        if reason == "whatsapp_qr":
            try:
                wa_state = driver.whatsapp_state()
            except Exception:
                wa_state = ""
        control = _control(client, task_id, "waiting", url=url,
                           reason=reason,
                           whatsapp_state=wa_state) if task_id else {}
        if reason == "whatsapp_qr" and wa_state == "connected":
            clear_polls += 1
            if clear_polls >= 2:
                log.info("WhatsApp Web conectado; retomando a tarefa.")
                if task_id:
                    _control(client, task_id, "login_done", url=url,
                             whatsapp_state="connected")
                return {"outcome": "resumed_auto", "control": control}
        elif reason == "whatsapp_qr":
            clear_polls = 0
        action = control.get("action")
        if control.get("cancelled") or action == "cancel":
            _notify("Tarefa cancelada; a janela continua aberta da MI.")
            return {"outcome": "cancelled", "control": control}
        if action == "denied":
            _notify("Aprovação negada; a janela continua aberta da MI sem "
                    "executar essa etapa.")
            return {"outcome": "denied", "control": control}
        if action == "vault_fill":
            return {"outcome": "vault_fill", "control": control}
        if action == "resume_approved":
            return {"outcome": "approved", "control": control}
        if action == "continue":
            return {"outcome": "continue", "control": control}
        if action == "wait_user" and reason == "approval":
            # Vault use was denied: fall back to manual login in the same
            # window with a fresh wait instead of closing.
            reason = "login"
            auto_resume = True
            deadline = min(hard_deadline, clock() + wait_seconds)
            _notify(LOGIN_WAIT_MESSAGE)
            log.info("Cofre negado; aguardando login manual na mesma janela.")
        if auto_resume and reason == "account_switch" \
                and has_password is True:
            clear_polls += 1
            if clear_polls >= 2:
                log.info("Tela de login após logout detectada; retomando "
                         "para entrar com a conta pedida.")
                if task_id:
                    _control(client, task_id, "login_done", url=url)
                return {"outcome": "resumed_auto", "control": control}
        elif reason == "account_switch":
            clear_polls = 0
        elif auto_resume and reason in ("login", "mfa_captcha", "ask_user",
                                        "loop_detected",
                                        "credential_choice"):
            left_login = bool(had_password) and has_password is False \
                and url and url != "about:blank"
            moved_on = reason in ("login", "mfa_captcha", "ask_user") \
                and has_password is False and initial_url \
                and url and url != initial_url
            if left_login or moved_on:
                clear_polls += 1
                if clear_polls >= 2:
                    log.info("Saída da tela de login detectada; retomando.")
                    if task_id:
                        _control(client, task_id, "login_done", url=url)
                    return {"outcome": "resumed_auto", "control": control}
            else:
                clear_polls = 0
        if clock() >= deadline:
            log.warning("Espera de %s expirou após %ss; avisando o backend "
                        "e a janela continua aberta.", reason,
                        int(clock() - started))
            if task_id:
                _control(client, task_id, "expired", reason=reason, url=url)
            _notify("Tempo de espera esgotado; a tarefa pausou, mas a janela "
                    "continua aberta. Clique em 'Continuar de onde "
                    "parou' no painel.")
            return {"outcome": "expired", "control": control}
        sleep(poll_seconds)
    return {"outcome": "stopped", "control": {}}


def do_vault_fill(client, driver, task_id, vault_info):
    """Fetch the approved secret (device-auth) and fill it in the driver.

    Returns a structured action_result without any secret. Domain is
    re-checked here and in the driver before anything is typed.
    """
    vault_info = vault_info or {}
    stored = vault_info.get("domain") or ""
    host = host_of(driver.current_url)
    if not domain_matches(host, stored):
        log.warning("Preenchimento do cofre recusado: host %s fora do "
                    "domínio salvo %s.", host, stored)
        _control(client, task_id, "vault_fill_failed", reason="domain")
        return _hybrid_error(
            "vault_domain_mismatch",
            "Domínio atual não confere com o domínio da credencial; "
            "login manual na janela aberta.")
    # Make sure refs from the approved observation are the live ones.
    try:
        driver.snapshot()
    except Exception:
        pass
    try:
        secret = api(client, "POST",
                     f"/api/mi-local-agent/tasks/{task_id}/vault-fill",
                     timeout=30,
                     json={"url": driver.current_url,
                           "credential_id": vault_info.get("credential_id"),
                           "username_ref": vault_info.get("username_ref"),
                           "password_ref": vault_info.get("password_ref")})
        if vault_info.get("credential_id") and secret.get("credential_id") \
                and str(secret["credential_id"]) != \
                str(vault_info["credential_id"]):
            log.warning("Backend liberou credencial diferente da aprovada; "
                        "não preenchendo.")
            _control(client, task_id, "vault_fill_failed",
                     reason="credential_mismatch")
            return _hybrid_error(
                "vault_credential_mismatch",
                "Credencial diferente da aprovada; login manual na janela "
                "aberta.")
    except Exception:
        log.warning("Backend não liberou a credencial do cofre; login "
                    "manual na janela aberta.")
        return _hybrid_error(
            "vault_unavailable",
            "Credencial indisponível; login manual na janela aberta.")
    try:
        if not domain_matches(host_of(driver.current_url),
                              secret.get("domain") or stored):
            _control(client, task_id, "vault_fill_failed", reason="domain")
            return _hybrid_error(
                "vault_domain_mismatch",
                "Domínio mudou antes do preenchimento; login manual.")
        result = driver.fill_credential(
            secret.get("username"), secret.get("password"),
            username_ref=secret.get("username_ref")
            or vault_info.get("username_ref"),
            password_ref=secret.get("password_ref")
            or vault_info.get("password_ref"),
            expected_domain=secret.get("domain") or stored,
            submit_ref=secret.get("submit_ref")
            or vault_info.get("submit_ref"))
        _control(client, task_id, "vault_filled",
                 credential_id=vault_info.get("credential_id")
                 or secret.get("credential_id"),
                 label=vault_info.get("label") or secret.get("label"),
                 url=driver.current_url)
        return result
    except Exception as exc:
        log.warning("Falha ao preencher credencial do cofre (%s); login "
                    "manual na janela aberta.", type(exc).__name__)
        _control(client, task_id, "vault_fill_failed", reason="fill")
        return _hybrid_error(
            "vault_fill_failed",
            "Falha ao preencher com o cofre; login manual na janela aberta.")
    finally:
        secret = None



def fetch_task_attachment(client, task_id, action):
    """Baixa o artefato aprovado do backend p/ a pasta de uploads.

    Só quando a ação de upload traz artifact_id (ex.: anexo do envio
    no WhatsApp, já aprovado no cartão). Retorna ação pronta ou erro.
    """
    artifact_id = str(action.get("artifact_id") or "")
    if not artifact_id:
        return action, None
    try:
        response = client.get(
            f"/api/mi-local-agent/tasks/{task_id}/attachment",
            timeout=60)
        response.raise_for_status()
        name = Path(response.headers.get("x-mi-file-name")
                    or action.get("file_name") or "anexo").name
        upload_dir = LOG_DIR / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        target = upload_dir / name
        target.write_bytes(response.content)
        if target.stat().st_size > 10 * 1024 * 1024:
            target.unlink(missing_ok=True)
            return action, _hybrid_error(
                "upload_too_large", "Arquivo excede 10 MiB.")
        log.info("Anexo aprovado baixado para upload: %s.", name)
        return {**action, "file_name": name}, None
    except Exception as exc:
        log.warning("Falha ao baixar anexo aprovado (%s).",
                    type(exc).__name__)
        return action, _hybrid_error(
            "attachment_unavailable",
            "Não foi possível baixar o anexo aprovado do servidor.",
            retryable=True)


def run_hybrid_task(client, driver: BrowserDriver, task: dict, call_id):
    """Structured loop: snapshot -> backend/model -> action -> snapshot.

    Returns the browser close reason. Login/MFA (waiting_user) and safety
    approval keep the SAME window open and resume in it; the driver is
    only closed by the caller after this returns.
    """
    tid = task["id"]
    action_result = None
    screenshot_b64 = None
    if task.get("vault_fill_approved") and task.get("vault_pending"):
        # Approved while this agent was reconnecting: fill once, then let
        # the normal observation loop judge the result.
        action_result = do_vault_fill(client, driver, tid,
                                      task["vault_pending"])
    elif task.get("resume_approved") and task.get("pending_hybrid_action"):
        # The administrator approved this exact action; execute it once,
        # then report through the normal observation channel.
        pending = task["pending_hybrid_action"]
        if pending.get("action") == "upload":
            pending, fetch_error = fetch_task_attachment(client, tid,
                                                         pending)
            action_result = fetch_error or driver.execute_hybrid(pending)
        else:
            action_result = driver.execute_hybrid(pending)
        screenshot_b64 = action_result.pop("screenshot_b64", None)
    while not STOP_EVENT.is_set():
        try:
            observation = driver.snapshot()
        except Exception as exc:
            if driver.is_closed():
                report_close(client, tid, "closed_by_user")
                return "closed_by_user"
            if isinstance(exc, PermissionError) \
                    and "manual" not in str(exc).lower():
                # Login/SSO redirect outside the authorized domains: keep
                # the window open for manual login; the resumed snapshot
                # is validated again before anything reaches the model.
                log.warning("Página fora dos domínios durante login; "
                            "aguardando com a janela aberta.")
                _control(client, tid, "waiting_user", reason="login",
                         url=driver.current_url)
                wait = wait_for_user(
                    client, driver, tid, wait_seconds=600, reason="login",
                    initial_url=driver.current_url)
                if wait["outcome"] in ("continue", "resumed_auto"):
                    continue
                return {"expired": "expired", "cancelled": "cancelled",
                        "closed_by_user": "closed_by_user"}.get(
                            wait["outcome"], "policy_blocked")
            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                json={"error": str(exc)[:1000], "call_id": call_id})
            log.exception("Snapshot bloqueado pela política local")
            return "policy_blocked" if isinstance(exc, PermissionError) \
                else "error"
        step = api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/observe-hybrid",
                   timeout=OBSERVE_TIMEOUT,
                   json={"observation": observation,
                         "action_result": action_result,
                         "call_id": call_id,
                         "screenshot_b64": screenshot_b64})
        action_result = None
        screenshot_b64 = None
        if step.get("cancelled"):
            return "cancelled"
        if step.get("needs_approval") or step.get("waiting_approval"):
            wait = wait_for_user(
                client, driver, tid,
                wait_seconds=step.get("wait_seconds") or 600,
                reason="approval", initial_url=observation.get("url"),
                initial_has_password=observation_has_password(observation),
                auto_resume=False)
            outcome, control = wait["outcome"], wait["control"]
            if outcome == "vault_fill":
                call_id = control.get("call_id") or step.get("call_id") \
                    or call_id
                action_result = do_vault_fill(client, driver, tid,
                                              control.get("vault") or {})
                continue
            if outcome == "approved":
                hybrid_action = control.get("hybrid_action")
                call_id = control.get("call_id") or step.get("call_id") \
                    or call_id
                if hybrid_action:
                    if hybrid_action.get("action") == "upload":
                        hybrid_action, fetch_error = \
                            fetch_task_attachment(client, tid,
                                                  hybrid_action)
                        action_result = fetch_error or \
                            driver.execute_hybrid(hybrid_action)
                    else:
                        action_result = driver.execute_hybrid(
                            hybrid_action)
                    screenshot_b64 = action_result.pop("screenshot_b64", None)
                continue
            if outcome in ("continue", "resumed_auto"):
                call_id = step.get("call_id") or call_id
                continue
            return {"denied": "denied", "expired": "expired",
                    "cancelled": "cancelled",
                    "closed_by_user": "closed_by_user"}.get(outcome, "error")
        if step.get("waiting_user") or step.get("needs_user"):
            # Legacy backends answered done+needs_user; still keep the
            # window open and resume instead of closing it.
            if step.get("message"):
                _notify(str(step["message"])[:220])
            wait = wait_for_user(
                client, driver, tid,
                wait_seconds=step.get("wait_seconds") or 600,
                reason=step.get("reason") or "login",
                initial_url=observation.get("url"),
                initial_has_password=observation_has_password(observation))
            outcome, control = wait["outcome"], wait["control"]
            if outcome == "vault_fill":
                call_id = control.get("call_id") or step.get("call_id") \
                    or call_id
                action_result = do_vault_fill(client, driver, tid,
                                              control.get("vault") or {})
                continue
            if outcome == "approved":
                hybrid_action = control.get("hybrid_action")
                if hybrid_action:
                    action_result = driver.execute_hybrid(hybrid_action)
                    screenshot_b64 = action_result.pop("screenshot_b64", None)
                call_id = control.get("call_id") or step.get("call_id") \
                    or call_id
                continue
            if outcome in ("continue", "resumed_auto"):
                call_id = step.get("call_id") or call_id
                action_result = {
                    "ok": True, "action": "user_intervention",
                    "resumed": outcome,
                    "message": "Usuário concluiu login/intervenção na "
                               "janela aberta; verifique a página atual."}
                continue
            return {"denied": "denied", "expired": "expired",
                    "cancelled": "cancelled",
                    "closed_by_user": "closed_by_user"}.get(outcome, "error")
        if step.get("done"):
            log.info("Tarefa híbrida encerrada: %s", step.get("message", ""))
            return "error" if step.get("status") == "error" else "completed"
        action = step.get("action")
        if not action:
            if step.get("duplicate"):
                STOP_EVENT.wait(2)
                continue
            log.warning("Backend não retornou ação híbrida; encerrando tarefa.")
            return "error"
        call_id = step.get("call_id") or action.get("call_id")
        if action.get("action") == "upload":
            action, fetch_error = fetch_task_attachment(client, tid,
                                                        action)
            action_result = fetch_error or driver.execute_hybrid(action)
        else:
            action_result = driver.execute_hybrid(action)
        screenshot_b64 = action_result.pop("screenshot_b64", None)
    return "agent_stopped"


def run_visual_task(client, driver: BrowserDriver, task: dict, call_id,
                    safety_acks):
    """Visual Computer Use loop; approval/login keep the window open."""
    tid = task["id"]
    if task.get("resume_approved"):
        approved_actions = task.get("pending_actions") or []
        try:
            driver.execute(approved_actions)
            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                json={"ok": True, "call_id": call_id,
                      "executed": len(approved_actions)})
            safety_acks = task.get("approved_safety_checks") or safety_acks
        except Exception as exc:
            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                json={"error": str(exc)[:1000], "call_id": call_id})
            log.exception("Falha executando ação aprovada")
            return "error"
    while not STOP_EVENT.is_set():
        try:
            shot = base64.b64encode(driver.screenshot()).decode("ascii")
        except Exception as exc:
            if driver.is_closed():
                report_close(client, tid, "closed_by_user")
                return "closed_by_user"
            if isinstance(exc, PermissionError) \
                    and "manual" not in str(exc).lower():
                log.warning("Página fora dos domínios durante login; "
                            "aguardando com a janela aberta.")
                _control(client, tid, "waiting_user", reason="login",
                         url=driver.current_url)
                wait = wait_for_user(
                    client, driver, tid, wait_seconds=600, reason="login",
                    initial_url=driver.current_url)
                if wait["outcome"] in ("continue", "resumed_auto"):
                    call_id = None
                    continue
                return {"expired": "expired", "cancelled": "cancelled",
                        "closed_by_user": "closed_by_user"}.get(
                            wait["outcome"], "policy_blocked")
            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                json={"error": str(exc)[:1000], "call_id": call_id})
            log.exception("Captura bloqueada pela política local")
            return "policy_blocked" if isinstance(exc, PermissionError) \
                else "error"
        step = api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/observe",
                   timeout=OBSERVE_TIMEOUT,
                   json={"screenshot_b64": shot, "mime_type": "image/png",
                         "page_url": driver.page.url,
                         "page_title": driver.page.title(),
                         "call_id": call_id,
                         "acknowledged_safety_checks": safety_acks})
        if step.get("cancelled"):
            return "cancelled"
        if step.get("needs_approval") or step.get("waiting_approval"):
            wait = wait_for_user(
                client, driver, tid,
                wait_seconds=step.get("wait_seconds") or 600,
                reason="approval", initial_url=driver.current_url,
                auto_resume=False)
            outcome, control = wait["outcome"], wait["control"]
            if outcome == "approved":
                actions = control.get("actions") or []
                call_id = control.get("call_id") or step.get("call_id") \
                    or call_id
                safety_acks = control.get("approved_safety_checks") or []
                try:
                    driver.execute(actions)
                    api(client, "POST",
                        f"/api/mi-local-agent/tasks/{tid}/result",
                        json={"ok": True, "call_id": call_id,
                              "executed": len(actions)})
                except Exception as exc:
                    api(client, "POST",
                        f"/api/mi-local-agent/tasks/{tid}/result",
                        json={"error": str(exc)[:1000], "call_id": call_id})
                    log.exception("Falha executando ação aprovada")
                    return "error"
                continue
            return {"denied": "denied", "expired": "expired",
                    "cancelled": "cancelled",
                    "closed_by_user": "closed_by_user"}.get(outcome, "error")
        if step.get("waiting_user") or step.get("needs_user"):
            wait = wait_for_user(
                client, driver, tid,
                wait_seconds=step.get("wait_seconds") or 600,
                reason="login", initial_url=driver.current_url)
            outcome = wait["outcome"]
            if outcome in ("continue", "resumed_auto"):
                # Backend restarted the visual conversation; fresh shot.
                call_id = None
                safety_acks = []
                continue
            return {"denied": "denied", "expired": "expired",
                    "cancelled": "cancelled",
                    "closed_by_user": "closed_by_user"}.get(outcome, "error")
        if step.get("retry_observe"):
            # Incomplete do modelo: backend continua do checkpoint na
            # mesma janela; só reobserva, sem fechar nem relogar.
            call_id = None
            safety_acks = []
            continue
        if step.get("done"):
            log.info("Tarefa concluída: %s", step.get("message", ""))
            return "error" if step.get("status") == "error" else "completed"
        actions = step.get("computer_calls") or []
        if not actions:
            log.warning("Muse não retornou ações; encerrando tarefa.")
            return "error"
        call_id = step.get("call_id")
        try:
            driver.execute(actions)
            safety_acks = []
            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                json={"ok": True, "call_id": call_id,
                      "executed": len(actions)})
        except Exception as exc:
            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                json={"error": str(exc)[:1000], "call_id": call_id})
            log.exception("Falha executando ação do Muse")
            return "error"
    return "agent_stopped"


def run_login_session(client, driver: BrowserDriver, task: dict):
    """Manual login window: no model, stays open until done/closed/timeout."""
    tid = task.get("id")
    url = task.get("url") or ""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname \
            or parsed.username or parsed.password:
        log.warning("Sessão de login com URL inválida recusada.")
        if tid:
            _control(client, tid, "expired", reason="invalid_url")
        return "error"
    driver.page.goto(url, wait_until="domcontentloaded", timeout=30000)
    driver.bring_to_front()
    set_tray_title("Login manual — janela aberta")
    _notify("Faça login na janela aberta do navegador. Ela ficará aberta "
            "até você concluir e clicar em 'Já entrei, continuar' no "
            "painel. Ela não fecha sozinha.")
    if tid:
        _control(client, tid, "waiting", url=driver.current_url,
                 reason="login_session")
    wait = wait_for_user(
        client, driver, tid,
        wait_seconds=task.get("wait_seconds") or 1800,
        reason="login_session", initial_url=driver.current_url,
        auto_resume=False)
    outcome = wait["outcome"]
    if outcome == "continue":
        return "completed"
    if outcome == "closed_by_user":
        if tid:
            _control(client, tid, "closed", reason="closed_by_user")
        return "closed_by_user"
    return {"expired": "expired", "cancelled": "cancelled"}.get(
        outcome, "error")


_WHATSAPP_LAST_POLL = {"at": 0.0}
_WHATSAPP_MARKER = LOG_DIR / "whatsapp-monitor.json"


def _whatsapp_marker_connected() -> bool:
    try:
        data = json.loads(_WHATSAPP_MARKER.read_text(encoding="utf-8"))
        return bool(data.get("connected_once"))
    except Exception:
        return False


def whatsapp_monitor_poll(client) -> bool:
    """Lê o WhatsApp Web na sessão residente e reporta ao backend.

    Sem fechar janela e sem roubar a aba atual: usa a aba do WhatsApp
    se existir; se o navegador já está aberto, abre o WhatsApp numa
    aba nova e volta para a anterior. Se o navegador está fechado, só
    reabre depois que a sessão já conectou uma vez (marcador local) —
    o primeiro QR é sempre a pedido do usuário (painel/bandeja).
    """
    if not WHATSAPP_MONITOR_ENABLED:
        return False
    now = time.time()
    if now - _WHATSAPP_LAST_POLL["at"] < WHATSAPP_POLL_SECONDS:
        return False
    _WHATSAPP_LAST_POLL["at"] = now
    driver = BROWSER_SESSION.driver
    browser_open = driver is not None and not driver.is_closed()
    if not browser_open and not _whatsapp_marker_connected():
        return False
    previous_page = None
    try:
        driver = BROWSER_SESSION.ensure(["web.whatsapp.com"])
        pages = [pg for pg in driver.context.pages
                 if not pg.is_closed()]
        wa_page = next((pg for pg in pages
                        if host_of(pg.url or "") == "web.whatsapp.com"),
                       None)
        if wa_page is None:
            previous_page = driver.page
            wa_page = driver.context.new_page()
            wa_page.goto(WHATSAPP_URL, wait_until="domcontentloaded",
                         timeout=30000)
            wa_page.wait_for_timeout(2500)
        driver.page = wa_page
        report = driver.whatsapp_chats()
        if report.get("state") == "connected":
            try:
                _WHATSAPP_MARKER.write_text(
                    json.dumps({"connected_once": True}),
                    encoding="utf-8")
            except Exception:
                pass
        api(client, "POST", "/api/mi-local-agent/whatsapp/chats",
            timeout=30, json=report)
        log.info("Monitor WhatsApp: estado=%s conversas=%d",
                 report.get("state"), len(report.get("chats") or []))
        return True
    except Exception:
        log.warning("Monitor WhatsApp falhou; tenta no próximo ciclo.",
                    exc_info=True)
        return False
    finally:
        # Volta para a aba que o usuário estava usando; a aba do
        # WhatsApp continua aberta na sessão residente.
        try:
            if previous_page is not None and not previous_page.is_closed():
                previous_page.bring_to_front()
                if BROWSER_SESSION.driver is not None:
                    BROWSER_SESSION.driver.page = previous_page
            if BROWSER_SESSION.driver is not None:
                BROWSER_SESSION.driver.set_domains([])
                BROWSER_SESSION.refresh_status()
        except Exception:
            pass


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
                close_reason = "completed"
                current_tid = None
                try:
                    if TRAY_CLOSE_BROWSER_REQUEST.is_set():
                        TRAY_CLOSE_BROWSER_REQUEST.clear()
                        BROWSER_SESSION.close_explicit()
                        driver = None
                        continue
                    if TRAY_LOGIN_REQUEST.is_set():
                        TRAY_LOGIN_REQUEST.clear()
                        url = TRAY_LOGIN_URL.get("url") or ""
                        TASK_ACTIVE.set()
                        driver = BROWSER_SESSION.ensure([host_of(url)])
                        close_reason = run_login_session(client, driver, {
                            "id": None, "url": url,
                            "wait_seconds": max(60, int(os.getenv(
                                "MI_LOGIN_SESSION_SECONDS", "1800")))})
                        continue
                    payload = api(client, "GET", "/api/mi-local-agent/next")
                    set_tray_title("Conectado — aguardando tarefa")
                    task = payload.get("task")
                    if not task:
                        # Ocioso: monitor do WhatsApp Web na sessão
                        # residente (sem fechar janela).
                        TASK_ACTIVE.set()
                        try:
                            whatsapp_monitor_poll(client)
                        finally:
                            TASK_ACTIVE.clear()
                        STOP_EVENT.wait(POLL_SECONDS)
                        continue

                    tid = current_tid = task["id"]
                    TASK_ACTIVE.set()
                    set_tray_title("Executando tarefa")
                    log.info("Tarefa recebida: %s (kind=%s)", tid,
                             task.get("kind") or "browser")
                    # Approved resume executes pending actions; orphan /
                    # waiting resume only re-observes first (call_id
                    # continues the model conversation without
                    # re-executing anything).
                    call_id = (task.get("pending_call_id")
                               if task.get("resume_approved")
                               else task.get("resume_call_id")
                               if task.get("resume_orphan")
                               or task.get("resume_waiting")
                               else None)
                    safety_acks = task.get("approved_safety_checks") or []
                    try:
                        # Persistent session: reuse the open window, tabs
                        # and logged session. Never recreate per task.
                        driver = BROWSER_SESSION.ensure(
                            task.get("domains") or [], task_id=tid)
                        if task.get("kind") != "login_session":
                            current = driver.current_url or ""
                            already_there = bool(current) and \
                                current != "about:blank" and any(
                                    domain_matches(host_of(current), d)
                                    for d in task.get("domains") or [])
                            if already_there:
                                # Same site already open (possibly logged
                                # in, possibly mid-task): do NOT navigate
                                # away or restart; observe this page.
                                log.info("Página já aberta em %s; "
                                         "continuando sem navegar.",
                                         host_of(current))
                                driver.bring_to_front()
                            else:
                                start_url = ""
                                pending = task.get("vault_pending") or {}
                                last = task.get("last_observation") or {}
                                checkpoint = task.get("checkpoint") or {}
                                for candidate in (pending.get("url"),
                                                  checkpoint.get("last_url"),
                                                  last.get("url")):
                                    if candidate and any(
                                            domain_matches(host_of(candidate), d)
                                            for d in task.get("domains") or []):
                                        start_url = candidate
                                        break
                                if not start_url and task.get("domains"):
                                    start_url = "https://" + task["domains"][0]
                                if start_url:
                                    driver.page.goto(
                                        start_url,
                                        wait_until="domcontentloaded",
                                        timeout=30000)
                                    # No validate_page here: a login/SSO
                                    # redirect is handled by the waiting
                                    # logic in the task loop, keeping the
                                    # window open instead of closing it.
                    except Exception as exc:
                        close_reason = "error"
                        api(client, "POST",
                            f"/api/mi-local-agent/tasks/{tid}/result",
                            json={"error": "Não foi possível abrir o Chrome: "
                                           + str(exc)[:900],
                                  "call_id": call_id})
                        raise

                    if task.get("kind") == "login_session":
                        close_reason = run_login_session(client, driver, task)
                    elif task.get("mode") == "hybrid":
                        close_reason = run_hybrid_task(
                            client, driver, task, call_id)
                    else:
                        close_reason = run_visual_task(
                            client, driver, task, call_id, safety_acks)
                except httpx.HTTPStatusError as exc:
                    close_reason = "error"
                    if exc.response.status_code == 401:
                        log.error("Token do agente recusado ou revogado. É necessário novo pareamento.")
                        if TRAY_ICON:
                            TRAY_ICON.notify("Dispositivo não autorizado. Solicite novo pareamento no Mastermaq.", "Mastermaq MI")
                        break
                    log.exception("Falha HTTP na comunicação com o backend")
                    set_tray_title("Reconectando")
                    STOP_EVENT.wait(5)
                except Exception:
                    close_reason = "error"
                    log.exception("Falha na tarefa/comunicação")
                    set_tray_title("Reconectando")
                    STOP_EVENT.wait(5)
                finally:
                    TASK_ACTIVE.clear()
                    # NEVER close the browser at task end: completion,
                    # error, cancellation, denial and wait expiry only
                    # detach the task. The window/session stay open for
                    # the next task or manual use. Only the user (tray
                    # menu / closing the window) or agent shutdown closes.
                    if driver is not None:
                        try:
                            driver.set_domains([])
                            driver.reset_task_state()
                        except Exception:
                            pass
                        state = BROWSER_SESSION.refresh_status()
                        if current_tid:
                            try:
                                _control(client, current_tid, "released",
                                         reason=close_reason,
                                         url=state.get("url") or "",
                                         browser_session=state)
                            except Exception:
                                pass
                        log.info("Tarefa encerrada (%s); navegador continua "
                                 "aberto.", close_reason)
                    if not STOP_EVENT.is_set():
                        set_tray_title("Conectado — aguardando tarefa")
    finally:
        BROWSER_SESSION.close_explicit(reason="agent_stopped")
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
