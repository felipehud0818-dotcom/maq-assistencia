"""Busca tolerante de ordens de serviço.

A busca antiga era `ilike` da frase inteira: sensível a acento, à ordem
dos termos e a erro de grafia ("igarape" não achava "Igarapé", "airton
sena" não achava "Ayrton Senna"). Aqui a normalização ignora acentos e
caixa nos dois sentidos, canoniza grafias equivalentes (y→i, letra
dobrada), aceita termos fora de ordem casando em campos diferentes e
tolera erro de grafia por similaridade com limiar seguro. Ranking:
exato > início de palavra > trecho > fuzzy, com número de OS e telefone
priorizados.

Candidatos vêm do banco por padrões amplos (candidate_patterns); a
precisão final é deste módulo, então resultado irrelevante não inunda a
lista. Migração opcional com unaccent/pg_trgm em
migrations/os_search_normalized.sql acelera a etapa de candidatos quando
aplicada no Supabase; sem ela, este fallback funciona igual.
"""
import difflib
import re
import unicodedata
from typing import Dict, List, Optional

# Campo -> peso. Cliente/OS/telefone são o que o usuário procura; técnico
# casa, mas ranqueia abaixo de cliente (buscar "felipe" é o cliente).
FIELD_WEIGHTS = {
    "os_number": 100, "customer_name": 90, "phone1": 85, "phone2": 80,
    "landline": 75, "address": 70, "neighborhood": 65, "city": 65,
    "number": 60, "cep": 60, "product": 55, "brand": 55, "model": 55,
    "serial_number": 50, "email": 45, "status": 40, "service_type": 40,
    "technician": 35, "reported_defect": 25, "observations": 20,
    "reference_point": 20, "batch": 20, "state": 30, "complement": 15,
}
SEARCH_FIELDS = list(FIELD_WEIGHTS)


def normalize(s) -> str:
    """Minúsculas, sem acentos, sem pontuação, espaços colapsados."""
    txt = "".join(c for c in unicodedata.normalize("NFD", str(s or "").lower())
                  if unicodedata.category(c) != "Mn")
    return " ".join(re.sub(r"[^a-z0-9\s]", " ", txt).split())


def canon(s) -> str:
    """Grafia canônica: 'Ayrton Senna' e 'Airton Sena' viram o mesmo."""
    txt = normalize(s).replace("ph", "f").replace("y", "i")
    return re.sub(r"(.)\1+", r"\1", txt)


def digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def terms(query: str) -> List[str]:
    return [t for t in normalize(query).split() if t]


def _fuzzy_threshold(term: str) -> float:
    if len(term) <= 3:
        return 1.01  # curto demais: só exato/prefixo, senão inunda
    if len(term) <= 5:
        return 0.8
    return 0.78


def _term_field_score(term: str, value: str, field: str) -> float:
    """0 = não casa. Escala: exato 10, palavra 8, prefixo 6, trecho 4, fuzzy 2-3."""
    if not value:
        return 0.0
    # Número de OS e telefone: dígitos, exato/parcial priorizado.
    if field in ("os_number", "phone1", "phone2", "landline", "cep", "serial_number"):
        dterm, dval = digits(term), digits(value)
        if dterm and dval:
            if dval == dterm:
                return 12.0
            if dval.startswith(dterm):
                return 9.0
            if dterm in dval:
                return 7.0
            if field in ("os_number", "phone1", "phone2", "landline"):
                return 0.0
    norm, can = normalize(value), canon(value)
    cterm = canon(term)
    if norm == term or can == cterm:
        return 10.0
    words, cwords = norm.split(), can.split()
    if term in words or cterm in cwords:
        return 8.0
    if any(w.startswith(term) for w in words) or any(w.startswith(cterm) for w in cwords):
        return 6.0
    if term in norm or cterm in can:
        return 4.0
    # Erro de grafia: melhor palavra do campo acima do limiar seguro.
    best = 0.0
    for w in cwords:
        if abs(len(w) - len(cterm)) > 2:
            continue
        ratio = difflib.SequenceMatcher(None, cterm, w).ratio()
        if ratio >= _fuzzy_threshold(cterm):
            best = max(best, ratio)
    return 3.0 * best if best else 0.0


def score_order(order: dict, query: str) -> Optional[float]:
    """Score da OS para a busca, ou None se algum termo não casar em
    nenhum campo (todos os termos precisam casar, em qualquer ordem e
    em campos diferentes: 'igarape airton 186' acha a OS do endereço)."""
    qterms = terms(query)
    if not qterms:
        return 0.0
    total = 0.0
    for term in qterms:
        best = 0.0
        for field, weight in FIELD_WEIGHTS.items():
            s = _term_field_score(term, str(order.get(field) or ""), field)
            if s:
                best = max(best, s * weight)
        if not best:
            return None
        total += best
    # Frase inteira presente num campo: bônus de precisão.
    phrase, cphrase = normalize(query), canon(query)
    for field, weight in FIELD_WEIGHTS.items():
        value = str(order.get(field) or "")
        if phrase and (phrase in normalize(value) or cphrase in canon(value)):
            total += weight * 2
            break
    return total


def rank_orders(orders: List[dict], query: str) -> List[dict]:
    """Filtra e ordena por relevância; empate mantém a ordem de entrada
    (quem chama pré-ordena por recência)."""
    scored = []
    for o in orders:
        s = score_order(o, query)
        if s is not None:
            scored.append((s, o))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [o for _, o in scored]


def candidate_patterns(query: str) -> List[str]:
    """Padrões amplos para o ilike de candidatos no banco: termo sem
    acento, grafia canônica e pontas do termo (o trecho antes/depois do
    acento ou do erro de grafia casa no banco; a precisão é do score).
    Ex.: 'igarape' -> igarape/igar/rape ('igar' casa 'Igarapé');
    'airton' -> airton/airt/rton ('rton' casa 'Ayrton')."""
    patterns: List[str] = []
    for term in terms(query):
        cterm = canon(term)
        cands = [term, cterm]
        if len(cterm) >= 5:
            cands += [cterm[:4], cterm[-4:]]
        for c in cands:
            c = re.sub(r"[^a-z0-9]", "", c)
            if len(c) >= 3 and c not in patterns:
                patterns.append(c)
    return patterns[:24]


def candidate_or_clause(query: str, fields: Optional[List[str]] = None) -> str:
    """Cláusula `or=(...)` do PostgREST com os padrões de candidatos."""
    fields = fields or SEARCH_FIELDS
    parts = []
    for pat in candidate_patterns(query):
        for f in fields:
            parts.append(f"{f}.ilike.*{pat}*")
    return ",".join(parts)
