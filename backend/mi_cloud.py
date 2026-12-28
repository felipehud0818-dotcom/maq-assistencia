"""Navegador em nuvem da MI: roteamento, opt-in de sessão e fila.

Frente 2 (padrão nuvem): tarefa pedida pelo celular e site público
executam no navegador da MI no servidor (worker ``mi_cloud_worker``),
sem depender do PC do usuário. O PC local só entra quando a tarefa
precisa da sessão logada dele:

- WhatsApp Web: sempre local (QR code + sessão no PC), mesmo com a
  nuvem ligada e mesmo se pedirem nuvem;
- Telecontrol: local enquanto o usuário não autorizar a sessão em
  nuvem (frente 3); com opt-in ativo, vai para a nuvem;
- pedido explícito de usar o PC (``target="local"`` ou o texto pede).

Worker de nuvem desligado/indisponível NUNCA falha em silêncio e nunca
cai para o navegador/celular do usuário nem para o PC sem avisar: a
tarefa fica enfileirada para a nuvem com o aviso do que falta
configurar e roda sozinha quando o worker subir. PC offline não
bloqueia tarefa de nuvem.

Frente 3 (sessão logada opt-in): desligado por padrão, por usuário.
Sem consentimento explícito, todo run em nuvem usa perfil efêmero
apagado ao final da tarefa. Com opt-in, o perfil persiste em diretório
isolado por usuário e pode ser encerrado/apagado a qualquer momento
(botão na tela; o comando vai pelo Mongo para o worker, dono do
volume de perfis). Senha nunca passa pelo modelo: credencial só pelo
cofre, com aprovação e conferência de domínio no executor (HQ x
Hisense pelo nome — ver ``mi_cloud_worker._vault_login``).

Deploy/variáveis: ``backend/MI_NUVEM_DEPLOY.md``.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

import mi_orchestrator as orch

TARGETS = {"auto", "cloud", "local"}

WHATSAPP_DOMAINS = ("web.whatsapp.com", "whatsapp.com")
TELECONTROL_SUFFIX = "telecontrol.com.br"

WORKER_STATUS_COLLECTION = "mi_cloud_worker_status"
PROFILE_COMMANDS_COLLECTION = "mi_cloud_profile_commands"
PROFILES_COLLECTION = "mi_cloud_profiles"

CLOUD_DISABLED_WARNING = (
    "O navegador da MI (nuvem) está desligado no servidor: falta "
    "MI_CLOUD_BROWSER_ENABLED=true no backend E subir o serviço do "
    "worker (backend/Dockerfile.mi-cloud-worker / "
    "docker-compose.mi-cloud.yml — passo a passo em "
    "backend/MI_NUVEM_DEPLOY.md). A tarefa ficou enfileirada para a "
    "nuvem e roda sozinha quando o worker subir; ela NÃO foi para o "
    "seu PC nem para o navegador do seu celular.")
CLOUD_WORKER_SILENT_WARNING = (
    "O navegador da MI (nuvem) está habilitado no backend, mas o "
    "worker não deu sinal de vida recente: confira se o serviço "
    "mi-cloud-worker está de pé (heartbeat em GET /api/mi/cloud-profile; "
    "passo a passo em backend/MI_NUVEM_DEPLOY.md). A tarefa ficou "
    "enfileirada para a nuvem e roda sozinha quando o worker voltar; "
    "ela NÃO foi para o seu PC nem para o navegador do seu celular.")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "sim")


def cloud_enabled() -> bool:
    return _env_bool("MI_CLOUD_BROWSER_ENABLED", False)


def profile_base_dir() -> Path:
    return Path(os.getenv("MI_CLOUD_PROFILE_DIR", "/data/mi-cloud-profiles"))


def work_base_dir() -> Path:
    return Path(os.getenv("MI_CLOUD_WORK_DIR", "/data/mi-cloud-work"))


def max_concurrent() -> int:
    try:
        return max(1, min(8, int(os.getenv("MI_CLOUD_MAX_CONCURRENT", "2"))))
    except ValueError:
        return 2


def max_queued_per_user() -> int:
    """Teto de tarefas de nuvem ativas por usuário (custo/concorrência)."""
    try:
        return max(1, min(50, int(
            os.getenv("MI_CLOUD_MAX_QUEUED_PER_USER", "10"))))
    except ValueError:
        return 10


def session_timeout_seconds() -> int:
    try:
        return max(60, min(7200, int(os.getenv("MI_CLOUD_SESSION_TIMEOUT", "1800"))))
    except ValueError:
        return 1800


def worker_heartbeat_max_age_seconds() -> int:
    try:
        return max(30, min(600, int(
            os.getenv("MI_CLOUD_WORKER_HEARTBEAT_MAX_AGE", "90"))))
    except ValueError:
        return 90


# ---------------------------------------------------------------------------
# Classificação de domínios / pedido explícito de PC / rótulos
# ---------------------------------------------------------------------------

def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize(
        "NFKD", str(text or "").lower())
        if unicodedata.category(c) != "Mn")


def _host(domain: str) -> str:
    host = str(domain or "").strip().lower()
    host = re.sub(r"^https?://", "", host).split("/")[0].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def domain_kind(domain: str) -> str:
    """whatsapp | telecontrol | public."""
    host = _host(domain)
    if host in WHATSAPP_DOMAINS or host.endswith(".whatsapp.com"):
        return "whatsapp"
    if host == TELECONTROL_SUFFIX or host.endswith("." + TELECONTROL_SUFFIX):
        return "telecontrol"
    return "public"


def classify_domains(domains: List[str]) -> Dict[str, Any]:
    kinds = {domain_kind(d) for d in domains or [] if str(d).strip()}
    return {"whatsapp": "whatsapp" in kinds,
            "telecontrol": "telecontrol" in kinds,
            "public": "public" in kinds, "kinds": sorted(kinds)}


_EXPLICIT_PC = re.compile(
    r"\b(no|pelo|usando|usa|use|utiliza|utilize|abre|abra|executa|"
    r"execute|roda|rode|faz|faca)\b[^.]{0,30}\b(meu pc|meu computador|"
    r"computador local|pc local|chrome do meu|navegador do meu pc|"
    r"meu chrome)\b|\b(no pc|pelo pc)\b")


def explicit_pc_request(text: str) -> bool:
    return bool(_EXPLICIT_PC.search(_fold(text)))


_EXPLICIT_CLOUD = re.compile(
    r"\b(na nuvem|pela nuvem|usando a nuvem|usa a nuvem|use a nuvem|"
    r"utiliza a nuvem|utilize a nuvem|navegador em nuvem|"
    r"executa na nuvem|execute na nuvem|roda na nuvem|rode na nuvem)\b")


def explicit_cloud_request(text: str) -> bool:
    """Usuário pediu explicitamente a nuvem (não o modelo)."""
    return bool(_EXPLICIT_CLOUD.search(_fold(text)))


def card_executor(executor: Optional[str]) -> Optional[str]:
    """Valor do cartão da tarefa (frente 1): ``cloud`` | ``pc`` | None."""
    value = str(executor or "").lower()
    if value == "cloud":
        return "cloud"
    if value in ("pc", "local"):
        return "pc"
    return None


def executor_label(executor: Optional[str]) -> str:
    card = card_executor(executor)
    if card == "cloud":
        return "executando no navegador da MI"
    if card == "pc":
        return "executando no seu PC"
    return "executando no servidor da MI"


def executor_confirmation_suffix(executor: Optional[str]) -> str:
    card = card_executor(executor)
    if card == "cloud":
        return (" Vou executar no navegador da MI, em segundo plano — "
                "não depende do seu PC nem do seu celular.")
    if card == "pc":
        return (" Vou executar no seu PC, onde a sessão já está "
                "logada.")
    return ""


# ---------------------------------------------------------------------------
# Decisão de roteamento (pura, testável)
# ---------------------------------------------------------------------------

def decide_route(domains: Optional[List[str]] = None, *,
                 target: str = "auto", text: str = "",
                 origin: str = "chat", session_opt_in: bool = False,
                 cloud_available: bool = False,
                 cloud_warning: Optional[str] = None,
                 local_online: bool = False,
                 has_integration: bool = False) -> Dict[str, Any]:
    """Onde a tarefa de navegador executa.

    Devolve ``executor`` interno (``cloud``/``local``/``integration``),
    ``executor_card`` (``cloud``/``pc``), ``reason`` e, quando a nuvem
    está indisponível, ``warning``/``queued_reason`` com o que falta
    configurar — a tarefa fica enfileirada para a nuvem, nunca cai
    para o PC/celular em silêncio.
    """
    target = str(target or "auto").lower()
    if target not in TARGETS:
        raise ValueError("Alvo inválido: use auto, cloud ou local.")
    kinds = classify_domains(domains or [])

    def result(executor, reason, warning=None, **extra):
        return {"executor": executor,
                "executor_card": card_executor(executor),
                "executor_label": executor_label(executor),
                "reason": reason, "warning": warning,
                "queued_reason": warning, "origin": origin, **extra}

    if has_integration and target == "auto" and not kinds["whatsapp"]:
        return result("integration",
                      "Existe integração/API para esta tarefa; tela é "
                      "o último recurso.")
    # WhatsApp Web: sempre PC local, mesmo com nuvem ligada/pedida.
    if kinds["whatsapp"]:
        return result("local",
                      "WhatsApp Web roda só no seu PC (QR code e sessão "
                      "logada no computador do usuário), mesmo com o "
                      "navegador da MI ligado.")
    # Pedido explícito de PC vence o padrão nuvem.
    if target == "local" or explicit_pc_request(text):
        return result("local",
                      "Você pediu para usar o seu PC." if local_online
                      else "Você pediu o seu PC; a tarefa aguarda ele "
                           "conectar (não vai para a nuvem sem você "
                           "pedir).")
    # Telecontrol: o portal já provou recusar o endereço de servidor
    # da nuvem (403/WAF), então nunca tenta a nuvem primeiro — nem
    # com sessão autorizada, nem com alvo "cloud" escolhido pelo
    # modelo. Direto para o PC pareado (ou sincronização, tratada
    # antes); nuvem só se o usuário pedir explicitamente no texto.
    if kinds["telecontrol"] and not explicit_cloud_request(text):
        return result("local",
                      "O Telecontrol recusou o acesso do navegador "
                      "em nuvem (403/WAF: o portal bloqueia endereço "
                      "de servidor), então não tento a nuvem de novo: "
                      "a tarefa vai direto para o seu PC pareado, "
                      "onde o portal abre com a sua sessão."
                      + ("" if local_online else
                         " Seu PC está offline agora: ela fica "
                         "enfileirada e roda sozinha quando ele "
                         "conectar, com aviso para você."))
    forced_cloud_no_optin = bool(
        kinds["telecontrol"] and not session_opt_in
        and explicit_cloud_request(text))
    # Padrão (celular/site público/Telecontrol com opt-in): nuvem.
    if cloud_available:
        reason = ("Executando no navegador da MI (nuvem), em segundo "
                  "plano — não depende do seu PC.")
        if kinds["telecontrol"] and session_opt_in:
            reason = ("Você pediu a nuvem explicitamente para o "
                      "Telecontrol; usando a sessão em nuvem que "
                      "você autorizou. Se o portal recusar de novo, "
                      "reencaminho ao seu PC automaticamente.")
        if forced_cloud_no_optin:
            reason = ("Telecontrol forçado para a nuvem sem sessão "
                      "autorizada: perfil efêmero, e a tarefa pausa "
                      "pedindo login/autorização — nada fica guardado.")
        return result("cloud", reason,
                      login_pause_expected=forced_cloud_no_optin)
    warning = cloud_warning or CLOUD_DISABLED_WARNING
    return result("cloud",
                  "Tarefa enfileirada para o navegador da MI (nuvem).",
                  warning=warning,
                  login_pause_expected=forced_cloud_no_optin)


def choose_executor(target: str = "auto", *, local_online: bool = False,
                    cloud_available: Optional[bool] = None,
                    has_integration: bool = False,
                    domains: Optional[List[str]] = None, text: str = "",
                    origin: str = "chat",
                    session_opt_in: bool = False) -> Dict[str, Any]:
    """Compat: decisão de roteamento (frente 2 muda o padrão p/ nuvem).

    Antes, nuvem desligada caía para o PC; agora a tarefa de nuvem
    fica enfileirada com aviso claro do que falta configurar.
    """
    if cloud_available is None:
        cloud_available = cloud_enabled()
    return decide_route(
        domains, target=target, text=text, origin=origin,
        session_opt_in=session_opt_in, cloud_available=cloud_available,
        local_online=local_online, has_integration=has_integration)


_WHATSAPP_TEXT = re.compile(r"\bwhats(app)?\b")
# Só "telecontrol" prevê PC/nuvem: relatório interno das OSs da
# Hisense/HQ roda no servidor e não deve prometer navegador.
_TELECONTROL_TEXT = re.compile(r"\btelecontrol\b")
_BROWSER_TEXT = re.compile(
    r"\b(site|portal|navegador|chrome|acesse|acessar|abra|abrir|"
    r"consulte no|pesquise|busque na internet|na internet|online|"
    r"https?://|www\.)")


def predict_executor(text: str, *, intent: str = "",
                     background: bool = False,
                     session_opt_in: bool = False) -> Dict[str, Any]:
    """Executor previsto p/ confirmação/cartão ANTES de executar.

    Só prevê quando o pedido é claramente de navegador/WhatsApp/
    Telecontrol; tarefa interna (relatório, OS) fica ``None`` (roda no
    servidor da MI) em vez de prometer um navegador que não usa.
    """
    folded = _fold(text)
    intent = str(intent or "").lower()
    if _WHATSAPP_TEXT.search(folded) or intent == "whatsapp":
        return {"executor": "pc", "reason": "WhatsApp Web é só no seu PC."}
    if explicit_pc_request(text):
        return {"executor": "pc", "reason": "Você pediu o seu PC."}
    if _TELECONTROL_TEXT.search(folded):
        if explicit_cloud_request(text):
            return {"executor": "cloud",
                    "reason": "Você pediu a nuvem para o Telecontrol."}
        return {"executor": "pc",
                "reason": "O Telecontrol recusa a nuvem (403/WAF), "
                          "então vai direto para o seu PC."}
    if intent in ("navegador", "web") or _BROWSER_TEXT.search(folded):
        return {"executor": "cloud",
                "reason": "Site público/pedido pelo celular: navegador "
                          "da MI por padrão."}
    return {"executor": None, "reason": "Tarefa interna da MI."}


# ---------------------------------------------------------------------------
# Heartbeat/status do worker (backend enxerga se o worker está de pé)
# ---------------------------------------------------------------------------

async def record_worker_heartbeat(mongo_db, worker_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    await mongo_db[WORKER_STATUS_COLLECTION].update_one(
        {"id": "worker"},
        {"$set": {"id": "worker", "worker_id": worker_id,
                  "last_seen": now, "max_concurrent": max_concurrent(),
                  "session_timeout_seconds": session_timeout_seconds()}},
        upsert=True)


async def worker_status(mongo_db) -> Dict[str, Any]:
    """enabled (env do backend) x worker_online (heartbeat) x available."""
    enabled = cloud_enabled()
    doc = None
    try:
        doc = await mongo_db[WORKER_STATUS_COLLECTION].find_one(
            {"id": "worker"}, {"_id": 0})
    except Exception:
        doc = None
    last_seen = (doc or {}).get("last_seen")
    online = False
    age = None
    if last_seen:
        try:
            seen = datetime.fromisoformat(str(last_seen))
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - seen).total_seconds()
            online = age < worker_heartbeat_max_age_seconds()
        except ValueError:
            online = False
    available = bool(enabled and online)
    warning = None
    if not enabled:
        warning = CLOUD_DISABLED_WARNING
    elif not online:
        warning = CLOUD_WORKER_SILENT_WARNING
    return {"cloud_enabled": enabled, "worker_online": online,
            "available": available, "last_seen": last_seen,
            "heartbeat_age_seconds": age, "warning": warning,
            "max_concurrent": max_concurrent(),
            "max_queued_per_user": max_queued_per_user(),
            "session_timeout_seconds": session_timeout_seconds()}


# ---------------------------------------------------------------------------
# Opt-in de sessão logada (frente 3): desligado por padrão, por usuário
# ---------------------------------------------------------------------------

def profile_dir_for(user_email: str, base: Optional[Path] = None) -> Path:
    digest = hashlib.sha256(str(user_email or "").lower().encode()).hexdigest()[:32]
    return (base or profile_base_dir()) / digest


async def get_session_opt_in(mongo_db, user_email: str) -> bool:
    doc = await mongo_db[PROFILES_COLLECTION].find_one(
        {"user_email": user_email}, {"_id": 0})
    return bool(doc and doc.get("session_opt_in"))


async def set_session_opt_in(mongo_db, user_email: str, opt_in: bool) -> Dict[str, Any]:
    """Consentimento explícito por usuário. Revogar apaga o perfil."""
    now = datetime.now(timezone.utc).isoformat()
    fields: Dict[str, Any] = {"user_email": user_email,
                              "session_opt_in": bool(opt_in),
                              "updated_at": now}
    if opt_in:
        fields["consent_at"] = now
    else:
        fields["revoked_at"] = now
    await mongo_db[PROFILES_COLLECTION].update_one(
        {"user_email": user_email}, {"$set": fields}, upsert=True)
    cleared = None
    if not opt_in:
        cleared = await request_profile_clear(mongo_db, user_email)
    return {"session_opt_in": bool(opt_in), "updated_at": now,
            "consent_at": fields.get("consent_at"),
            "profile_clear": cleared}


def clear_profile(user_email: str, base: Optional[Path] = None) -> bool:
    """Apaga o perfil persistente local (encerrar sessões)."""
    path = profile_dir_for(user_email, base)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
        return True
    return False


async def request_profile_clear(mongo_db, user_email: str) -> Dict[str, Any]:
    """Encerrar sessões/apagar perfil, valendo no worker dono do volume.

    O backend tenta apagar já (deploy mesmo host) e registra o comando
    no Mongo; o worker consome e apaga no volume dele. Sem worker de
    pé, o comando fica pendente e visível no status — nunca some.
    """
    local_cleared = clear_profile(user_email)
    command = {"id": str(uuid.uuid4()), "user_email": user_email,
               "action": "clear_profile", "status": "pending",
               "created_at": datetime.now(timezone.utc).isoformat()}
    await mongo_db[PROFILE_COMMANDS_COLLECTION].insert_one(dict(command))
    return {"requested": True, "local_cleared": local_cleared,
            "command_id": command["id"], "status": "pending"}


async def process_profile_clear_commands(mongo_db,
                                         base: Optional[Path] = None) -> int:
    """Worker: consome comandos de apagar perfil e marca concluído."""
    done = 0
    pending = await mongo_db[PROFILE_COMMANDS_COLLECTION].find(
        {"action": "clear_profile", "status": "pending"},
        {"_id": 0}).to_list(50)
    for command in pending:
        cleared = clear_profile(command.get("user_email") or "", base)
        await mongo_db[PROFILE_COMMANDS_COLLECTION].update_one(
            {"id": command["id"]},
            {"$set": {"status": "done", "profile_existed": cleared,
                      "done_at": datetime.now(timezone.utc).isoformat()}})
        done += 1
    return done


async def profile_status(mongo_db, user_email: str) -> Dict[str, Any]:
    """Status completo p/ tela: worker, opt-in, perfil, pendências."""
    status = await worker_status(mongo_db)
    doc = await mongo_db[PROFILES_COLLECTION].find_one(
        {"user_email": user_email}, {"_id": 0}) or {}
    opt_in = bool(doc.get("session_opt_in"))
    pending = await mongo_db[PROFILE_COMMANDS_COLLECTION].find(
        {"user_email": user_email, "action": "clear_profile",
         "status": "pending"}, {"_id": 0, "id": 1}).to_list(5)
    status.update({
        "session_opt_in": opt_in,
        "consent_at": doc.get("consent_at"),
        "revoked_at": doc.get("revoked_at"),
        "profile_mode": "persistent" if opt_in else "ephemeral",
        "profile_label": (
            "Sessão em nuvem autorizada: o perfil fica guardado no "
            "servidor até você encerrar/apagar." if opt_in else
            "Sem autorização: cada tarefa usa perfil temporário, "
            "apagado ao final. Nada de sessão fica guardado."),
        "profile_clear_pending": bool(pending),
    })
    # Sessão salva por domínio (takeover/cofre): conta ativa conhecida
    # no perfil em nuvem, sem nenhum segredo.
    try:
        rows = await mongo_db["mi_browser_profiles"].find(
            {"user_email": user_email, "executor": "cloud"},
            {"_id": 0, "domain": 1, "label": 1, "username_masked": 1,
             "updated_at": 1}).to_list(20)
    except Exception:
        rows = []
    status["session_domains"] = [
        {"domain": r.get("domain"), "label": r.get("label"),
         "username_masked": r.get("username_masked"),
         "updated_at": r.get("updated_at"), "saved": opt_in}
        for r in rows if r.get("domain")]
    return status


class CredentialVault(Protocol):
    """Senha nunca passa pelo modelo; ver mi_vault (implementação real).

    O preenchimento acontece só no executor, após aprovação e com
    conferência de domínio; HQ x Hisense escolhidos pelo nome.
    """

    async def fill(self, *, user_email: str, domain: str, driver: Any) -> bool:
        ...


class NoVault:
    async def fill(self, *, user_email: str, domain: str, driver: Any) -> bool:
        return False


async def local_online(mongo_db, user_email: str) -> bool:
    device = await mongo_db["mi_local_devices"].find_one(
        {"user_email": user_email, "active": True},
        {"_id": 0, "id": 1, "last_seen": 1}, sort=[("last_seen", -1)])
    if not device:
        return False
    try:
        seen = datetime.fromisoformat(device.get("last_seen") or "")
    except ValueError:
        return False
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - seen).total_seconds() < 45


async def _cloud_active_count(mongo_db, user_email: str) -> int:
    rows = await mongo_db["mi_edge_tasks"].find(
        {"user_email": user_email, "source": "cloud_agent",
         "status": {"$in": ["queued", "running", "paused",
                            "awaiting_safety_approval", "waiting_user"]}},
        {"_id": 0, "id": 1}).to_list(max_queued_per_user() + 1)
    return len(rows)


async def queue_browser_task(mongo_db, payload: dict, task: str, domains: list,
                             conversation_id: str = None, max_steps: int = None,
                             target: str = "auto",
                             upload_artifact_ids: Optional[List[str]] = None,
                             origin: str = "chat") -> Dict[str, Any]:
    """Enfileira a tarefa de navegador no executor decidido.

    Padrão nuvem (celular/site público); PC para WhatsApp,
    Telecontrol (portal recusa a nuvem) ou pedido explícito. Worker desligado: enfileira para a
    nuvem com ``warning`` claro — nunca falha em silêncio, nunca cai
    para o PC/celular. Retorna task_id/run_id/executor(+card/label)/
    reason/warning/queued_reason/background/agent_online.
    """
    import mi_local_agent
    if not task or not task.strip():
        raise ValueError("Tarefa vazia.")
    user_email = (payload or {}).get("email")
    normalized = sorted({mi_local_agent._domain(str(d))
                         for d in domains or [] if str(d).strip()})
    if not normalized:
        raise ValueError("A tarefa do navegador precisa informar pelo menos um domínio autorizado.")
    kinds = classify_domains(normalized)
    # WhatsApp puro: fluxo dedicado no PC (QR/sessão), mesmo pedindo nuvem.
    if normalized == ["web.whatsapp.com"]:
        tid = await mi_local_agent.queue_whatsapp_task(
            mongo_db, payload, {"action": "ler", "term": task.strip()[:200]},
            conversation_id=conversation_id)
        doc = await mongo_db["mi_edge_tasks"].find_one(
            {"id": tid}, {"_id": 0, "run_id": 1})
        online = await local_online(mongo_db, user_email)
        return {"task_id": tid, "run_id": (doc or {}).get("run_id"),
                "executor": "local", "executor_card": "pc",
                "executor_label": executor_label("pc"),
                "reason": "WhatsApp Web roda só no seu PC (QR code e "
                          "sessão logada), mesmo com a nuvem ligada.",
                "warning": None if online else
                "Agente do PC offline ou nao pareado: o WhatsApp Web "
                "nao abriu porque ele so roda no navegador do seu PC. "
                "A tarefa ficou na fila e executa quando o agente "
                "conectar; se ele nunca fica online, reinstale com "
                "setup.bat sem administrador.",
                "background": True,
                "agent_online": online,
                "queued_reason": None if online else
                "Seu PC está offline; a tarefa do WhatsApp fica na fila "
                "e roda quando ele conectar."}
    opt_in = await get_session_opt_in(mongo_db, user_email)
    status = await worker_status(mongo_db)
    online = await local_online(mongo_db, user_email)
    decision = decide_route(
        normalized, target=target, text=task, origin=origin,
        session_opt_in=opt_in, cloud_available=status["available"],
        cloud_warning=status["warning"], local_online=online)
    executor = decision["executor"]
    if executor == "local":
        tid = await mi_local_agent.queue_task(
            mongo_db, payload, task, normalized, conversation_id,
            max_steps=max_steps, target=target, executor="local")
        doc = await mongo_db["mi_edge_tasks"].find_one({"id": tid}, {"_id": 0, "run_id": 1})
        queued_reason = None
        if not online:
            queued_reason = (
                "Seu PC está offline; a tarefa fica enfileirada "
                "para ele e roda sozinha quando ele conectar — "
                "você recebe aviso. " + decision["reason"])
            await mongo_db["mi_edge_tasks"].update_one(
                {"id": tid}, {"$set": {"waiting_for_pc": True,
                                       "queued_reason": queued_reason}})
        return {"task_id": tid, "run_id": (doc or {}).get("run_id"),
                "executor": "local", "executor_card": "pc",
                "executor_label": executor_label("pc"),
                "reason": decision["reason"], "warning": None,
                "background": True, "agent_online": online,
                "queued_reason": queued_reason}
    # Nuvem (mesmo indisponível: enfileira com aviso, roda ao subir).
    if await _cloud_active_count(mongo_db, user_email) >= \
            max_queued_per_user():
        raise ValueError(
            f"Você já tem {max_queued_per_user()} tarefas no navegador "
            "da MI aguardando/rodando (limite "
            "MI_CLOUD_MAX_QUEUED_PER_USER). Finalize ou aguarde uma "
            "terminar antes de pedir outra.")
    budget_steps = max(5, min(200, int(max_steps or 60)))
    tid = str(uuid.uuid4())
    orchestrator = orch.Orchestrator(
        orch.MongoStore(mongo_db), lease_seconds=360)
    run = await orchestrator.create_run(
        objective=task.strip(), user_email=user_email,
        conversation_id=conversation_id, route="browser_cloud",
        budget={"max_steps": budget_steps,
                "max_seconds": session_timeout_seconds()},
        metadata={"task_id": tid, "domains": normalized, "source": "cloud_agent",
                  "target": target, "executor": "cloud", "origin": origin,
                  "session_opt_in": opt_in,
                  "login_pause_expected":
                      bool(decision.get("login_pause_expected")),
                  "upload_artifact_ids": list(upload_artifact_ids or [])[:10]})
    now = datetime.now(timezone.utc).isoformat()
    warning = decision.get("warning")
    log_text = ("Tarefa enfileirada para o navegador da MI (nuvem). "
                + (warning or "Roda em segundo plano, sem depender do "
                              "seu PC."))
    await mongo_db["mi_edge_tasks"].insert_one({
        "id": tid, "user_email": user_email, "task": task.strip()[:4000],
        "status": "queued", "domains": normalized,
        "log": [{"text": log_text, "kind": "user", "at": now}],
        "results": [], "proposed_actions": [], "steps": 0, "page": {},
        "created_at": now, "updated_at": now, "source": "cloud_agent",
        "conversation_id": conversation_id, "device_id": None,
        "run_id": run["id"], "max_steps": budget_steps,
        "action_signatures": [], "cancel_requested": False,
        "target": target, "executor": "cloud", "mode": "hybrid",
        "origin": origin, "session_opt_in": opt_in,
        "login_pause_expected": bool(decision.get("login_pause_expected")),
        "warning": warning, "queued_reason": warning,
        "executor_label": executor_label("cloud"),
    })
    return {"task_id": tid, "run_id": run["id"], "executor": "cloud",
            "executor_card": "cloud",
            "executor_label": executor_label("cloud"),
            "reason": decision["reason"], "warning": warning,
            "background": True, "agent_online": online,
            "queued_reason": warning}


# ---------------------------------------------------------------------------
# Bloqueio do portal na nuvem (403/WAF) -> reencaminhar ao PC pareado
# ---------------------------------------------------------------------------

_BLOCK_TEXT = re.compile(
    r"(403\s*forbidden|access denied|acesso negado|forbidden|"
    r"request blocked|bloqueado pelo|waf|cloudflare.*(blocked|denied))",
    re.IGNORECASE)


def detect_cloud_block(observation: dict, domains=None) -> Optional[str]:
    """403/WAF do portal contra o acesso da nuvem, ou None.

    Só bloqueia quando a página é de erro (status 403 ou texto de
    bloqueio sem elementos úteis); página normal que menciona 403
    num texto qualquer não reencaminha.
    """
    obs = observation or {}
    status = obs.get("http_status")
    text = f"{obs.get('title') or ''} {obs.get('text') or ''}"
    elements = obs.get("elements") or []
    if status == 403:
        blocked = True
    elif _BLOCK_TEXT.search(text) and len(elements) <= 2:
        blocked = True
    else:
        blocked = False
    if not blocked:
        return None
    kinds = classify_domains(domains or [obs.get("url") or ""])
    site = "Telecontrol" if kinds["telecontrol"] else "portal"
    return (f"O {site} recusou o acesso do navegador em nuvem "
            "(403/WAF: o portal bloqueia endereço de servidor e "
            "navegador automatizado; não é login nem senha).")


def telecontrol_os_listing(text: str, domains=None) -> bool:
    """Pedido de listar/comparar OS Hisense/HQ que a sincronização cobre."""
    folded = _fold(text)
    kinds = classify_domains(domains or [])
    telecontrol = kinds["telecontrol"] or "telecontrol" in folded
    if not telecontrol:
        return False
    listing = re.search(
        r"\b(listar|liste|comparar|compare|comparativo|verificar|"
        r"verifique|conferir|confira|quais|quantas|sincronizar|"
        r"sincronize|puxar|puxe)\b", folded)
    orders = re.search(r"\b(os|oss|ordens|hisense|hq)\b", folded)
    return bool(listing and orders)


async def reroute_to_local(mongo_db, cloud_task: dict,
                           reason: str,
                           diagnosis: Optional[dict] = None) -> Dict[str, Any]:
    """Reencaminha a tarefa bloqueada na nuvem para o PC pareado.

    Idempotente por tarefa de origem: repetir não duplica. Mantém
    objetivo, domínios, conversa e checkpoint no texto da tarefa
    local. PC offline: fica enfileirada para o PC, com aviso claro.
    """
    import mi_local_agent
    cloud_id = cloud_task.get("id")
    existing = await mongo_db["mi_edge_tasks"].find_one(
        {"rerouted_from": cloud_id}, {"_id": 0})
    online = await local_online(mongo_db, cloud_task.get("user_email"))
    if existing:
        return {"task_id": existing["id"], "pc_online": online,
                "already": True,
                "message": _reroute_message(reason, online, cloud_task,
                                            diagnosis)}
    objective = str(cloud_task.get("task") or "").strip()
    checkpoint = cloud_task.get("checkpoint") or {}
    context = ""
    if checkpoint.get("url"):
        context = f"\nContexto salvo da nuvem: parou em {checkpoint['url']}."
    tid = await mi_local_agent.queue_task(
        mongo_db, {"email": cloud_task.get("user_email")},
        objective + context, cloud_task.get("domains") or [],
        cloud_task.get("conversation_id"),
        max_steps=cloud_task.get("max_steps"),
        target="local", executor="local")
    await mongo_db["mi_edge_tasks"].update_one(
        {"id": tid}, {"$set": {"rerouted_from": cloud_id,
                               "reroute_reason": reason[:2000],
                               "block_diagnosis": diagnosis,
                               "waiting_for_pc": not online}})
    await mongo_db["mi_edge_tasks"].update_one(
        {"id": cloud_id},
        {"$set": {"rerouted_to": tid, "executor": "pc",
                  "block_diagnosis": diagnosis,
                  "executor_label": executor_label("pc")}})
    return {"task_id": tid, "pc_online": online, "already": False,
            "message": _reroute_message(reason, online, cloud_task,
                                        diagnosis)}


def _reroute_message(reason: str, pc_online: bool, cloud_task: dict,
                     diagnosis: Optional[dict] = None) -> str:
    if pc_online:
        where = ("Reencaminhei a tarefa automaticamente para o seu "
                 "PC pareado, onde o portal abre com a sua sessão; "
                 "ela continua de lá com o mesmo objetivo.")
    else:
        where = ("Reencaminhei a tarefa para o seu PC pareado, mas "
                 "ele está offline agora: ela ficou enfileirada, "
                 "roda sozinha quando o PC conectar e você recebe "
                 "aviso. Nada foi perdido.")
    extra = ""
    if telecontrol_os_listing(cloud_task.get("task") or "",
                              cloud_task.get("domains")):
        extra = (" Para listar/comparar OS Hisense/HQ, a "
                 "sincronização direta também resolve: peça "
                 "'sincroniza as ordens do Telecontrol' que ela "
                 "puxa do último mês e mostra quantas entraram.")
    diag_text = ""
    if diagnosis:
        try:
            import mi_block_diagnosis as block_diag
            diag_text = " " + block_diag.format_diagnosis(diagnosis)
        except Exception:
            diag_text = ""
    return f"{reason} {where}{extra}{diag_text}"
