"""Diagnóstico do 403 do Telecontrol na nuvem: classificação da causa
provável, sanitização (nunca cookie/token/conta) e sonda comparativa.
Exemplo do Felipe: portal posvenda.telecontrol.com.br recusando o
worker com 403 em todas as tentativas."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mi_block_diagnosis as diag

BLOCKED = {
    "url": "https://posvenda.telecontrol.com.br/assist/?session=abc123",
    "final_url": "https://posvenda.telecontrol.com.br/assist/?token=xyz",
    "title": "403 Forbidden",
    "text": "403 Forbidden. Access denied. token=segredo123 "
            "contato felipe@exemplo.com",
    "http_status": 403, "elements": [],
    "response_headers": {
        "Server": "cloudflare", "CF-Ray": "abc123-GRU",
        "Content-Type": "text/html", "Set-Cookie": "sessao=segredo",
        "Authorization": "Bearer segredo",
    },
}


def test_sanitizacao_nunca_expoe_segredo():
    d = diag.build_diagnosis(BLOCKED, egress_ip="203.0.113.7",
                             region="us-east")
    assert "segredo" not in str(d)
    assert "felipe@exemplo.com" not in str(d)
    assert "session=" not in d["final_url"]
    assert "token=" not in d["final_url"]
    assert d["headers"] == {"server": "cloudflare", "cf-ray": "abc123-GRU",
                            "content-type": "text/html"}
    text = diag.format_diagnosis(d)
    assert "segredo" not in text
    assert "203.0.113.7" in text
    assert "us-east" in text


def test_classifica_bloqueio_ip_datacenter():
    d = diag.build_diagnosis(BLOCKED)
    assert d["cause"] == "bloqueio_ip_datacenter"
    assert "IP/datacenter" in d["cause_label"]
    assert any("cf-ray" in e for e in d["evidence"])


def test_comparacao_backend_responde_so_nuvem_recusada():
    d = diag.build_diagnosis(
        BLOCKED, backend_probe={"http_status": 200,
                                "final_url": BLOCKED["url"],
                                "headers": {"server": "Apache"}})
    assert d["cause"] == "bloqueio_ip_datacenter"
    assert "backend" in d["cause_label"]
    assert "específica do endereço da nuvem" in diag.format_diagnosis(d)


def test_comparacao_backend_tambem_403():
    d = diag.build_diagnosis(
        BLOCKED, backend_probe={"http_status": 403, "headers": {}})
    assert any("também recebeu 403" in e for e in d["evidence"])
    assert "recusa servidor em geral" in diag.format_diagnosis(d)


def test_classifica_captcha_sessao_e_caminho():
    captcha = diag.build_diagnosis({
        "url": "https://posvenda.telecontrol.com.br/assist/",
        "title": "Just a moment...",
        "text": "Checking your browser. Verify you are human.",
        "http_status": 403, "elements": []})
    assert captcha["cause"] == "desafio_anti_bot"
    assert captcha["signals"]["captcha_or_challenge"] is True

    sessao = diag.build_diagnosis({
        "url": "https://posvenda.telecontrol.com.br/login",
        "title": "Login", "text": "Sessão expirada. Faça login novamente.",
        "http_status": 403,
        "elements": [{"type": "password", "name": "Senha"}]})
    assert sessao["cause"] == "sessao_expirada"
    assert sessao["signals"]["login_form"] is True

    caminho = diag.build_diagnosis({
        "url": "https://posvenda.telecontrol.com.br/nao-existe",
        "title": "404 Not Found", "text": "Página não encontrada",
        "http_status": 404, "elements": []})
    assert caminho["cause"] == "caminho_inexistente"

    vazio = diag.build_diagnosis({"url": "https://exemplo.com/",
                                  "title": "", "text": "",
                                  "http_status": None, "elements": []})
    assert vazio["cause"] == "indeterminado"


def test_pick_headers_allowlist_fechada():
    picked = diag.pick_headers({
        "Server": "Apache", "Set-Cookie": "a=b", "X-Custom": "1",
        "Via": "1.1 proxy", "WWW-Authenticate": "Basic"})
    assert picked == {"server": "Apache", "via": "1.1 proxy",
                      "www-authenticate": "Basic"}


def test_egress_ip_por_variavel_e_desligado(monkeypatch):
    import asyncio
    monkeypatch.setenv("MI_CLOUD_EGRESS_IP", "198.51.100.9")
    assert asyncio.run(diag.fetch_egress_ip()) == "198.51.100.9"
    monkeypatch.delenv("MI_CLOUD_EGRESS_IP")
    monkeypatch.setenv("MI_CLOUD_EGRESS_IP_URL", "off")
    assert asyncio.run(diag.fetch_egress_ip()) is None


def test_probe_recusa_nao_https():
    import asyncio
    result = asyncio.run(diag.probe_url("http://posvenda.telecontrol.com.br/"))
    assert result["http_status"] is None
    assert "HTTPS" in result["error"]
