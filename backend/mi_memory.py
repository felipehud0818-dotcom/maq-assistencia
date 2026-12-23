"""Durable MI memory: rules, observations, preferences and facts.

A MI TEM memória persistente entre conversas e usuários: tudo que é
aprendido fica na coleção ``mi_memories`` e é recuperado e injetado em
TODAS as respostas (inclusive no caminho rápido), com orçamento de
caracteres e relevância. Kinds:

- ``regra``       instrução operacional permanente ("sempre faça X")
- ``correcao``    correção do usuário ("não faça Y, faça Z")
- ``observacao``  observação passada pela equipe
- ``preferencia`` preferência de um usuário
- ``fato``        fato duradouro da empresa/usuário

Scope is ``user`` (only that person) or ``company`` (shared with the
team). Regras/observações/correções operacionais são da empresa por
padrão, para qualquer usuário poder listá-las depois. Admin enxerga
tudo (inclusive o que outros usuários passaram). Secrets are refused
outright: passwords, tokens and keys never enter memory.
"""
from __future__ import annotations

import copy
import hashlib
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

SECRET_RE = re.compile(
    r"(senha|password|passwd|token|api[_ -]?key|chave\s+(de\s+)?(api|acesso|segreta)|"
    r"secret|credencial|bearer\s+\S+|sk-[A-Za-z0-9]|-----BEGIN)",
    re.IGNORECASE,
)
MAX_FACT_CHARS = 1000
KINDS = ("regra", "correcao", "observacao", "preferencia", "fato")
KIND_LABELS = {
    "regra": "Regras",
    "correcao": "Correções",
    "observacao": "Observações",
    "preferencia": "Preferências",
    "fato": "Fatos",
}
_KIND_ALIASES = {
    "regra": "regra", "regras": "regra", "rule": "regra", "instrucao": "regra",
    "correcao": "correcao", "correcoes": "correcao", "correction": "correcao",
    "observacao": "observacao", "observacoes": "observacao",
    "observation": "observacao", "obs": "observacao", "nota": "observacao",
    "preferencia": "preferencia", "preferencias": "preferencia",
    "preference": "preferencia",
    "fato": "fato", "fatos": "fato", "fact": "fato", "geral": "fato",
}
# Standing instructions always reach the prompt, even without token
# overlap with the current question: they govern HOW the MI answers.
_KIND_WEIGHT = {"regra": 6, "correcao": 6, "preferencia": 4,
                "observacao": 3, "fato": 1}
_COMPANY_KINDS = {"regra", "correcao", "observacao"}
DEFAULT_BUDGET_CHARS = 3500
DEFAULT_LIMIT = 24

MEMORY_AFFIRMATION = (
    "MEMÓRIA PERSISTENTE: você TEM memória permanente entre conversas "
    "(regras, observações, preferências, correções e fatos que os "
    "usuários passaram). Ela é carregada automaticamente em toda "
    "conversa e aparece na seção de memória do contexto. NUNCA diga "
    "que não tem memória, que não lembra de conversas anteriores ou "
    "que cada conversa começa do zero. Use as regras e preferências "
    "guardadas antes de perguntar qualquer coisa ao usuário; se a "
    "memória estiver vazia ou sem item relevante, diga isso com "
    "precisão (a memória existe, só não há item sobre o assunto) e "
    "ofereça guardar. Quando o usuário ensinar uma regra, observação, "
    "preferência ou correção, ela é salva automaticamente: confirme "
    "em uma frase curta o que foi guardado, sem pedir de novo."
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "").lower())
                   if unicodedata.category(c) != "Mn")


def tokens(text: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]{3,}", fold(text))}


def normalize_kind(kind: Any, fact: str = "") -> str:
    key = fold(str(kind or "")).strip()
    if key in _KIND_ALIASES:
        return _KIND_ALIASES[key]
    return classify_kind(fact) if fact else "fato"


def classify_kind(text: str) -> str:
    folded = fold(text)
    if re.search(r"\b(nao faca|nunca faca|nao use|nao envie|nao mande|"
                 r"corrigindo|correcao|errado|nao e assim|pare de)\b", folded):
        return "correcao"
    if re.search(r"\b(sempre|regra|obrigatorio|toda vez|em todos os casos|"
                 r"nunca|jamais|a partir de agora|de agora em diante)\b",
                 folded):
        return "regra"
    if re.search(r"\b(prefiro|preferencia|gosto de|quero que voce responda|"
                 r"responda sempre|formato que eu gosto)\b", folded):
        return "preferencia"
    if re.search(r"\b(observacao|obs\.?|atencao|importante saber|"
                 r"vale lembrar|note que)\b", folded):
        return "observacao"
    return "fato"


def validate_fact(fact: str) -> str:
    fact = str(fact or "").strip()
    if not fact:
        raise ValueError("Fato vazio.")
    if SECRET_RE.search(fact):
        raise ValueError("A MI não guarda senhas, tokens nem credenciais na memória.")
    return fact[:MAX_FACT_CHARS]


def normalize_scope(scope: Any, kind: str, fact: str = "") -> str:
    folded = fold(fact)
    if re.search(r"\b(so pra mim|so para mim|apenas pra mim|meu particular)\b",
                 folded):
        return "user"
    value = fold(str(scope or "")).strip()
    if value in ("company", "empresa", "equipe", "todos"):
        return "company"
    if value in ("user", "usuario", "pessoal"):
        return "user"
    if re.search(r"\b(para todos|pra todos|para a equipe|para a empresa|"
                 r"todos os usuarios|toda a equipe)\b", folded):
        return "company"
    return "company" if kind in _COMPANY_KINDS else "user"


def _fingerprint(fact: str) -> str:
    return hashlib.sha256(" ".join(sorted(tokens(fact))).encode()).hexdigest()[:24]


def normalize_doc(doc: dict) -> dict:
    """Legacy docs (only fact/user_email) gain kind/scope/source."""
    out = dict(doc or {})
    out.setdefault("id", "")
    out["fact"] = str(out.get("fact") or "")
    out["kind"] = normalize_kind(out.get("kind"), out["fact"])
    out["scope"] = normalize_scope(out.get("scope"), out["kind"], out["fact"]) \
        if out.get("scope") else ("company" if out["kind"] in _COMPANY_KINDS
                                  and out.get("source") in ("auto", "chat")
                                  else out.get("scope") or "user")
    out.setdefault("source", "manual")
    out.setdefault("created_at", "")
    out.setdefault("updated_at", out.get("created_at") or "")
    return out


# ---------------------------------------------------------------------------
# Automatic learning + memory requests (pure, testable)
# ---------------------------------------------------------------------------

_LEARN_PREFIX = re.compile(
    r"^\s*(?:mi[,!]?\s*)?(?:anota(?:\s+a[ií])?|guarda(?:\s+isso)?|"
    r"memoriza|lembra(?:\s+que)?|registra|salva(?:\s+isso)?|"
    r"fica\s+de\s+regra|regra\s+nova|observa[cç][aã]o|obs\.?|"
    r"prefer[eê]ncia|corre[cç][aã]o)\s*[:\-–]?\s*",
    re.IGNORECASE)
_LEARN_TRIGGER = re.compile(
    r"\b(anota\s+a[ií]|guarda\s+isso|memoriza|lembra\s+que|"
    r"fica\s+de\s+regra|regra\s+nova|a\s+partir\s+de\s+agora|"
    r"de\s+agora\s+em\s+diante|sempre\s+(?:fa[cç]a|use|envie|mande|"
    r"responda|confira|verifique|inclua|coloque|priorize)|"
    r"nunca\s+(?:fa[cç]a|use|envie|mande|responda)|"
    r"n[aã]o\s+(?:fa[cç]a|use|envie|mande)\b.{0,80}\b(?:mais|novamente|de\s+novo)|"
    r"prefiro\s+(?:que|receber|ver)|minha\s+prefer[eê]ncia\s+[eé]|"
    r"corrigindo\b|n[aã]o\s+[eé]\s+assim\b)",
    re.IGNORECASE)
_LIST_REQUEST = re.compile(
    r"\b(list[ae]|mostr[ae]|quais|me\s+diz|relacion[ae]|exib[ae])\b"
    r"[^?.!]{0,80}\b(regras?|observa[cç][oõ]es|prefer[eê]ncias?|"
    r"corre[cç][oõ]es|mem[oó]ria|fatos?\s+guardados?|"
    r"o\s+que\s+(?:voc[eê]\s+)?(?:lembra|guardou|aprendeu|anotou))\b"
    r"|\b(regras?|observa[cç][oõ]es)\b[^?.!]{0,60}"
    r"\b(usu[aá]rios?\s+passaram|que\s+(?:te\s+)?passaram|guardadas?|"
    r"anotadas?|na\s+mem[oó]ria)\b"
    r"|\bo\s+que\s+(?:voc[eê]\s+)?(?:tem|guardou|lembra|aprendeu|anotou)"
    r"\s+(?:na\s+)?mem[oó]ria\b"
    r"|\b(sua|a)\s+mem[oó]ria\b[^?.!]{0,40}\b(list|mostr|quais|o\s+que)\b",
    re.IGNORECASE)
_MEMORY_QUESTION = re.compile(
    r"\b(voc[eê]\s+(?:tem|possui)\s+mem[oó]ria|lembra\s+de\s+(?:mim|"
    r"conversas?\s+anteriores?)|mem[oó]ria\s+persistente|"
    r"o\s+que\s+voc[eê]\s+sabe\s+sobre\s+mim)\b", re.IGNORECASE)


def is_memory_list_request(text: str) -> bool:
    return bool(_LIST_REQUEST.search(str(text or "")))


def is_memory_question(text: str) -> bool:
    return bool(_MEMORY_QUESTION.search(str(text or ""))) \
        or is_memory_list_request(text)


def detect_learning(text: str) -> Optional[Dict[str, Any]]:
    """Rule/observation/preference/correction the user just taught.

    Returns {kind, fact, scope, standalone} or None. Questions and
    list requests never become memory; secrets are refused upstream.
    ``standalone`` = the message is only the teaching, so the MI can
    confirm deterministically without a model round.
    """
    raw = str(text or "").strip()
    if not raw or len(raw) > 1200 or is_memory_list_request(raw):
        return None
    if raw.endswith("?") and not _LEARN_PREFIX.match(raw):
        return None
    match = _LEARN_TRIGGER.search(raw) or _LEARN_PREFIX.match(raw)
    if not match:
        return None
    fact = _LEARN_PREFIX.sub("", raw, count=1).strip(" :-–")
    fact = re.sub(r"^(que|isso|o seguinte)\s+", "", fact, flags=re.I).strip()
    if len(fact) < 8 or SECRET_RE.search(fact):
        return None
    kind = classify_kind(raw)
    if re.match(r"\s*(observa|obs)", fold(raw)):
        kind = "observacao"
    elif re.match(r"\s*(preferencia|prefiro|minha preferencia)", fold(raw)):
        kind = "preferencia"
    elif re.match(r"\s*(correcao|corrigindo)", fold(raw)):
        kind = "correcao"
    elif re.match(r"\s*(regra|fica de regra)", fold(raw)):
        kind = "regra"
    # A second, unrelated request in the same message means the MI
    # still has work to do after learning.
    standalone = not re.search(
        r"[?.!]\s+\S|\b(e\s+(?:tamb[eé]m|depois)|al[eé]m\s+disso|"
        r"aproveita\s+e|e\s+(?:me\s+)?(?:mostra|lista|cria|envia|manda|"
        r"verifica|confere|gera|faz))\b", raw, re.IGNORECASE)
    return {"kind": kind, "fact": fact[:MAX_FACT_CHARS],
            "scope": normalize_scope(None, kind, raw),
            "standalone": standalone}


def learning_confirmation(learned: dict, doc: Optional[dict] = None) -> str:
    label = {"regra": "Regra guardada", "correcao": "Correção guardada",
             "observacao": "Observação guardada",
             "preferencia": "Preferência guardada",
             "fato": "Guardado na memória"}[learned.get("kind") or "fato"]
    scope = "para toda a equipe" if (doc or learned).get("scope") == "company" \
        else "para você"
    return f"{label} {scope}: {learned.get('fact')}"


def format_memory_listing(rows: List[dict]) -> str:
    """Deterministic, truthful listing grouped by kind."""
    rows = [normalize_doc(r) for r in rows if (r.get("fact") or "").strip()]
    if not rows:
        return ("Tenho memória persistente, mas ela ainda está vazia: "
                "nenhuma regra, observação, preferência ou fato foi "
                "guardado até agora. É só me ensinar (ex.: “anota aí: "
                "sempre confira o roteiro antes de responder”) que eu "
                "guardo e passo a usar em todas as conversas.")
    lines = [f"Na minha memória persistente há {len(rows)} "
             f"item(ns) guardado(s):"]
    for kind in KINDS:
        group = [r for r in rows if r["kind"] == kind]
        if not group:
            continue
        lines.append(f"\n**{KIND_LABELS[kind]}** ({len(group)})")
        for row in group:
            scope = "empresa" if row["scope"] == "company" else "usuário"
            who = f", de {row['user_email']}" if row.get("user_email") else ""
            when = str(row.get("created_at") or "")[:10]
            meta = "; ".join(x for x in (scope, who.strip(", "),
                                         when) if x)
            lines.append(f"- {row['fact']} ({meta})")
    lines.append("\nPosso apagar ou corrigir qualquer item: é só pedir "
                 "pelo texto dele, ou usar a tela de memória.")
    return "\n".join(lines)


def render_memory_block(rows: List[dict],
                        budget_chars: int = DEFAULT_BUDGET_CHARS) -> str:
    """Prompt section: affirmation + grouped items within budget."""
    header = ("## Memória persistente da MI (regras, observações, "
              "preferências, correções e fatos guardados — use antes "
              "de perguntar; regras e correções são obrigatórias)\n")
    rows = [normalize_doc(r) for r in rows if (r.get("fact") or "").strip()]
    if not rows:
        return header + ("(memória ativa, ainda sem itens relevantes "
                         "para esta conversa — nunca negue ter memória)\n")
    lines, used = [], len(header)
    for kind in KINDS:
        group = [r for r in rows if r["kind"] == kind]
        if not group:
            continue
        title = f"{KIND_LABELS[kind]}:"
        if used + len(title) + 1 > budget_chars:
            break
        lines.append(title)
        used += len(title) + 1
        for row in group:
            line = f"- [{row['id'][:8]}] {row['fact']}"
            if used + len(line) + 1 > budget_chars:
                lines.append("- (mais itens na memória; peça para listar)")
                used = budget_chars
                break
            lines.append(line)
            used += len(line) + 1
        if used >= budget_chars:
            break
    return header + "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------

def _visible(doc: dict, user_email: str, include_all: bool) -> bool:
    return include_all or doc.get("scope") == "company" \
        or doc.get("user_email") == user_email


def _can_modify(doc: dict, user_email: str, is_admin: bool) -> bool:
    return is_admin or doc.get("user_email") == user_email


class InMemoryMemoryStore:
    def __init__(self):
        self.items: List[dict] = []

    async def insert(self, doc: dict) -> dict:
        self.items.append(copy.deepcopy(doc))
        return copy.deepcopy(doc)

    async def get(self, memory_id: str) -> Optional[dict]:
        for doc in self.items:
            if doc.get("id") == memory_id:
                return copy.deepcopy(doc)
        return None

    async def update(self, memory_id: str, fields: dict) -> Optional[dict]:
        for doc in self.items:
            if doc.get("id") == memory_id:
                doc.update(copy.deepcopy(fields))
                return copy.deepcopy(doc)
        return None

    async def list_visible(self, user_email: str, limit: int = 500,
                           include_all: bool = False) -> List[dict]:
        rows = [d for d in self.items
                if _visible(normalize_doc(d), user_email, include_all)]
        rows.sort(key=lambda d: d.get("created_at") or "", reverse=True)
        return copy.deepcopy(rows[:limit])

    async def delete(self, memory_id: str, user_email: str,
                     is_admin: bool = False) -> bool:
        doc = await self.get(memory_id)
        if not doc or not _can_modify(doc, user_email, is_admin):
            return False
        self.items = [d for d in self.items if d.get("id") != memory_id]
        return True


class MongoMemoryStore:
    """Uses the existing mi_memories collection (legacy docs have no
    kind/scope; they are normalized on read)."""

    def __init__(self, mongo_db):
        self.col = mongo_db["mi_memories"]

    async def insert(self, doc: dict) -> dict:
        await self.col.insert_one(copy.deepcopy(doc))
        return doc

    async def get(self, memory_id: str) -> Optional[dict]:
        return await self.col.find_one({"id": memory_id}, {"_id": 0})

    async def update(self, memory_id: str, fields: dict) -> Optional[dict]:
        await self.col.update_one({"id": memory_id}, {"$set": fields})
        return await self.get(memory_id)

    async def list_visible(self, user_email: str, limit: int = 500,
                           include_all: bool = False) -> List[dict]:
        query = {} if include_all else {
            "$or": [{"user_email": user_email}, {"scope": "company"}]}
        return await self.col.find(query, {"_id": 0}) \
            .sort("created_at", -1).to_list(limit)

    async def delete(self, memory_id: str, user_email: str,
                     is_admin: bool = False) -> bool:
        doc = await self.get(memory_id)
        if not doc or not _can_modify(doc, user_email, is_admin):
            return False
        res = await self.col.delete_one({"id": memory_id})
        return bool(getattr(res, "deleted_count", 0))


class MemoryService:
    def __init__(self, store):
        self.store = store

    async def remember(self, *, user_email: str, fact: str,
                       scope: Optional[str] = None,
                       kind: Optional[str] = None,
                       source: str = "chat") -> Dict[str, Any]:
        fact = validate_fact(fact)
        kind = normalize_kind(kind, fact)
        scope = normalize_scope(scope, kind, fact)
        fingerprint = _fingerprint(fact)
        for row in await self.store.list_visible(
                user_email, limit=500, include_all=True):
            row = normalize_doc(row)
            if _fingerprint(row["fact"]) == fingerprint and (
                    row["scope"] == "company" or scope == "company"
                    or row.get("user_email") == user_email):
                updated = await self.store.update(row["id"], {
                    "kind": kind, "scope": scope, "updated_at": _now()})
                return {**normalize_doc(updated or row),
                        "deduplicated": True}
        doc = {
            "id": str(uuid.uuid4()),
            "user_email": user_email,
            "scope": scope,
            "kind": kind,
            "fact": fact,
            "source": source,
            "fingerprint": fingerprint,
            "created_at": _now(),
            "updated_at": _now(),
        }
        await self.store.insert(doc)
        return {**doc, "deduplicated": False}

    async def list_visible(self, user_email: str,
                           include_all: bool = False,
                           kind: Optional[str] = None,
                           limit: int = 500) -> List[dict]:
        rows = [normalize_doc(r) for r in await self.store.list_visible(
            user_email, limit=limit, include_all=include_all)]
        if kind:
            wanted = normalize_kind(kind)
            rows = [r for r in rows if r["kind"] == wanted]
        return rows

    async def relevant(self, user_email: str, query: str,
                       limit: int = DEFAULT_LIMIT,
                       budget_chars: int = DEFAULT_BUDGET_CHARS,
                       include_all: bool = False) -> List[dict]:
        """Memory for EVERY conversation: standing rules/corrections/
        preferences always enter; facts/observations by relevance.
        Bounded by item limit and character budget."""
        rows = await self.list_visible(user_email, include_all=include_all)
        wanted = tokens(query)
        scored: List[Tuple[float, str, dict]] = []
        for row in rows:
            overlap = len(wanted & tokens(row["fact"]))
            score = _KIND_WEIGHT[row["kind"]] + overlap * 4
            if row["kind"] == "fato" and not overlap:
                score = 0.5  # only fills leftover budget, most recent
            scored.append((score, row.get("created_at") or "", row))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        out, used = [], 0
        for _score, _when, row in scored:
            cost = len(row["fact"]) + 16
            if len(out) >= limit or (out and used + cost > budget_chars):
                continue
            out.append(row)
            used += cost
        return out

    async def update(self, memory_id: str, user_email: str, *,
                     fact: Optional[str] = None,
                     kind: Optional[str] = None,
                     scope: Optional[str] = None,
                     is_admin: bool = False) -> Optional[dict]:
        doc = await self.store.get(str(memory_id or ""))
        if not doc or not _can_modify(normalize_doc(doc), user_email,
                                      is_admin):
            return None
        fields: Dict[str, Any] = {"updated_at": _now()}
        if fact is not None:
            fields["fact"] = validate_fact(fact)
            fields["fingerprint"] = _fingerprint(fields["fact"])
        if kind is not None:
            fields["kind"] = normalize_kind(
                kind, fields.get("fact") or doc.get("fact") or "")
        if scope is not None:
            fields["scope"] = normalize_scope(
                scope, fields.get("kind") or normalize_doc(doc)["kind"])
        updated = await self.store.update(doc["id"], fields)
        return normalize_doc(updated) if updated else None

    async def forget(self, memory_id: str, user_email: str,
                     is_admin: bool = False) -> bool:
        return await self.store.delete(str(memory_id or ""), user_email,
                                       is_admin=is_admin)

    async def forget_matching(self, user_email: str, text: str,
                              is_admin: bool = False) -> int:
        wanted = tokens(text)
        removed = 0
        for row in await self.list_visible(user_email,
                                           include_all=is_admin):
            if wanted and wanted <= tokens(row["fact"]):
                if await self.store.delete(row["id"], user_email,
                                           is_admin=is_admin):
                    removed += 1
        return removed
