"""Auto-update do MI Local Agent (somente biblioteca padrão).

Fluxo: manifesto JSON (HTTPS) -> download do novo executável -> verificação
SHA-256 -> staging -> processo auxiliar aplica a troca após o agente sair,
mantendo a versão anterior para rollback.

Manifesto esperado:
    {
      "version": "2.2.0",
      "url": "https://.../mi-agent-2.2.0.exe",
      "sha256": "<64 hex>",
      "notes": "opcional"
    }

Segurança: só HTTPS (http apenas para localhost em desenvolvimento), hash
obrigatório conferido antes de qualquer execução, tamanho máximo, e o
executável baixado só roda como auxiliar de troca (--apply-update) ou como
nova versão já instalada. O token do dispositivo não é tocado: continua no
Gerenciador de Credenciais do Windows (keyring), fora da pasta do programa.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

MAX_DOWNLOAD_BYTES = 250 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VERSION_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?")


class UpdateError(RuntimeError):
    pass


def parse_version(value) -> tuple:
    """'2.0-hybrid' -> (2, 0, 0, 0); '2.1.3' -> (2, 1, 3, 0)."""
    match = _VERSION_RE.match(str(value or "").strip())
    if not match:
        return (0, 0, 0, 0)
    return tuple(int(part or 0) for part in match.groups())


def is_newer(candidate, current) -> bool:
    return parse_version(candidate) > parse_version(current)


def _is_localhost(hostname: str) -> bool:
    return (hostname or "").lower() in ("localhost", "127.0.0.1", "::1")


def validate_https_url(url: str, *, what: str = "URL") -> str:
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme == "https" and parsed.hostname:
        return str(url).strip()
    if parsed.scheme == "http" and _is_localhost(parsed.hostname or ""):
        return str(url).strip()
    raise UpdateError(f"{what} deve ser HTTPS: {url!r}")


@dataclass
class UpdateConfig:
    manifest_url: str = ""
    mode: str = "apply"  # off | notify | apply
    check_interval_seconds: int = 6 * 3600

    @property
    def enabled(self) -> bool:
        return bool(self.manifest_url) and self.mode != "off"


def load_update_config(env=None, config: Optional[dict] = None,
                       backend_url: str = "") -> UpdateConfig:
    """Env > mi-agent-config.json > manifesto padrão no backend.

    MI_AGENT_AUTO_UPDATE=off|notify|apply (padrão: apply quando ocioso).
    MI_AGENT_UPDATE_MANIFEST_URL sobrescreve o manifesto.
    MI_AGENT_UPDATE_CHECK_HOURS ajusta o intervalo (mín. 1h, máx. 7 dias).
    """
    env = os.environ if env is None else env
    config = config or {}
    manifest = (env.get("MI_AGENT_UPDATE_MANIFEST_URL")
                or config.get("update_manifest_url") or "").strip()
    if not manifest and backend_url:
        manifest = backend_url.rstrip("/") + "/api/mi-local-agent/update-manifest.json"
    mode = (env.get("MI_AGENT_AUTO_UPDATE")
            or config.get("auto_update") or "apply").strip().lower()
    if mode not in ("off", "notify", "apply"):
        mode = "apply"
    try:
        hours = float(env.get("MI_AGENT_UPDATE_CHECK_HOURS")
                      or config.get("update_check_hours") or 6)
    except (TypeError, ValueError):
        hours = 6.0
    interval = int(max(3600, min(7 * 24 * 3600, hours * 3600)))
    return UpdateConfig(manifest_url=manifest, mode=mode,
                        check_interval_seconds=interval)


@dataclass
class UpdateManifest:
    version: str
    url: str
    sha256: str
    notes: str = ""

    @classmethod
    def from_dict(cls, data) -> "UpdateManifest":
        if not isinstance(data, dict):
            raise UpdateError("Manifesto de atualização inválido (não é objeto).")
        version = str(data.get("version") or "").strip()
        if parse_version(version) == (0, 0, 0, 0):
            raise UpdateError(f"Versão inválida no manifesto: {version!r}")
        url = validate_https_url(data.get("url") or "", what="URL do executável")
        sha256 = str(data.get("sha256") or "").strip().lower()
        if not _SHA256_RE.match(sha256):
            raise UpdateError("Manifesto sem SHA-256 válido; atualização recusada.")
        return cls(version=version, url=url, sha256=sha256,
                   notes=str(data.get("notes") or "")[:500])


def _open(url: str, timeout: float, opener=None):
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mastermaq-MI-Agent-Updater"})
    if opener is not None:
        return opener(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 (HTTPS validado)


def fetch_manifest(manifest_url: str, *, timeout: float = 20,
                   opener: Optional[Callable] = None) -> UpdateManifest:
    validate_https_url(manifest_url, what="URL do manifesto")
    with _open(manifest_url, timeout, opener) as response:
        raw = response.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise UpdateError("Manifesto de atualização grande demais.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise UpdateError("Manifesto de atualização não é JSON válido.") from exc
    return UpdateManifest.from_dict(data)


def check_for_update(manifest_url: str, current_version: str, *,
                     timeout: float = 20,
                     opener: Optional[Callable] = None) -> Optional[UpdateManifest]:
    """Retorna o manifesto se houver versão mais nova; senão None."""
    manifest = fetch_manifest(manifest_url, timeout=timeout, opener=opener)
    return manifest if is_newer(manifest.version, current_version) else None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_and_stage(manifest: UpdateManifest, staging_dir: Path, *,
                       timeout: float = 120,
                       opener: Optional[Callable] = None,
                       max_bytes: int = MAX_DOWNLOAD_BYTES) -> Path:
    """Baixa para staging e só devolve o caminho se o SHA-256 conferir."""
    validate_https_url(manifest.url, what="URL do executável")
    staging_dir = Path(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".exe" if urlparse(manifest.url).path.lower().endswith(".exe") else ".bin"
    target = staging_dir / f"mi-agent-{manifest.version}{suffix}"
    partial = target.with_suffix(target.suffix + ".part")
    digest = hashlib.sha256()
    total = 0
    try:
        with _open(manifest.url, timeout, opener) as response, \
                open(partial, "wb") as out:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UpdateError("Download da atualização excede o tamanho máximo.")
                digest.update(chunk)
                out.write(chunk)
        if total == 0:
            raise UpdateError("Download da atualização veio vazio.")
        if digest.hexdigest().lower() != manifest.sha256.lower():
            raise UpdateError(
                "SHA-256 da atualização não confere; arquivo descartado.")
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return target


def previous_exe_path(current_exe: Path) -> Path:
    current_exe = Path(current_exe)
    return current_exe.with_name(current_exe.stem + ".prev" + current_exe.suffix)


def launch_apply_helper(staged_exe: Path, current_exe: Path, *,
                        pid: Optional[int] = None,
                        popen: Optional[Callable] = None) -> None:
    """Inicia o executável novo como auxiliar de troca e retorna.

    O agente deve encerrar logo depois (liberando o arquivo e a instância
    única); o auxiliar espera o PID sair, faz backup, troca, relança e, se
    a nova versão morrer na largada, restaura a anterior.
    """
    args = [str(staged_exe), "--apply-update",
            "--target", str(current_exe),
            "--wait-pid", str(pid or os.getpid())]
    kwargs = {"close_fds": True}
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    (popen or subprocess.Popen)(args, **kwargs)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def apply_update(staged_exe: Path, target_exe: Path, *,
                 wait_pid: int = 0, wait_timeout: float = 60,
                 health_seconds: float = 8,
                 sleep: Callable[[float], None] = time.sleep,
                 pid_alive: Callable[[int], bool] = _pid_alive,
                 launcher: Optional[Callable] = None,
                 log: Optional[Callable[[str], None]] = None) -> dict:
    """Troca target pelo staged (executado pelo processo auxiliar).

    Mantém target.prev como rollback. Se a nova versão encerrar durante a
    janela de saúde, restaura a anterior e a relança.
    """
    say = log or (lambda _msg: None)
    staged_exe, target_exe = Path(staged_exe), Path(target_exe)
    if not staged_exe.is_file():
        raise UpdateError(f"Executável de atualização não encontrado: {staged_exe}")
    deadline = time.monotonic() + wait_timeout
    while wait_pid and pid_alive(wait_pid) and time.monotonic() < deadline:
        sleep(0.25)
    if wait_pid and pid_alive(wait_pid):
        raise UpdateError("Agente anterior não encerrou; atualização adiada.")

    backup = previous_exe_path(target_exe)
    had_target = target_exe.is_file()
    if had_target:
        shutil.copy2(target_exe, backup)
    try:
        # Copia via temporário na mesma pasta + replace atômico.
        tmp = target_exe.with_name(target_exe.name + ".new")
        shutil.copy2(staged_exe, tmp)
        os.replace(tmp, target_exe)
    except BaseException:
        if had_target and backup.is_file():
            shutil.copy2(backup, target_exe)
        raise

    launch = launcher or (lambda path: subprocess.Popen([str(path)], close_fds=True))
    process = launch(target_exe)
    say(f"Nova versão iniciada (pid={getattr(process, 'pid', '?')}).")
    if health_seconds > 0:
        sleep(health_seconds)
        poll = getattr(process, "poll", None)
        if callable(poll) and poll() is not None and backup.is_file():
            say("Nova versão encerrou na largada; restaurando a anterior.")
            shutil.copy2(backup, target_exe)
            launch(target_exe)
            return {"applied": False, "rolled_back": True,
                    "target": str(target_exe), "backup": str(backup)}
    return {"applied": True, "rolled_back": False,
            "target": str(target_exe), "backup": str(backup) if had_target else None}


def rollback(current_exe: Path, *,
             launcher: Optional[Callable] = None) -> dict:
    """Relança a versão anterior como auxiliar de troca (menu da bandeja).

    Reusa --apply-update: a versão anterior espera este processo sair,
    troca o executável por ela mesma e relança. Versões anteriores a este
    recurso não entendem a flag — nesse caso o rollback manual é renomear
    mi-agent.prev.exe por cima de mi-agent.exe com o agente fechado
    (documentado no README).
    """
    current_exe = Path(current_exe)
    backup = previous_exe_path(current_exe)
    if not backup.is_file():
        raise UpdateError("Não há versão anterior guardada para rollback.")
    launch_apply_helper(backup, current_exe, popen=launcher)
    return {"rollback_started": True, "backup": str(backup)}


def run_apply_cli(argv) -> int:
    """Entrada do processo auxiliar: --apply-update --target X --wait-pid N."""
    args = list(argv)
    def _value(flag, default=""):
        return args[args.index(flag) + 1] if flag in args and \
            args.index(flag) + 1 < len(args) else default
    target = _value("--target")
    if not target:
        return 2
    try:
        wait_pid = int(_value("--wait-pid", "0") or 0)
    except ValueError:
        wait_pid = 0
    staged = Path(sys.executable) if getattr(sys, "frozen", False) \
        else Path(_value("--staged", sys.argv[0]))
    try:
        apply_update(staged, Path(target), wait_pid=wait_pid)
    except Exception:
        # Último recurso: tenta relançar o que estiver no alvo.
        try:
            subprocess.Popen([target], close_fds=True)
        except Exception:
            pass
        return 1
    return 0
