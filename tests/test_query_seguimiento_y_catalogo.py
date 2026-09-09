"""Búsqueda de productos por catálogo y memoria de la conversación, sin Mistral."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from src import query_engine as qe
from src import query_tools as qt
from src import conversation_history as ch

_ANCHOAS = [
    {"descripcion_limpia": "Anchoa Cantábrica Cesmar 0", "producto_catalogo_id": "c1",
     "cantidad": 3, "unidad": "ud", "precio_unitario": 22.73, "importe_neto": 68.2,
     "descuento_pct": 10, "albaranes": {"id": "a1a1a1a1-x", "fecha": "2026-05-04", "proveedores": {"nombre": "Lucas"}}},
    {"descripcion_limpia": "Anchoas Cantabrico Noemar 0", "producto_catalogo_id": "c2",
     "cantidad": 3, "unidad": "ud", "precio_unitario": 13.75, "importe_neto": 41.25,
     "descuento_pct": None, "albaranes": {"id": "b2b2b2b2-x", "fecha": "2026-06-01", "proveedores": {"nombre": "Lucas"}}},
    {"descripcion_limpia": "Harina de Freír Miau", "producto_catalogo_id": "c3",
     "cantidad": 10, "unidad": "ud", "precio_unitario": 1.19, "importe_neto": 11.88,
     "descuento_pct": 10, "albaranes": {"id": "c3c3c3c3-x", "fecha": "2026-05-04", "proveedores": {"nombre": "Lucas"}}},
]


class _Query:
    """Imita la cadena de PostgREST y devuelve las filas que le damos."""
    def __init__(self, rows): self.rows = rows; self.filtros = []
    def select(self, *_a): return self
    def eq(self, *a): self.filtros.append(("eq", a)); return self
    def ilike(self, *a): self.filtros.append(("ilike", a)); return self
    def in_(self, *a): self.filtros.append(("in", a)); return self
    def gte(self, *a): self.filtros.append(("gte", a)); return self
    def lte(self, *a): self.filtros.append(("lte", a)); return self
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
    monkeypatch.setattr(qt.db, "buscar_productos_catalogo", fake_catalogo)
    monkeypatch.setattr(qt.db, "get_client", get_client)
    monkeypatch.setattr(qt.db, "_safe_data", lambda res, many=False: res.data)
    return consultas


_CATALOGO = [
    {"id": "c1", "nombre_normalizado": "anchoa cantabrica cesmar 0"},
    {"id": "c2", "nombre_normalizado": "anchoa cantabrico noemar 0"},
    {"id": "c3", "nombre_normalizado": "harina de freir miau"},
]


@pytest.mark.asyncio
async def test_anchoas_encuentra_singular_y_plural(monkeypatch):
    consultas = _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qt._lineas_producto(["anchoa"], None, None, None)
    assert {r["descripcion_limpia"] for r in rows} == {
        "Anchoa Cantábrica Cesmar 0", "Anchoas Cantabrico Noemar 0",
    }
    # El filtro fue por ids de catálogo, no por texto crudo.
    _, q = consultas[-1]
    assert ("in", ("producto_catalogo_id", ["c1", "c2"])) in q.filtros


@pytest.mark.asyncio
async def test_anchoas_cesmar_encaja_con_palabras_en_medio(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qt._lineas_producto(["anchoa", "cesmar"], None, None, None)
    assert [r["descripcion_limpia"] for r in rows] == ["Anchoa Cantábrica Cesmar 0"]


@pytest.mark.asyncio
async def test_harina_miau_encaja_aunque_el_nombre_tenga_de_freir(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qt._lineas_producto(["harina", "miau"], None, None, None)
    assert [r["descripcion_limpia"] for r in rows] == ["Harina de Freír Miau"]


@pytest.mark.asyncio
async def test_sin_catalogo_sigue_filtrando_por_nombre_normalizado(monkeypatch):
    _con_catalogo(monkeypatch, [], _ANCHOAS)
    rows = await qt._lineas_producto(["anchoa"], None, None, None)
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_marca_confundida_con_proveedor_se_lee_como_parte_del_producto(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qt._lineas_producto(["anchoa"], "Cesmar", None, None)
    assert [r["descripcion_limpia"] for r in rows] == ["Anchoa Cantábrica Cesmar 0"]


@pytest.mark.asyncio
async def test_un_proveedor_real_que_no_vende_el_producto_no_se_degrada(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qt._lineas_producto(["anchoa"], "Makro", None, None)
    assert rows == []


@pytest.mark.asyncio
async def test_el_periodo_filtra_las_lineas_por_fecha_del_albaran(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    rows = await qt._lineas_producto(["anchoa"], None, date(2026, 6, 1), date(2026, 6, 30))
    assert [r["descripcion_limpia"] for r in rows] == ["Anchoas Cantabrico Noemar 0"]


@pytest.mark.asyncio
async def test_compras_producto_devuelve_cada_producto_no_solo_el_ultimo(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, _ANCHOAS)
    salida = await qt.compras_producto({"producto": "anchoas"}, qt.ToolContext())
    ultimos = salida["resumen"]["ultimo_precio_por_producto"]
    assert [(u["producto"], u["ultimo_precio"]) for u in ultimos] == [
        ("Anchoas Cantabrico Noemar 0", 13.75), ("Anchoa Cantábrica Cesmar 0", 22.73),
    ]
    # El precio de tarifa se reconstruye a partir del descuento; sin descuento no hay tarifa.
    assert ultimos[1]["precio_tarifa"] == 25.2556
    assert ultimos[0]["precio_tarifa"] is None
    assert salida["resumen"]["total_gastado"] == 109.45
    assert salida["resumen"]["cantidad_total_por_unidad"] == {"ud": 6}
    # Nadie compró anchoas al peso: se avisa de que los kilos no se conocen.
    assert salida["resumen"]["kilos_totales"] is None
    assert salida["resumen"]["compras_sin_peso_conocido"] == 2
    assert salida["resumen"]["dias_entre_compras_media"] == 28


@pytest.mark.asyncio
async def test_compras_producto_sin_resultados_avisa_en_vez_de_inventar(monkeypatch):
    _con_catalogo(monkeypatch, _CATALOGO, [])
    salida = await qt.compras_producto({"producto": "caviar"}, qt.ToolContext())
    assert salida["n"] == 0 and "sin compras" in salida["aviso"]


def test_el_historial_reinyecta_la_respuesta_solo_como_asistente():
    mensajes = qe._mensajes_historial([
        {"pregunta": "cuantas anchoas he comprado", "respuesta": "Has comprado 6 latas.",
         "herramientas": [{"tool": "compras_producto", "args": {"producto": "anchoas", "proveedor": None}}]},
    ])
    roles = [m["role"] for m in mensajes]
    assert roles == ["user", "assistant", "system"]
    assert mensajes[1]["content"] == "Has comprado 6 latas."
    # El recordatorio de consultas lleva producto y herramienta, sin los nulos.
    assert 'compras_producto({"producto": "anchoas"})' in mensajes[2]["content"]
    # La respuesta anterior nunca se convierte en instrucción de sistema.
    assert "Has comprado" not in mensajes[2]["content"]


def test_el_historial_recorta_y_caduca(monkeypatch):
    ch.limpiar_historial(7)
    ch.agregar_turno(7, "p" * 1000, "r" * 2000, [{"tool": "albaranes", "args": {}}])
    [turno] = ch.obtener_historial(7)
    assert len(turno["pregunta"]) == ch.MAX_PREGUNTA
    assert len(turno["respuesta"]) == ch.MAX_RESPUESTA
    assert turno["herramientas"] == [{"tool": "albaranes", "args": {}}]
    for i in range(10):
        ch.agregar_turno(7, f"p{i}", f"r{i}")
    assert len(ch.obtener_historial(7)) == ch.MAX_HISTORY_TURNS
    reloj = iter([0.0, ch.CADUCIDAD_SEGUNDOS + 1])
    monkeypatch.setattr(ch.time, "monotonic", lambda: next(reloj))
    ch.agregar_turno(7, "última", "resp")
    assert ch.obtener_historial(7) == []


def test_agregar_turno_admite_la_llamada_posicional_del_bot():
    ch.limpiar_historial(8)
    ch.agregar_turno(8, "hola", "buenas", None)
    assert ch.obtener_historial(8) == [{"pregunta": "hola", "respuesta": "buenas"}]
    ch.limpiar_historial(8)
