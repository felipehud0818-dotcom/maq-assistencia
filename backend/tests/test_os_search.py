"""Busca de OSs tolerante: acento, grafia, ordem dos termos, ranking."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import os_search as s  # noqa: E402

# Caso real do Felipe: OS 73452069, Avenida Airton Sena, 186, Cidade Nova, Igarape
# (no Google: Av. Ayrton Senna, 186 - Cidade Nova, Igarapé - MG).
OS_73452069 = {"os_number": "73452069", "customer_name": "Maria José", "address": "Avenida Airton Sena",
               "number": "186", "neighborhood": "Cidade Nova", "city": "Igarape", "state": "MG",
               "phone1": "(31) 99988-7766", "product": "Geladeira", "brand": "Hisense",
               "model": "RD-46", "technician": "Carlos", "status": "Aguardando Peças"}
OS_IGARAPE_ACCENT = {**OS_73452069, "os_number": "70000001", "address": "Avenida Ayrton Senna",
                     "city": "Igarapé", "customer_name": "João"}
OTHER = {"os_number": "12345678", "customer_name": "Pedro", "address": "Rua das Flores",
         "number": "10", "neighborhood": "Centro", "city": "Belo Horizonte", "state": "MG",
         "phone1": "(31) 98877-6655", "product": "Lavadora", "brand": "HQ",
         "technician": "Felipe", "status": "Finalizada"}


def _found(query, orders=(OS_73452069, OS_IGARAPE_ACCENT, OTHER)):
    return [o["os_number"] for o in s.rank_orders(list(orders), query)]


def test_accent_both_ways_and_spelling():
    assert "73452069" in _found("igarape")
    assert "70000001" in _found("igarape")          # sem acento acha Igarapé
    assert "73452069" in _found("igarapé")          # com acento acha Igarape
    assert "70000001" in _found("airton sena")      # grafia do cadastro acha Ayrton Senna
    assert "73452069" in _found("ayrton senna")     # e vice-versa
    assert "73452069" in _found("maria jose")       # nome sem acento
    assert "70000001" in _found("joao")


def test_terms_out_of_order_across_fields():
    assert _found("186 igarape airton")[0] in ("73452069", "70000001")
    assert "73452069" in _found("cidade nova 186")
    assert "73452069" in _found("hisense geladeira igarape")
    # Todos os termos precisam casar: termo inexistente elimina.
    assert _found("igarape inexistente") == []
    assert "12345678" not in _found("igarape")


def test_typo_tolerance():
    assert "73452069" in _found("geladeria")        # transposição
    assert "73452069" in _found("hisence")          # s/c trocado
    assert "73452069" in _found("cidade novaa")     # letra a mais (canon)
    assert _found("xyzabc") == []


def test_os_number_and_phone_priority():
    assert _found("73452069")[0] == "73452069"      # exato primeiro
    assert _found("73452")[0] == "73452069"         # parcial de OS
    assert _found("999887766")[0] == "73452069"     # telefone sem máscara
    assert _found("9988")[0] == "73452069"          # telefone parcial


def test_ranking_exact_before_fuzzy():
    exact = {**OTHER, "os_number": "1", "customer_name": "Hisense Loja"}
    fuzzy = {**OTHER, "os_number": "2", "customer_name": "Hisence Loja"}
    ranked = s.rank_orders([fuzzy, exact], "hisense")
    assert [o["os_number"] for o in ranked] == ["1", "2"]
    # Cliente antes de técnico com o mesmo nome.
    cust = {**OTHER, "os_number": "3", "customer_name": "Felipe", "technician": "Carlos"}
    tech = {**OTHER, "os_number": "4", "customer_name": "Pedro", "technician": "Felipe"}
    ranked = s.rank_orders([tech, cust], "felipe")
    assert [o["os_number"] for o in ranked] == ["3", "4"]


def test_candidate_patterns_cover_accent_and_spelling():
    pats = s.candidate_patterns("igarape airton")
    assert "igar" in pats          # casa "Igarapé" no ilike
    assert "rton" in pats          # casa "Ayrton" no ilike
    clause = s.candidate_or_clause("igarape")
    assert "city.ilike.*igar*" in clause and "address.ilike." in clause


def test_search_combined_with_filter_semantics():
    # Filtro (status) é aplicado na query antes do ranking; aqui simulamos
    # a lista já filtrada: busca não ressuscita OS fora do filtro.
    filtered = [o for o in (OS_73452069, OTHER) if o["status"] != "Finalizada"]
    assert _found("igarape", filtered) == ["73452069"]
    assert s.score_order(OS_73452069, "") == 0.0
