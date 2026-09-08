"""La identidad se decide antes de confirmar: propuesta en revisión, alias después."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src import ingestion_service as ing
from src.accounting_validation import ValidationReport

OCR = (
    "| TO002 | Tomate entero 1kg. .exito. Lote: RL237MCTE | 1 | 12,000 | | 2,01 | 10,00 | 1,81 | 21,71 |\\n"
    "| HS002 | Atún aceite bolsa 1kg. Hersan Lote: 5310CJK2 | 1 | 16,000 | | 5,80 | | 5,80 | 92,80 |\\n"
    "| ME054 | Anchoas Cantabrico Noemar 0 | | 3,000 | | 13,75 | | 13,75 | 41,25 |"
)
FICHAS = [
    {"id": "f-tomate", "nombre_normalizado": "tomate entero exito", "variantes": ["Tomate Entero Éxito"], "codigo_proveedor": "TO002"},
    {"id": "f-atun", "nombre_normalizado": "atun en aceite hersan", "variantes": ["Atún en Aceite Hersan"], "codigo_proveedor": None},
    {"id": "f-cesmar", "nombre_normalizado": "anchoa cantabrica cesmar 0", "variantes": ["Anchoa Cantábrica Cesmar 0"], "codigo_proveedor": "ME032"},
]


def _candidate(**lineas_extra):
    return {
        "header": {"proveedor_nombre": "Lucas Caballero S.L.", "proveedor_nif": None},
        "lines": [
            {"descripcion_limpia": "Tomate Entero Exito 1kg", "codigo_proveedor": "TO002", "numero_lote": "RL237MCTE"},
            {"descripcion_limpia": "Atun Aceite Bolsa 1kg Hersan", "codigo_proveedor": "HS002", "numero_lote": "5310CJK2"},
            {"descripcion_limpia": "Anchoas Cantabrico Noemar 0", "codigo_proveedor": "ME054", "numero_lote": None},
            {"descripcion_limpia": "Pacharán Etxeko", "codigo_proveedor": "ZZ999", "numero_lote": None},
        ],
    }


def _con_proveedor(monkeypatch, fichas=FICHAS, alias=None):
    monkeypatch.setattr(ing.db, "buscar_proveedor", AsyncMock(return_value={"id": "prov-lucas"}))
    monkeypatch.setattr(ing.db, "listar_catalogo_proveedor", AsyncMock(return_value=fichas))
    monkeypatch.setattr(ing.db, "listar_alias_proveedor", AsyncMock(return_value=alias or {}))


@pytest.mark.asyncio
async def test_codigo_impreso_resuelve_sin_preguntar(monkeypatch):
    _con_proveedor(monkeypatch)
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    ident = candidate["lines"][0]["decisiones"]["identidad"]
    assert ident["metodo"] == "codigo" and ident["producto_catalogo_id"] == "f-tomate"
    assert not any(i.code == "product_identity_candidate" and i.line_index == 1 for i in issues)


@pytest.mark.asyncio
async def test_sin_codigo_conocido_pero_parecido_unico_se_pregunta(monkeypatch):
    _con_proveedor(monkeypatch)
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    ident = candidate["lines"][1]["decisiones"]["identidad"]
    assert "producto_catalogo_id" not in ident            # no se fusiona solo
    assert ident["candidato"]["producto_catalogo_id"] == "f-atun"
    pregunta = next(i for i in issues if i.code == "product_identity_candidate")
    assert pregunta.line_index == 2 and pregunta.severity == "warning"
    assert pregunta.expected["nombre"] == "Atún en Aceite Hersan"


@pytest.mark.asyncio
async def test_otra_marca_no_se_propone_como_la_misma(monkeypatch):
    _con_proveedor(monkeypatch)
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    ident = candidate["lines"][2]["decisiones"]["identidad"]
    assert ident["metodo"] == "nuevo" and "candidato" not in ident
    assert not any(i.line_index == 3 for i in issues if i.code == "product_identity_candidate")


@pytest.mark.asyncio
async def test_codigo_no_impreso_se_descarta_sin_molestar(monkeypatch):
    _con_proveedor(monkeypatch)
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    assert candidate["lines"][3]["codigo_proveedor"] is None
    aviso = next(i for i in issues if i.code == "supplier_code_not_observed")
    assert aviso.severity == "info" and aviso.line_index == 4
    # Una nota informativa no abre revisión.
    report = ValidationReport(issues=(aviso,), line_sum=None, auto_confirmable=True)
    assert ing._review_items(report, "a", None) == []


@pytest.mark.asyncio
async def test_alias_previo_decide_sin_volver_a_preguntar(monkeypatch):
    _con_proveedor(monkeypatch, alias={"atun aceite bolsa 1kg hersan": "f-atun"})
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    ident = candidate["lines"][1]["decisiones"]["identidad"]
    assert ident["metodo"] == "alias" and ident["producto_catalogo_id"] == "f-atun"
    assert not any(i.code == "product_identity_candidate" for i in issues)


@pytest.mark.asyncio
async def test_negativa_previa_tampoco_vuelve_a_preguntar(monkeypatch):
    _con_proveedor(monkeypatch, alias={"atun aceite bolsa 1kg hersan": None})
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    assert candidate["lines"][1]["decisiones"]["identidad"]["metodo"] == "alias_negativo"
    assert not any(i.code == "product_identity_candidate" for i in issues)


@pytest.mark.asyncio
async def test_proveedor_nuevo_todo_es_nuevo_y_nadie_pregunta(monkeypatch):
    monkeypatch.setattr(ing.db, "buscar_proveedor", AsyncMock(return_value=None))
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    assert all(l["decisiones"]["identidad"]["metodo"] == "nuevo" for l in candidate["lines"])
    assert candidate["lines"][0]["codigo_proveedor"] == "TO002"  # el código se conserva para la base
    assert not any(i.code == "product_identity_candidate" for i in issues)


@pytest.mark.asyncio
async def test_la_pregunta_abre_revision_no_bloqueante(monkeypatch):
    _con_proveedor(monkeypatch)
    candidate = _candidate()
    issues = await ing._asignar_identidades(candidate, OCR)
    report = ValidationReport(issues=tuple(issues), line_sum=None, auto_confirmable=True)
    items = ing._review_items(report, "artefacto", None)
    [item] = [i for i in items if i["reason_code"] == "product_identity_candidate"]
    assert item["entity_key"] == "2" and item["proposed_value"]["producto_catalogo_id"] == "f-atun"
    assert "product_identity_candidate" in ing.WARNING_REASONS
