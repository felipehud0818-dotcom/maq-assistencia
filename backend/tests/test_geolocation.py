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
