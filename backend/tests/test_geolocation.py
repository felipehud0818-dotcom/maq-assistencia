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


def test_evaluate_reviews_divergent_cep():
    assert rm._evaluate(rm._address_parts(OS), _google(cep="30000000", neigh="Centro"))["status"] == "review"
