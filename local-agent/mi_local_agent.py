"""MI Local Agent for Windows. Outbound-only HTTPS; no browser extension."""
from __future__ import annotations

import base64
import os
import time
import logging
from pathlib import Path
from urllib.parse import urlparse
import keyring

import httpx
from playwright.sync_api import sync_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("mi-local-agent")

BASE = os.getenv("MI_BACKEND_URL", "https://mastermaq-system.online").rstrip("/")
PROFILE = Path(os.path.expandvars(os.getenv("MI_AGENT_PROFILE_DIR", os.path.join(os.path.expandvars("%LOCALAPPDATA%"), "Mastermaq", "MI", "ChromeProfile"))))
KEYRING_SERVICE = "Mastermaq MI Local Agent"
KEYRING_USER = "device-token"
POLL_SECONDS = max(2, int(os.getenv("MI_AGENT_POLL_SECONDS", "3")))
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
    code = input("Código de pareamento exibido na MI: ").strip()
    name = input("Nome deste computador [MI Windows]: ").strip() or "MI Windows"
    with httpx.Client() as client:
        data = api(client, "POST", "/api/mi-local-agent/pair",
                   json={"code": code, "device_name": name})
    save_token(data["token"])
    print("Computador pareado. Guarde o token local com segurança.")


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
    headers = {"Authorization": "Bearer " + token}
    driver = None
    log.info("MI Local Agent conectado. Chrome local aberto; Ctrl+C para encerrar.")
    try:
        with httpx.Client(headers=headers) as client:
            while True:
                try:
                    payload = api(client, "GET", "/api/mi-local-agent/next")
                    task = payload.get("task")
                    if not task:
                        time.sleep(POLL_SECONDS)
                        continue
                    tid = task["id"]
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
                    while True:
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
                            log.warning("Tarefa pausada: Muse sinalizou verificação de segurança. Aprove no painel MI.")
                            time.sleep(5)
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
                except Exception as exc:
                    log.exception("Falha na tarefa/comunicação: %s", exc)
                    time.sleep(5)
                finally:
                    if driver:
                        driver.close()
                        driver = None
    except KeyboardInterrupt:
        log.info("Agente encerrado pelo operador.")
    finally:
        if driver:
            driver.close()


if __name__ == "__main__":
    run()
