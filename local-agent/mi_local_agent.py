"""MI Local Agent for Windows. Outbound-only HTTPS; no browser extension."""
from __future__ import annotations

import base64
import os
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

LOG_DIR = Path(os.path.expandvars(os.path.join("%LOCALAPPDATA%", "Mastermaq", "MI")))
LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=str(LOG_DIR / "agent.log"), level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("mi-local-agent")
STOP_EVENT = threading.Event()
TRAY_ICON = None

BASE = os.getenv("MI_BACKEND_URL", "https://mastermaq-system.online").rstrip("/")
PROFILE = Path(os.path.expandvars(os.getenv("MI_AGENT_PROFILE_DIR", os.path.join(os.path.expandvars("%LOCALAPPDATA%"), "Mastermaq", "MI", "ChromeProfile"))))
KEYRING_SERVICE = "Mastermaq MI Local Agent"
KEYRING_USER = "device-token"
POLL_SECONDS = max(3, int(os.getenv("MI_AGENT_POLL_SECONDS", "5")))
VIEWPORT = {"width": 1365, "height": 900}


def load_token() -> str:
    return keyring.get_password(KEYRING_SERVICE, KEYRING_USER) or ""


def save_token(token: str):
    keyring.set_password(KEYRING_SERVICE, KEYRING_USER, token)


def api(client: httpx.Client, method: str, path: str, **kwargs):
    response = client.request(method, BASE + path, timeout=60, **kwargs)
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
                       json={"code": code.strip(), "device_name": name[:80]})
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


def _tray_status(icon, _item):
    icon.notify("O agente está ativo. Ele só chama o Meta Muse quando recebe uma tarefa.", "Mastermaq MI")


def _tray_exit(icon, _item):
    STOP_EVENT.set()
    icon.stop()


def start_tray():
    global TRAY_ICON
    menu = pystray.Menu(
        pystray.MenuItem("Status: agente ativo", _tray_status, enabled=False),
        pystray.MenuItem("Sobre consumo de IA", _tray_status),
        pystray.MenuItem("Encerrar agente", _tray_exit),
    )
    TRAY_ICON = pystray.Icon("MastermaqMI", _tray_image(), "Mastermaq MI — Conectando", menu)
    TRAY_ICON.run_detached()


def set_tray_title(value):
    if TRAY_ICON:
        try:
            TRAY_ICON.title = "Mastermaq MI — " + value
        except Exception:
            pass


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

    def close(self):
        self.context.close()
        self.play.stop()


def run():
    token = load_token()
    if not token:
        pair()
        token = load_token()
    if not token:
        raise RuntimeError("Token do dispositivo não encontrado após o pareamento.")

    headers = {"Authorization": "Bearer " + token}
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
                    set_tray_title("Executando tarefa")
                    log.info("Tarefa recebida: %s", tid)
                    call_id = task.get("pending_call_id") if task.get("resume_approved") else None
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
    run()
