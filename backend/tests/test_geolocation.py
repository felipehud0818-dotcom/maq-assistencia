"""Geolocalização: hash do endereço, invalidação e aprovação (funções puras de routes_module)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET", "test-secret-geo")

import routes_module as rm  # noqa: E402

OS = {"os_number": "1", "address": "Rua Descalvado", "number": "636", "neighborhood": "Renascença",
      "city": "Belo Horizonte", "state": "MG", "cep": "31130-120", "complement": "apto 1"}


def _approved(o, lat=-19.88, lng=-43.94):
    return {**o, "geolocation": {"status": "approved", "lat": lat, "lng": lng,
                                 "address_hash": rm._address_hash(rm._address_parts(o))}}


def test_hash_changes_for_each_identity_field():
    base = rm._address_hash(rm._address_parts(OS))
    for field, val in [("address", "Rua Outra"), ("number", "700"), ("neighborhood", "Centro"),
                       ("city", "Contagem"), ("state", "SP"), ("cep", "30000-000")]:
        assert rm._address_hash(rm._address_parts({**OS, field: val})) != base, field


def test_complement_does_not_change_hash():
    assert rm._address_hash(rm._address_parts(OS)) == rm._address_hash(rm._address_parts({**OS, "complement": "casa 2"}))


def test_validated_coords_only_for_current_address():
    o = _approved(OS)
    assert rm._validated_coords(o) == (-19.88, -43.94)
    moved = {**o, "number": "999"}  # endereço alterado depois da aprovação
    assert rm._validated_coords(moved) is None


def test_rejects_unapproved_and_legacy_coords():
    assert rm._validated_coords({**OS, "lat": -19.8, "lng": -43.9}) is None  # lat/lng legado sem geolocation
    o = _approved(OS)
    o["geolocation"]["status"] = "review"
    assert rm._validated_coords(o) is None


def test_rejects_coords_outside_brazil():
    assert rm._validated_coords(_approved(OS, lat=40.0, lng=-3.0)) is None
    assert rm._validated_coords(_approved(OS, lat=-43.94, lng=-19.88)) is None  # invertido


def _google(number="636", street="Rua Descalvado", ltype="ROOFTOP", cep="31130120", neigh="Renascença"):
    return {"geometry": {"location": {"lat": -19.88, "lng": -43.94}, "location_type": ltype},
            "address_components": [
                {"long_name": number, "types": ["street_number"]},
                {"long_name": street, "types": ["route"]},
                {"long_name": neigh, "types": ["sublocality_level_1"]},
                {"long_name": "Belo Horizonte", "types": ["administrative_area_level_2"]},
                {"long_name": "Minas Gerais", "short_name": "MG", "types": ["administrative_area_level_1"]},
                {"long_name": cep, "types": ["postal_code"]}]}


def test_evaluate_approves_exact_match():
    assert rm._evaluate(rm._address_parts(OS), _google())["status"] == "approved"


def test_evaluate_blocks_number_street_and_precision():
    parts = rm._address_parts(OS)
    assert "numero_divergente" in rm._evaluate(parts, _google(number="10"))["reasons"]
    assert "logradouro_divergente" in rm._evaluate(parts, _google(street="Avenida Amazonas"))["reasons"]
    assert rm._evaluate(parts, _google(ltype="APPROXIMATE"))["status"] == "blocked"


def test_evaluate_approves_strong_match_despite_cep_neighborhood():
    # ROOFTOP + rua/número/cidade/UF exatos: bairro/CEP divergentes não
    # seguram mais a validação (Telecontrol nem sempre traz CEP e o nome
    # do bairro do Google diverge do cadastro).
    assert rm._evaluate(rm._address_parts(OS), _google(cep="30000000", neigh="Centro"))["status"] == "approved"


def test_evaluate_still_reviews_interpolated_without_cep():
    r = rm._evaluate(rm._address_parts({**OS, "cep": ""}),
                     _google(ltype="RANGE_INTERPOLATED", cep="30000000", neigh="Centro"))
    assert r["status"] == "review"


def test_clean_number_variants():
    assert rm._address_parts({**OS, "number": "636 apto 1"})["number"] == "636"
    assert rm._address_parts({**OS, "number": "S/N", "address": "Rua Descalvado, 636"})["number"] == "636"
    assert rm._address_parts({**OS, "number": "S/N"})["number"] == ""
    assert "numero" in rm._missing_fields(rm._address_parts({**OS, "number": "S/N"}))


def test_recalc_bypasses_failure_cache():
    import asyncio
    parts = rm._address_parts(OS)
    rm._fail_set(rm._address_hash(parts), {"status": "review", "reasons": ["x"]})
    try:
        # use_cache=False ("Validar agora") não pode devolver a falha em cache;
        # sem chave de API ele tenta de novo e retorna erro transitório.
        old = rm.os.environ.pop("GOOGLE_MAPS_API_KEY", None)
        try:
            class FakeDB:
                class geocode_cache:
                    @staticmethod
                    async def find_one(*a, **k):
                        return None
            res = asyncio.run(rm._geocode_os(FakeDB(), OS, use_cache=False))
            assert res["status"] == "error" and res["reasons"] == ["api_key_ausente"]
            res2 = asyncio.run(rm._geocode_os(FakeDB(), OS, use_cache=True))
            assert res2["status"] == "review"
        finally:
            if old is not None:
                rm.os.environ["GOOGLE_MAPS_API_KEY"] = old
    finally:
        rm._geo_fail.pop(rm._address_hash(parts), None)


def test_placeholder_city_treated_as_absent():
    # Regressão: scraper gravava city="não capturado" e isso entrava na
    # consulta e na comparação como se fosse a cidade.
    for bad in ("não capturado", "Não Capturada", "n/a", "desconhecido", ""):
        parts = rm._address_parts({**OS, "city": bad})
        assert parts["city"] == "", bad
        assert "cidade" not in rm._missing_fields(parts)  # bairro/UF/CEP dão evidência
    assert rm._address_parts({**OS, "city": "Belo Horizonte - MG", "state": ""})["state"] == "MG"
    assert "não capturado" not in rm._os_address({**OS, "city": "não capturado"})


def test_evaluate_approves_inferred_city_with_evidence():
    # Exemplo do Felipe: Rua Descalvado 636, Renascença, sem cidade capturada.
    parts = rm._address_parts({**OS, "city": "não capturado"})
    r = rm._evaluate(parts, _google())
    assert r["status"] == "approved", r
    assert r["detected_city"] == "Belo Horizonte" and r["detected_state"] == "MG"


def test_evaluate_no_city_no_evidence_goes_to_review():
    # Rua homônima sem bairro/CEP/UF conferindo: não aprova no escuro.
    parts = rm._address_parts({**OS, "city": "não capturado", "state": "", "cep": "",
                               "neighborhood": "Renascença"})
    r = rm._evaluate(parts, _google(neigh="Centro", cep="30000000"))
    assert r["status"] == "review"
    assert "cidade_nao_capturada_sem_evidencia" in r["reasons"]
    # Interpolado sem cidade também não aprova só com bairro.
    parts2 = rm._address_parts({**OS, "city": "", "cep": ""})
    r2 = rm._evaluate(parts2, _google(ltype="RANGE_INTERPOLATED", cep="30000000"))
    assert r2["status"] == "review"


def test_geocode_query_omits_placeholder_and_fills_city():
    import asyncio, json
    captured = {}

    class FakeResp:
        def json(self):
            return {"status": "OK", "results": [_google()]}

    class FakeHTTP:
        async def get(self, url, params=None, timeout=None):
            captured.update(params or {})
            return FakeResp()

    class FakeColl:
        async def find_one(self, *a, **k):
            return None
        async def insert_one(self, doc):
            captured.setdefault("inserts", []).append(doc)
        async def update_one(self, *a, **k):
            return None

    class FakeDB:
        geocode_cache = FakeColl()
        geocode_audit = FakeColl()

    old_http, old_key = rm._http, rm.os.environ.get("GOOGLE_MAPS_API_KEY")
    rm._http = lambda: FakeHTTP()
    rm.os.environ["GOOGLE_MAPS_API_KEY"] = "test-key"
    try:
        res = asyncio.run(rm._geocode_os(FakeDB(), {**OS, "city": "não capturado"}, use_cache=False))
    finally:
        rm._http = old_http
        if old_key is None:
            rm.os.environ.pop("GOOGLE_MAPS_API_KEY", None)
        else:
            rm.os.environ["GOOGLE_MAPS_API_KEY"] = old_key
    assert "não capturado" not in captured["address"]
    assert res["status"] == "approved", res
    assert res["fill_city"] == "Belo Horizonte"
    # Hash já com a cidade preenchida: gravar a cidade não invalida a aprovação.
    filled = {**OS, "city": res["fill_city"]}
    assert res["address_hash"] == rm._address_hash(rm._address_parts(filled))


def test_scraper_city_capture_helpers():
    import telecontrol_scraper as ts
    assert ts.clean_capture("não capturado") == ""
    assert ts.clean_capture(" Belo Horizonte ") == "Belo Horizonte"
    assert ts.parse_city_state("Belo Horizonte - MG") == ("Belo Horizonte", "MG")
    assert ts.parse_city_state("Contagem/MG") == ("Contagem", "MG")
    assert ts.parse_city_state("não capturado") == ("", "")


# ─── Caso real OS 73452069 (Felipe, 25/12/2026) ─────────────────────────────
# Cadastro: "Avenida Airton Sena, 186, Cidade Nova, Igarape". No Google Maps
# o ponto está certo ("Av. Ayrton Senna, 186 - Cidade Nova, Igarapé - MG"),
# mas o roteiro mostrava só tooltip "localização não validada", sem ação.
OS_73452069 = {"os_number": "73452069", "address": "Avenida Airton Sena", "number": "186",
               "neighborhood": "Cidade Nova", "city": "Igarape", "state": "MG", "cep": ""}


def _google_igarape(ltype="RANGE_INTERPOLATED", number="186", neigh="Cidade Nova",
                    street="Avenida Ayrton Senna", partial=True):
    comps = [{"long_name": street, "types": ["route"]},
             {"long_name": neigh, "types": ["sublocality_level_1"]},
             {"long_name": "Igarapé", "types": ["administrative_area_level_2"]},
             {"long_name": "Minas Gerais", "short_name": "MG",
              "types": ["administrative_area_level_1"]},
             {"long_name": "32900-000", "types": ["postal_code"]}]
    if number:
        comps.insert(0, {"long_name": number, "types": ["street_number"]})
    return {"geometry": {"location": {"lat": -20.0706, "lng": -44.3003}, "location_type": ltype},
            "formatted_address": "Av. Ayrton Senna, 186 - Cidade Nova, Igarapé - MG, 32900-000, Brasil",
            "partial_match": partial, "address_components": comps}


def test_os_73452069_airton_sena_igarape_approves():
    parts = rm._address_parts(OS_73452069)
    for ltype in ("ROOFTOP", "RANGE_INTERPOLATED", "GEOMETRIC_CENTER"):
        r = rm._evaluate(parts, _google_igarape(ltype=ltype))
        assert r["status"] == "approved", (ltype, r)
    # Número só no endereço formatado (faixa interpolada sem street_number).
    r = rm._evaluate(parts, _google_igarape(number=""))
    assert r["status"] == "approved", r
    # Bairro divergente não bloqueia ROOFTOP forte; interpolado sem CEP e
    # com bairro divergente fica em revisão com motivo específico.
    assert rm._evaluate(parts, _google_igarape(ltype="ROOFTOP", neigh="Centro"))["status"] == "approved"
    r = rm._evaluate(parts, _google_igarape(neigh="Centro"))
    assert r["status"] == "review" and "bairro_divergente" in r["reasons"]
    detail = [d for d in r["reason_details"] if d["code"] == "bairro_divergente"][0]
    assert detail["expected"] == "Cidade Nova" and detail["got"] == "Centro"


def test_street_spelling_canonicalization_is_safe():
    assert rm._street_ratio("Avenida Airton Sena", "Avenida Ayrton Senna") == 1.0
    assert rm._street_ratio("Rua Felipe dos Santos", "Rua Felipe dos Santos") == 1.0
    # Rua diferente de verdade continua divergente (não aprova homônima errada).
    parts = rm._address_parts(OS_73452069)
    r = rm._evaluate(parts, _google_igarape(street="Avenida das Palmeiras"))
    assert r["status"] == "blocked" and "logradouro_divergente" in r["reasons"]
    r = rm._evaluate(parts, _google_igarape(number="999"))
    assert r["status"] == "blocked" and "numero_divergente" in r["reasons"]
    detail = [d for d in r["reason_details"] if d["code"] == "numero_divergente"][0]
    assert detail["expected"] == "186" and detail["got"] == "999"


def test_geometric_center_without_evidence_reviews_not_blocks():
    parts = rm._address_parts({**OS, "cep": ""})
    r = rm._evaluate(parts, _google(ltype="GEOMETRIC_CENTER", cep="30000000", neigh="Centro"))
    assert r["status"] == "review" and "precisao_aproximada" in r["reasons"]
    # Com bairro conferindo, evidência forte aprova.
    r = rm._evaluate(parts, _google(ltype="GEOMETRIC_CENTER", cep="30000000"))
    assert r["status"] == "approved", r
