"""Playwright browser driver for the MI cloud worker.

This is the server-side counterpart of the Windows agent driver: same
structured snapshot and action protocol (mi_browser_tools), parametrized
profile/download/upload directories and headless operation. The Windows
agent ships as a standalone package and cannot import backend modules, so
the driver logic exists in both places against the shared protocol; keep
action semantics in sync when changing either side.

Safety: authorized domains only, confidential-manual pages blocked,
dialogs never auto-confirmed, downloads size-capped, uploads only from the
authorized directory.
"""
from __future__ import annotations

import base64
import os
import re
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse

import mi_browser_tools as browser_tools

VIEWPORT = {"width": 1440, "height": 900}

# Configuração legítima de navegador comum (sem evasão de bot, sem
# contornar CAPTCHA/MFA): Chrome atual, pt-BR, fuso do usuário.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")


def cloud_context_options() -> dict:
    return {
        "viewport": VIEWPORT, "accept_downloads": True,
        "user_agent": os.getenv("MI_CLOUD_USER_AGENT") or DEFAULT_USER_AGENT,
        "locale": "pt-BR", "timezone_id": "America/Sao_Paulo",
        "extra_http_headers": {
            "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"},
    }

HUMAN_GATE_RE = re.compile(
    r"(captcha|recaptcha|hcaptcha|verifica[cç][aã]o em duas etapas|"
    r"c[oó]digo de verifica[cç][aã]o|autentica[cç][aã]o de dois fatores|"
    r"two[- ]factor|mfa|n[aã]o sou um rob[oô])", re.IGNORECASE)


def detect_human_gate(observation: dict) -> Optional[str]:
    """Return why a human must intervene (login/MFA/CAPTCHA), or None."""
    text = f"{observation.get('title') or ''} {observation.get('text') or ''}"
    if HUMAN_GATE_RE.search(text):
        return "A página pede verificação humana (MFA/CAPTCHA). Conclua essa etapa e retome a tarefa."
    for element in observation.get("elements") or []:
        if (element.get("type") or "").lower() == "password":
            return ("A página pede login/senha. A MI não digita credenciais; "
                    "faça login no perfil autorizado ou use o computador local.")
    return None


def _error(code: str, message: str, retryable: bool = False) -> dict:
    return browser_tools.structured_error(code, message, retryable)


class CloudBrowserDriver:
    """Sync Playwright driver; call from a thread in async workers."""

    def __init__(self, *, allowed_domains: List[str], profile_dir: Path,
                 download_dir: Path, upload_dir: Path,
                 headless: bool = True, channel: Optional[str] = None,
                 proxy: Optional[dict] = None):
        from playwright.sync_api import sync_playwright
        self.allowed_domains = [str(d).lower().removeprefix("www.")
                                for d in (allowed_domains or [])]
        self.download_dir = Path(download_dir)
        self.upload_dir = Path(upload_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        Path(profile_dir).mkdir(parents=True, exist_ok=True)
        self.play = sync_playwright().start()
        launch_args = {
            "user_data_dir": str(profile_dir), "headless": headless,
            **cloud_context_options(),
            "args": ["--disable-extensions", "--no-first-run",
                     "--no-default-browser-check", "--disable-dev-shm-usage"],
        }
        if channel:
            launch_args["channel"] = channel
        if proxy:
            # Proxy de saída (ex.: ISP estático brasileiro) só para os
            # domínios configurados; credencial vem da variável do
            # worker e nunca é registrada.
            launch_args["proxy"] = proxy
        try:
            self.context = self.play.chromium.launch_persistent_context(**launch_args)
        except Exception:
            launch_args.pop("channel", None)
            self.context = self.play.chromium.launch_persistent_context(**launch_args)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self._closed = False
        self._elements = {}
        self._dialogs = []
        self.last_http_status = None
        self.last_response_headers = {}
        self.last_final_url = None

        def _record_response(response):
            # Diagnóstico de 403/WAF: só cabeçalhos da allowlist de
            # mi_block_diagnosis (nunca cookie/token) e a URL final.
            try:
                import mi_block_diagnosis as block_diag
                self.last_http_status = response.status
                self.last_final_url = response.url
                self.last_response_headers = block_diag.pick_headers(
                    dict(response.headers or {}))
            except Exception:
                pass

        def _on_response(response):
            try:
                if response.request.is_navigation_request() and \
                        response.frame == self.page.main_frame:
                    _record_response(response)
            except Exception:
                pass

        self.context.on("response", _on_response)

        def _on_dialog(dialog):
            self._dialogs.append(f"{dialog.type}: {dialog.message}"[:300])
            try:
                dialog.dismiss()
            except Exception:
                pass

        self.context.on("dialog", _on_dialog)

    def _record_navigation(self, response):
        try:
            import mi_block_diagnosis as block_diag
            self.last_http_status = response.status
            self.last_final_url = response.url
            self.last_response_headers = block_diag.pick_headers(
                dict(response.headers or {}))
        except Exception:
            pass

    def validate_page(self):
        url = self.page.url or "about:blank"
        if url == "about:blank":
            return
        if not browser_tools.domain_allowed(url, self.allowed_domains):
            raise PermissionError(
                "Navegação fora dos domínios autorizados: "
                + browser_tools.domain_of(url))
        if browser_tools.is_manual_page(url, self._title()):
            raise PermissionError(
                "Acesso a manual técnico bloqueado para proteger conteúdo confidencial.")

    def _title(self) -> str:
        try:
            return self.page.title()
        except Exception:
            return ""

    def screenshot(self) -> bytes:
        self.validate_page()
        return self.page.screenshot(type="png", full_page=False)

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
            {"index": i, "url": p.url,
             "title": self._safe_title(p),
             "active": p is self.page}
            for i, p in enumerate(self.context.pages)
        ]
        data["dialogs"] = list(self._dialogs)[-5:]
        data["http_status"] = self.last_http_status
        data["response_headers"] = dict(self.last_response_headers or {})
        data["final_url"] = self.last_final_url or data.get("url")
        return browser_tools.compact_observation(data)

    def _safe_title(self, page) -> str:
        try:
            return page.title()
        except Exception:
            return ""

    def _locator(self, ref: str):
        locator = self.page.locator(f'[data-mi-ref="{ref}"]')
        if locator.count() > 0:
            return locator.first
        element = (self._elements or {}).get(ref) or {}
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
                if not browser_tools.domain_allowed(url, self.allowed_domains):
                    return _error("domain_not_allowed",
                                  "Domínio fora da lista autorizada: "
                                  + browser_tools.domain_of(url))
                response = self.page.goto(
                    url, wait_until="domcontentloaded", timeout=30000)
                if response is not None:
                    self._record_navigation(response)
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
                    return _error("table_not_found", "Tabela não encontrada.")
                self.validate_page()
                return {"ok": True, "action": kind, "table": rows}
            elif kind == "download":
                with self.page.expect_download(timeout=30000) as info:
                    self._locator(str(action["ref"])).click(timeout=10000)
                download = info.value
                safe_name = Path(download.suggested_filename or "download").name
                target = self.download_dir / safe_name
                download.save_as(str(target))
                size = target.stat().st_size
                if size > browser_tools.MAX_DOWNLOAD_BYTES:
                    target.unlink(missing_ok=True)
                    return _error("download_too_large",
                                  "Download excede 25 MiB e foi descartado.")
                self.validate_page()
                return {"ok": True, "action": kind,
                        "download": {"file_name": safe_name, "size_bytes": size,
                                     "path": str(target)}}
            elif kind == "upload":
                name = Path(str(action.get("file_name") or "")).name
                candidate = self.upload_dir / name
                if not name or not candidate.is_file():
                    return _error("upload_not_authorized",
                                  "Arquivo não está entre os uploads autorizados da tarefa.")
                if candidate.stat().st_size > browser_tools.MAX_UPLOAD_BYTES:
                    return _error("upload_too_large", "Arquivo excede 10 MiB.")
                self._locator(str(action["ref"])).set_input_files(str(candidate))
            elif kind == "tabs":
                operation = action.get("operation") or "list"
                pages = self.context.pages
                if operation == "switch":
                    index = int(action.get("index") or 0)
                    if not 0 <= index < len(pages):
                        return _error("tab_not_found", "Aba inexistente.")
                    self.page = pages[index]
                    self.page.bring_to_front()
                elif operation == "close":
                    index = int(action.get("index") or 0)
                    if not 0 <= index < len(pages) or len(pages) == 1:
                        return _error("tab_not_found",
                                      "Aba inexistente ou última aba.")
                    closing = pages[index]
                    if closing is self.page:
                        self.page = pages[0] if index else pages[1]
                    closing.close()
            elif kind == "screenshot":
                shot = base64.b64encode(self.screenshot()).decode("ascii")
                return {"ok": True, "action": kind, "screenshot_b64": shot}
            else:
                return _error("unknown_action", f"Ação desconhecida: {kind}")
            self.validate_page()
            return {"ok": True, "action": kind, "url": self.page.url,
                    "verified": self._verify_action(kind, action)}
        except PermissionError as exc:
            return _error("policy_blocked", str(exc))
        except LookupError as exc:
            return _error("element_not_found", str(exc), retryable=True)
        except Exception as exc:
            name = type(exc).__name__
            return _error("action_failed", f"{name}: {str(exc)[:500]}",
                          retryable=name in ("TimeoutError", "Timeout"))

    def _verify_action(self, kind, action):
        """Conferência pós-ação: campo digitado e página pronta."""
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

    # -- takeover (dono assume a janela em nuvem) ---------------------------
    def takeover_frame(self) -> Optional[dict]:
        """Frame JPEG da janela para o dono ver ao vivo; None se fechada."""
        if self.is_closed():
            return None
        try:
            self.validate_page()
            shot = self.page.screenshot(type="jpeg", quality=55,
                                        full_page=False)
        except Exception:
            return None
        return {"image_b64": base64.b64encode(shot).decode("ascii"),
                "url": (self.page.url or "")[:300],
                "title": self._title()[:160],
                "viewport": dict(VIEWPORT)}

    def apply_takeover_event(self, event: dict) -> bool:
        """Clique/digitação do dono na janela. Conteúdo nunca registrado."""
        if self.is_closed():
            return False
        try:
            kind = event.get("type")
            if kind == "click":
                self.page.mouse.click(
                    float(event["x"]) * VIEWPORT["width"],
                    float(event["y"]) * VIEWPORT["height"])
            elif kind == "type":
                self.page.keyboard.insert_text(str(event.get("text") or ""))
            elif kind == "key":
                self.page.keyboard.press(str(event.get("key") or "Enter"))
            elif kind == "scroll":
                amount = int(event.get("amount") or 600)
                self.page.mouse.wheel(
                    0, -amount if event.get("direction") == "up" else amount)
            else:
                return False
            self.validate_page()
            return True
        except Exception:
            return False

    # -- login waiting / vault fill -----------------------------------------
    def bring_to_front(self):
        try:
            self.page.bring_to_front()
        except Exception:
            pass

    @property
    def current_url(self) -> str:
        try:
            return self.page.url or ""
        except Exception:
            return ""

    def fill_credential(self, username, password, username_ref=None,
                        password_ref=None, expected_domain=None,
                        submit_ref=None) -> dict:
        """Fill an approved vault credential directly in this driver.

        Called by mi_vault.fill_credential (secret never leaves the
        executor, never logged/returned) or by the cloud worker's adapter
        with the approved refs. The current host must match the stored
        domain (exact or subdomain) and the authorized domains.
        """
        host = browser_tools.domain_of(self.current_url)
        if expected_domain and not browser_tools.domain_matches(
                host, expected_domain):
            raise PermissionError(
                "Domínio atual não confere com o domínio da credencial.")
        if self.allowed_domains and not browser_tools.domain_allowed(
                self.current_url, self.allowed_domains):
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
                locator = self._locator(str(username_ref))
                locator.click(timeout=10000)
                locator.fill(str(username or ""), timeout=5000)
            locator = self._locator(str(password_ref))
            locator.click(timeout=10000)
            locator.fill(str(password or ""), timeout=5000)
            if not submit_ref:
                submit_ref = next(
                    (ref for ref, e in elements.items()
                     if (e.get("type") or "").lower() == "submit"
                     or browser_tools.LOGIN_SUBMIT_RE.search(
                         e.get("name") or "")), None)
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
            # Playwright messages can echo the typed value: generic only.
            raise RuntimeError(
                "Falha ao preencher a credencial no navegador.") from None
        finally:
            username = password = None
        return {"ok": True, "action": "vault_fill", "submitted": submitted,
                "url": self.current_url}

    def is_closed(self) -> bool:
        if getattr(self, "_closed", False):
            return True
        try:
            if hasattr(self.page, "is_closed") and self.page.is_closed():
                return True
        except Exception:
            return True
        try:
            return not self.context.pages
        except Exception:
            return True

    def state(self) -> dict:
        alive = not self.is_closed()
        return {"open": alive,
                "url": (self.page.url if alive else "")[:300],
                "persistent": True}

    def close(self, reason: str = "completed"):
        # Cloud session is kept alive across the stages of a run; the
        # worker only closes at run end (headless, profile persists).
        if getattr(self, "_closed", False):
            return
        self._closed = True
        try:
            self.context.close()
        except Exception:
            pass
        finally:
            try:
                self.play.stop()
            except Exception:
                pass
