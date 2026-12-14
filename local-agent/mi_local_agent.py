"""MI Local Agent for Windows. Outbound-only HTTPS; no browser extension."""
from __future__ import annotations

import base64
import os
import time
import logging
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("mi-local-agent")

BASE = os.getenv("MI_BACKEND_URL", "https://mastermaq-system.online").rstrip("/")
TOKEN_FILE = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "Mastermaq" / "MI" / "device.token"
PROFILE = Path(os.getenv("MI_AGENT_PROFILE_DIR", str(Path.home() / "Mastermaq" / "MI" / "ChromeProfile")))
POLL_SECONDS = max(2, int(os.getenv("MI_AGENT_POLL_SECONDS", "3")))
VIEWPORT = {"width": 1365, "height": 900}


def load_token() -> str:
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def save_token(token: str):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass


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
    def __init__(self):
        self.play = sync_playwright().start()
        PROFILE.mkdir(parents=True, exist_ok=True)
        self.context = self.play.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), headless=False, viewport=VIEWPORT,
            args=["--disable-extensions", "--no-first-run", "--no-default-browser-check"],
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def screenshot(self) -> bytes:
        return self.page.screenshot(type="png", full_page=False)

    def execute(self, actions: list):
        for action in actions:
            kind = action.get("type")
            if kind == "click":
                self.page.mouse.click(int(action["x"]), int(action["y"]), button=action.get("button", "left"))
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
                    self.page.keyboard.press("+".join(keys))
            elif kind == "type":
                self.page.keyboard.insert_text(str(action.get("text", "")))
            elif kind == "wait":
                self.page.wait_for_timeout(1000)
            elif kind == "screenshot":
                continue
            else:
                raise ValueError(f"Ação do Muse não suportada: {kind}")
            self.page.wait_for_timeout(250)

    def close(self):
        self.context.close()
        self.play.stop()


def run():
    token = load_token()
    if not token:
        pair()
        token = load_token()
    headers = {"Authorization": "Bearer " + token}
    driver = BrowserDriver()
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
                    call_id = None
                    safety_acks = []
                    while True:
                        shot = base64.b64encode(driver.screenshot()).decode("ascii")
                        step = api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/observe",
                                   json={"screenshot_b64": shot, "mime_type": "image/png",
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
                        try:
                            driver.execute(actions)
                            call_id = step.get("call_id")
                            safety_acks = []
                            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                                json={"ok": True, "executed": len(actions)})
                        except Exception as exc:
                            api(client, "POST", f"/api/mi-local-agent/tasks/{tid}/result",
                                json={"error": str(exc)[:1000]})
                            log.exception("Falha executando ação do Muse")
                            break
                except httpx.HTTPError:
                    log.exception("Falha de comunicação com o backend")
                    time.sleep(5)
    except KeyboardInterrupt:
        log.info("Agente encerrado pelo operador.")
    finally:
        if driver:
            driver.close()


if __name__ == "__main__":
    run()
