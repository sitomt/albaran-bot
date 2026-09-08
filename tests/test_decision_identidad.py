"""Sí/no de una persona: alias del proveedor, aviso cerrado, vista actualizada."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src import review_service as rv

_CANDIDATE = {
    "header": {"proveedor_nombre": "Lucas Caballero S.L."},
    "lines": [
        {"descripcion_limpia": "Queso Cremette Cubo", "decisiones": {"identidad": {"metodo": "nuevo", "proveedor_id": "prov"}}},
        {"descripcion_limpia": "Atun Aceite Bolsa 1kg Hersan",
         "decisiones": {"identidad": {"metodo": "nuevo", "proveedor_id": "prov",
                                      "candidato": {"producto_catalogo_id": "f-atun", "nombre": "Atún en Aceite Hersan"}}}},
    ],
}
_REVIEW = {
    "id": "abcdef12-0000-0000-0000-000000000000", "reason_code": "product_identity_candidate",
    "status": "open", "entity_type": "line", "entity_key": "2",
    "observed_value": "Atun Aceite Bolsa 1kg Hersan",
    "proposed_value": {"producto_catalogo_id": "f-atun", "nombre": "Atún en Aceite Hersan"},
}


def test_la_pregunta_se_redacta_con_linea_ficha_y_proveedor():
    [q] = rv.preguntas_de_identidad([_REVIEW], _CANDIDATE["lines"], _CANDIDATE["header"])
    assert q["line_no"] == "2" and q["producto_catalogo_id"] == "f-atun"
    assert q["nombre_ficha"] == "Atún en Aceite Hersan" and q["proveedor"] == "Lucas Caballero S.L."


def test_preguntas_ya_cerradas_no_se_repiten():
    cerrada = {**_REVIEW, "status": "accepted"}
    assert rv.preguntas_de_identidad([cerrada], _CANDIDATE["lines"], _CANDIDATE["header"]) == []


def _preparar(monkeypatch):
    monkeypatch.setattr(rv, "_owned_ingestion", AsyncMock(return_value={"id": "ing"}))
    monkeypatch.setattr(rv, "load_candidate", AsyncMock(return_value=(_CANDIDATE, "art")))
    monkeypatch.setattr(rv.db, "listar_revisiones_ingestion", AsyncMock(return_value=[_REVIEW]))
    alias = AsyncMock(return_value={})
    resolver = AsyncMock()
    monkeypatch.setattr(rv.db, "decidir_alias_producto", alias)
    monkeypatch.setattr(rv.db, "resolver_revision", resolver)
    vista = rv.ReviewView("ing", "texto", True, False)
    monkeypatch.setattr(rv, "build_review_view", AsyncMock(return_value=vista))
    return alias, resolver


@pytest.mark.asyncio
async def test_si_es_el_mismo_crea_alias_hacia_la_ficha(monkeypatch):
    alias, resolver = _preparar(monkeypatch)
    view = await rv.decidir_identidad("ing", 7, "abcdef12", es_mismo=True)
    assert alias.await_args.kwargs["producto_catalogo_id"] == "f-atun"
    assert alias.await_args.kwargs["nombre"] == "Atun Aceite Bolsa 1kg Hersan"
    assert alias.await_args.kwargs["actor_id"] == "telegram_user:7"
    assert resolver.await_args.kwargs["status"] == "accepted"
    assert "mismo producto" in view.ultimo_cambio


@pytest.mark.asyncio
async def test_no_es_otro_deja_negativa_para_no_volver_a_preguntar(monkeypatch):
    alias, resolver = _preparar(monkeypatch)
    view = await rv.decidir_identidad("ing", 7, "abcdef12", es_mismo=False)
    assert alias.await_args.kwargs["producto_catalogo_id"] is None
    assert resolver.await_args.kwargs["status"] == "rejected"
    assert "distinto" in view.ultimo_cambio


@pytest.mark.asyncio
async def test_referencia_caducada_no_toca_nada(monkeypatch):
    alias, _ = _preparar(monkeypatch)
    with pytest.raises(ValueError):
        await rv.decidir_identidad("ing", 7, "ffffffff", es_mismo=True)
    alias.assert_not_awaited()


def test_renombrar_una_linea_descarta_la_identidad_decidida():
    candidate = {
        "header": {},
        "lines": [{
            "descripcion_limpia": "Atun Aceite Bolsa 1kg Hersan", "cantidad": 1,
            "precio_unitario": 5.8, "importe_neto": 5.8,
            "decisiones": {"identidad": {
                "metodo": "codigo", "codigo_proveedor": "HS002", "proveedor_id": "prov",
                "producto_catalogo_id": "f-atun", "nombre_ficha": "Atún en Aceite Hersan",
            }},
        }],
    }
    rv._set_correction(candidate, ["linea", "1", "nombre", "Bonito del norte"], user_id=7)
    identidad = candidate["lines"][0]["decisiones"]["identidad"]
    assert "producto_catalogo_id" not in identidad and "nombre_ficha" not in identidad
    assert identidad["metodo"] == "pendiente"
    assert identidad["codigo_proveedor"] == "HS002" and identidad["proveedor_id"] == "prov"
    assert identidad["renombrado_desde"] == "Atun Aceite Bolsa 1kg Hersan"
