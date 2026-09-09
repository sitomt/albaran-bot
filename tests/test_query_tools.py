"""Cada herramienta valida sus parámetros, resuelve nombres y devuelve un sobre fijo."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from src import query_tools as qt


class _Query:
    def __init__(self, rows): self.rows = rows; self.filtros = []
    def select(self, *_a): return self
    def eq(self, *a): self.filtros.append(("eq", a)); return self
    def gte(self, *a): self.filtros.append(("gte", a)); return self
    def lte(self, *a): self.filtros.append(("lte", a)); return self
    def in_(self, *a): self.filtros.append(("in", a)); return self
    def order(self, *_a, **_k): return self
    def limit(self, *_a): return self
    async def execute(self): return SimpleNamespace(data=self.rows)


def _cliente(monkeypatch, rows):
    consultas = []
    class _Client:
        def table(self, name):
            q = _Query(rows); consultas.append((name, q)); return q
    async def get_client(): return _Client()
    monkeypatch.setattr(qt.db, "get_client", get_client)
    monkeypatch.setattr(qt.db, "_safe_data", lambda res, many=False: res.data)
    return consultas


def _proveedores(monkeypatch, filas):
    async def buscar(termino):
        return [f for f in filas if termino.lower() in f["nombre"].lower()]
    monkeypatch.setattr(qt.db, "buscar_proveedores", buscar)


def test_sanear_recorta_textos_y_convierte_numeros():
    from decimal import Decimal
    salida = qt._sanear({"a": "x" * 300, "b": Decimal("1.5"), "c": [date(2026, 1, 2)], "d": None})
    assert len(salida["a"]) == qt._MAX_TEXTO
    assert salida["b"] == 1.5 and salida["c"] == ["2026-01-02"] and salida["d"] is None


def test_un_resultado_enorme_se_recorta_con_aviso():
    payload = {"datos": [{"nombre": "x" * 100, "n": i} for i in range(500)]}
    recortado = qt._recortar_contenido(payload)
    assert recortado["truncado"] is True and len(recortado["datos"]) < 500


@pytest.mark.asyncio
async def test_resolver_proveedor_exige_concretar_si_hay_varios(monkeypatch):
    _proveedores(monkeypatch, [{"id": "1", "nombre": "MAKRO"}, {"id": "2", "nombre": "MAKRO PORTUGAL"}])
    assert await qt._resolver_proveedor(None) is None
    with pytest.raises(qt.ToolError, match="varios proveedores"):
        await qt._resolver_proveedor("mak")
    # Un nombre exacto desempata, sin distinguir mayúsculas.
    assert (await qt._resolver_proveedor("makro"))["id"] == "1"
    with pytest.raises(qt.ToolError, match="no hay ningún proveedor"):
        await qt._resolver_proveedor("carrefour")


@pytest.mark.asyncio
async def test_resolver_proveedor_prueba_palabra_a_palabra(monkeypatch):
    _proveedores(monkeypatch, [{"id": "1", "nombre": "LUCAS CABALLERO S.L."}])
    assert (await qt._resolver_proveedor("Caballero Lucas"))["id"] == "1"


@pytest.mark.asyncio
async def test_buscar_producto_lista_fichas_con_proveedor_y_categoria(monkeypatch):
    async def catalogo(tokens):
        assert tokens == ["anchoa"]
        return [{"id": "c1", "nombre_normalizado": "anchoa cantabrico cesmar", "variantes": ["Anchoa Cesmar"],
                 "categoria": "despensa", "unidad_base": "ud", "precio_ultima_compra": 22.73,
                 "precio_medio_historico": 22.7, "ultima_compra_fecha": "2026-05-04",
                 "proveedores": {"nombre": "LUCAS"}}]
    monkeypatch.setattr(qt.db, "buscar_productos_catalogo", catalogo)
    salida = await qt.ejecutar("buscar_producto", {"texto": "¿anchoas?"}, qt.ToolContext())
    assert salida["n"] == 1
    assert salida["datos"][0]["proveedor"] == "LUCAS" and salida["datos"][0]["categoria"] == "despensa"
    assert salida["datos"][0]["nombres_en_albaran"] == ["Anchoa Cesmar"]


@pytest.mark.asyncio
async def test_buscar_producto_sin_texto_devuelve_error_legible():
    salida = await qt.ejecutar("buscar_producto", {"texto": "%"}, qt.ToolContext())
    assert "error" in salida


@pytest.mark.asyncio
async def test_albaranes_filtra_por_proveedor_y_periodo_y_resume(monkeypatch):
    _proveedores(monkeypatch, [{"id": "p1", "nombre": "MAKRO"}])
    filas = [
        {"id": "aaaaaaaa-1", "numero_albaran": "A1", "fecha": "2026-05-30", "total": 353.78, "base_imponible": 320,
         "total_iva": 33.78, "detalle_iva": [{"tipo": 10, "base": 320, "cuota": 33.78}], "forma_pago": "Efectivo",
         "origen": "ocr", "proveedores": {"nombre": "MAKRO"}},
        {"id": "bbbbbbbb-1", "numero_albaran": "A2", "fecha": "2026-05-02", "total": 100, "base_imponible": 90,
         "total_iva": 10, "detalle_iva": None, "forma_pago": None, "origen": "manual", "proveedores": {"nombre": "MAKRO"}},
    ]
    consultas = _cliente(monkeypatch, filas)
    ctx = qt.ToolContext(hoy=date(2026, 9, 9))
    salida = await qt.ejecutar("albaranes", {"proveedor": "makro", "desde": "2026-05-01", "hasta": "2026-05-31", "orden": "total"}, ctx)
    _, q = consultas[-1]
    assert ("eq", ("proveedor_id", "p1")) in q.filtros
    assert ("gte", ("fecha", "2026-05-01")) in q.filtros and ("lte", ("fecha", "2026-05-31")) in q.filtros
    assert salida["datos"][0]["referencia"] == "aaaaaaaa" and salida["datos"][0]["iva_por_tipo"][0]["tipo_iva"] == 10
    assert salida["datos"][1]["origen"] == "a mano"
    assert salida["resumen"]["n_albaranes"] == 2 and salida["resumen"]["total"] == 453.78
    assert salida["resumen"]["mas_caro"]["referencia"] == "aaaaaaaa"
    assert salida["proveedor"] == "MAKRO"


@pytest.mark.asyncio
async def test_gasto_periodo_traduce_los_parametros_a_la_rpc(monkeypatch):
    _proveedores(monkeypatch, [{"id": "p1", "nombre": "MAKRO"}])
    llamadas = []

    async def consulta(nombre, params):
        llamadas.append((nombre, params))
        return {"total": 10, "por_periodo": []}

    monkeypatch.setattr(qt.db, "consulta_lectura", consulta)
    ctx = qt.ToolContext(hoy=date(2026, 9, 9))
    salida = await qt.ejecutar("gasto_periodo", {"desde": "2026-05-01", "proveedor": "Makro", "agrupacion": "trimestre"}, ctx)
    assert llamadas == [("q_gasto_periodo_v1", {
        "p_desde": "2026-05-01", "p_hasta": "2026-09-09", "p_proveedor_id": "p1", "p_agrupacion": "mes",
    })]
    assert salida["datos"]["proveedor"] == "MAKRO"


@pytest.mark.asyncio
async def test_gasto_por_producto_normaliza_categoria_y_avisa_sin_datos(monkeypatch):
    llamadas = []

    async def consulta(nombre, params):
        llamadas.append((nombre, params))
        return {"ranking": [], "por_categoria": [{"categoria": "fruta_verdura", "importe": 1}]}

    monkeypatch.setattr(qt.db, "consulta_lectura", consulta)
    ctx = qt.ToolContext(hoy=date(2026, 9, 9))
    salida = await qt.ejecutar("gasto_por_producto", {"categoria": "Verduras", "comparar_con_periodo_anterior": True, "limit": 500}, ctx)
    nombre, params = llamadas[0]
    assert nombre == "q_gasto_por_producto_v1"
    assert params["p_categoria"] == "fruta_verdura" and params["p_comparar_anterior"] is True and params["p_limit"] == 50
    assert salida["datos"]["por_categoria"][0]["categoria"] == "fruta y verdura"
    assert "aviso" in salida["datos"]
    salida = await qt.ejecutar("gasto_por_producto", {"categoria": "helados"}, ctx)
    assert "categoría desconocida" in salida["error"]


@pytest.mark.asyncio
async def test_gasto_por_proveedor_oculta_los_ids(monkeypatch):
    async def consulta(nombre, params):
        return {"ranking": [{"proveedor": "MAKRO", "proveedor_id": "uuid", "total": 5}]}
    monkeypatch.setattr(qt.db, "consulta_lectura", consulta)
    salida = await qt.ejecutar("gasto_por_proveedor", {}, qt.ToolContext())
    assert "proveedor_id" not in salida["datos"]["ranking"][0]


@pytest.mark.asyncio
async def test_variacion_precios_limita_el_umbral_y_avisa(monkeypatch):
    llamadas = []

    async def consulta(nombre, params):
        llamadas.append(params)
        return {"subidas": [], "bajadas": [], "compras_por_encima_de_lo_habitual": []}

    monkeypatch.setattr(qt.db, "consulta_lectura", consulta)
    salida = await qt.ejecutar("variacion_precios", {"umbral_pct": "muchos"}, qt.ToolContext())
    assert llamadas[0]["p_umbral_pct"] == 5.0
    assert "aviso" in salida["datos"]


@pytest.mark.asyncio
async def test_estado_operativo_resume_sin_exponer_documentos(monkeypatch):
    async def metricas():
        return {"ingestions": {"queued": 1, "processing": 0, "failed": 2}, "monthly_ai_cost_usd": 0.1234, "oldest_review_hours": 3.5}

    async def pendientes(user_id):
        assert user_id == 5
        return [{"id": "11111111-x", "received_at": "2026-09-09T10:00:00", "metadata": {"storage_path": "secreto"},
                 "review_items": [{"status": "open", "reason_code": "total_mismatch"}, {"status": "accepted", "reason_code": "x"}]}]

    async def recientes(n):
        return [{"id": "22222222-x", "fecha": "2026-06-01", "total": 10, "status": "confirmed", "proveedores": {"nombre": "LUCAS"}}]

    monkeypatch.setattr(qt.db, "metricas_operativas", metricas)
    monkeypatch.setattr(qt.db, "listar_ingestions_pendientes_revision", pendientes)
    monkeypatch.setattr(qt.db, "listar_albaranes_recientes", recientes)
    salida = await qt.ejecutar("estado_operativo", {}, qt.ToolContext(user_id=5))
    datos = salida["datos"]
    assert datos["pendientes_de_revision"] == [{"referencia": "11111111", "recibido": "2026-09-09T10:00", "motivos": ["total_mismatch"]}]
    assert datos["fotos_en_cola"] == 1 and datos["fotos_fallidas"] == 2
    assert datos["ultimos_5_albaranes_de_cualquier_proveedor"][0]["referencia"] == "22222222"
    assert "secreto" not in str(salida)


@pytest.mark.asyncio
async def test_una_excepcion_interna_se_convierte_en_error_para_el_modelo(monkeypatch):
    async def rompe(*_a, **_k):
        raise RuntimeError("boom")
    monkeypatch.setattr(qt.db, "metricas_operativas", rompe)
    salida = await qt.ejecutar("estado_operativo", {}, qt.ToolContext())
    assert salida == {"error": "no se pudo ejecutar la consulta"}


def test_total_kg_suma_granel_y_envases_y_cuenta_lo_desconocido():
    total, sin_peso = qt.total_kg([
        {"unidad": "kg", "cantidad": 2.5},
        {"unidad": "ud", "cantidad": 3, "peso_unitario_g": 1000},
        {"unidad": "ud", "cantidad": 4},
    ])
    assert total == 5.5 and sin_peso == 1


def test_resumen_semana_es_la_semana_anterior_completa():
    assert qt.resumen_semana(date(2026, 9, 9)) == (date(2026, 8, 31), date(2026, 9, 6))
    assert qt.resumen_semana(date(2026, 9, 7)) == (date(2026, 8, 31), date(2026, 9, 6))
