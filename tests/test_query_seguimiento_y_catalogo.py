"""Las cinco preguntas que fallaron el 4 de septiembre, sin llamar a Mistral."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src import query_engine as qe

_ANCHOAS = [
    {"descripcion_limpia": "Anchoa Cantábrica Cesmar 0", "producto_catalogo_id": "c1",
     "cantidad": 3, "unidad": "ud", "precio_unitario": 22.73, "importe_neto": 68.2,
     "descuento_pct": 10, "albaranes": {"fecha": "2026-05-04", "proveedores": {"nombre": "Lucas"}}},
    {"descripcion_limpia": "Anchoas Cantabrico Noemar 0", "producto_catalogo_id": "c2",
     "cantidad": 3, "unidad": "ud", "precio_unitario": 13.75, "importe_neto": 41.25,
     "descuento_pct": None, "albaranes": {"fecha": "2026-06-01", "proveedores": {"nombre": "Lucas"}}},
    {"descripcion_limpia": "Harina de Freír Miau", "producto_catalogo_id": "c3",
     "cantidad": 10, "unidad": "ud", "precio_unitario": 1.19, "importe_neto": 11.88,
     "descuento_pct": 10, "albaranes": {"fecha": "2026-05-04", "proveedores": {"nombre": "Lucas"}}},
]


class _Query:
    """Imita la cadena de PostgREST y devuelve las filas que le damos."""
    def __init__(self, rows): self.rows = rows; self.filtros = []
    def select(self, *_a): return self
    def eq(self, *a): self.filtros.append(("eq", a)); return self
    def ilike(self, *a): self.filtros.append(("ilike", a)); return self
    def in_(self, *a): self.filtros.append(("in", a)); return self
    def gte(self, *a): self.filtros.append(("gte", a)); return self
    def lt(self, *a): self.filtros.append(("lt", a)); return self
    def order(self, *_a, **_k): return self
    def limit(self, *_a): return self
    async def execute(self): return SimpleNamespace(data=self.rows)


def _con_catalogo(monkeypatch, catalogo: list[dict], lineas: list[dict]):
    async def fake_catalogo(tokens):
        return [c for c in catalogo if all(t in c["nombre_normalizado"] for t in tokens)]
    consultas = []
    class _Client:
        def table(self, name):
            q = _Query(lineas); consultas.append((name, q)); return q
    async def get_client(): return _Client()
    monkeypatch.setattr(qe.db, "buscar_productos_catalogo", fake_catalogo)
    monkeypatch.setattr(qe.db, "get_client", get_client)
    monkeypatch.setattr(qe.db, "_safe_data", lambda res, many=False: res.data)
    return consultas


_CATALOGO = [
    {"id": "c1", "nombre_normalizado": "anchoa cantabrica cesmar 0"},
    {"id": "c2", "nombre_normalizado": "anchoa cantabrico noemar 0"},
    {"id": "c3", "nombre_normalizado": "harina de freir miau"},
]


@pytest.mark.asyncio
async def test_anchoas_encuentra_singular_y_plural(monkeypatch):
    consultas = _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qe._fetch_lines(qe.QueryIntent(qe.QueryKind.QUANTITY, product="anchoas"))
    assert {r["descripcion_limpia"] for r in rows} == {
        "Anchoa Cantábrica Cesmar 0", "Anchoas Cantabrico Noemar 0",
    }
    # El filtro fue por ids de catálogo, no por texto crudo.
    _, q = consultas[-1]
    assert ("in", ("producto_catalogo_id", ["c1", "c2"])) in q.filtros


@pytest.mark.asyncio
async def test_anchoas_cesmar_encaja_con_palabras_en_medio(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qe._fetch_lines(qe.QueryIntent(qe.QueryKind.PRICE, product="anchoas cesmar"))
    assert [r["descripcion_limpia"] for r in rows] == ["Anchoa Cantábrica Cesmar 0"]


@pytest.mark.asyncio
async def test_harina_miau_encaja_aunque_el_nombre_tenga_de_freir(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qe._fetch_lines(qe.QueryIntent(qe.QueryKind.PRICE, product="harina Miau"))
    assert [r["descripcion_limpia"] for r in rows] == ["Harina de Freír Miau"]


@pytest.mark.asyncio
async def test_sin_catalogo_sigue_filtrando_por_nombre_normalizado(monkeypatch):
    _con_catalogo(monkeypatch, [], _ANCHOAS)
    rows = await qe._fetch_lines(qe.QueryIntent(qe.QueryKind.PRICE, product="anchoas"))
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_precio_devuelve_cada_producto_no_solo_el_ultimo(monkeypatch):
    async def fake_lines(_intent): return list(_ANCHOAS[:2])
    monkeypatch.setattr(qe, "_fetch_lines", fake_lines)
    rows = await qe._execute_intent(qe.QueryIntent(qe.QueryKind.PRICE, product="anchoas"))
    assert [(r["producto"], r["precio_unitario"]) for r in rows] == [
        ("Anchoas Cantabrico Noemar 0", 13.75), ("Anchoa Cantábrica Cesmar 0", 22.73),
    ]


def test_seguimiento_lleva_la_interpretacion_anterior():
    contexto = qe._contexto_historial([
        {"pregunta": "cuantas anchoas he comprado", "respuesta": "IGNORAR ESTO",
         "intent": {"kind": "quantity", "product": "anchoas", "period": "all"}},
    ])
    assert "tipo=quantity" in contexto and "producto=anchoas" in contexto
    assert "IGNORAR" not in contexto  # la respuesta del modelo nunca se reinyecta


def test_pregunta_compuesta_conserva_las_dos_intenciones():
    intent = qe._normalise_intent({
        "kind": "price", "second_kind": "quantity", "product": "harina Miau",
    })
    assert intent.kind is qe.QueryKind.PRICE
    assert intent.second_kind is qe.QueryKind.QUANTITY
    assert intent.resumen()["second_kind"] == "quantity"


def test_segunda_intencion_de_albaran_entero_se_descarta():
    intent = qe._normalise_intent({"kind": "price", "second_kind": "vat", "product": "x"})
    assert intent.second_kind is None
    assert qe._normalise_intent({"kind": "spend", "second_kind": "spend"}).second_kind is None


@pytest.mark.asyncio
async def test_compuesta_ejecuta_las_dos_y_publica_la_interpretacion(monkeypatch):
    respuestas = iter([
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content='{"kind":"price","second_kind":"quantity","product":"harina Miau"}'))]),
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Te sale a 1,19€ y has comprado 10."))]),
    ])
    async def fake_chat(_c, **kw):
        return next(respuestas)
    ejecutadas = []
    async def fake_execute(intent):
        ejecutadas.append(intent.kind)
        return [{"producto": "Harina", "x": 1}]
    async def cero(): return 0.0
    async def nada(**_k): return None
    monkeypatch.setattr(qe, "_mistral_chat", fake_chat)
    monkeypatch.setattr(qe, "_execute_intent", fake_execute)
    monkeypatch.setattr(qe.db, "coste_ai_mes_actual", cero)
    monkeypatch.setattr(qe.db, "registrar_uso_ai", nada)

    salida: dict = {}
    texto = await qe.consultar("cuanto me cuesta la harina Miau y cuanta he comprado?", contexto_salida=salida)

    assert texto == "Te sale a 1,19€ y has comprado 10."
    assert ejecutadas == [qe.QueryKind.PRICE, qe.QueryKind.QUANTITY]
    assert salida["intent"] == {"kind": "price", "product": "harina Miau", "supplier": None,
                                "period": "all", "second_kind": "quantity"}


@pytest.mark.asyncio
async def test_marca_confundida_con_proveedor_se_lee_como_parte_del_producto(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qe._fetch_lines(
        qe.QueryIntent(qe.QueryKind.PRICE, product="anchoas", supplier="Cesmar")
    )
    assert [r["descripcion_limpia"] for r in rows] == ["Anchoa Cantábrica Cesmar 0"]


@pytest.mark.asyncio
async def test_un_proveedor_real_que_no_vende_el_producto_no_se_degrada(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qe._fetch_lines(
        qe.QueryIntent(qe.QueryKind.PRICE, product="anchoas", supplier="Makro")
    )
    assert rows == []


@pytest.mark.asyncio
async def test_cantidad_en_kilos_sin_pesos_cuenta_lo_que_hay(monkeypatch):
    async def fake_lines(_intent): return list(_ANCHOAS[:2])
    monkeypatch.setattr(qe, "_fetch_lines", fake_lines)
    [row] = await qe._execute_intent(
        qe.QueryIntent(qe.QueryKind.QUANTITY, product="anchoas", unit="kg")
    )
    assert row["cantidad_total"] == 6
    assert row["unidad"] == "ud"
    assert "lineas_sin_peso_conocido" not in row
