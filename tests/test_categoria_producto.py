"""Categoría de producto: el modelo rellena huecos, la persona decide."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src import categorias
from src import query_tools as qt


def _respuesta(content):
    return SimpleNamespace(
        id="req", usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))],
    )


@pytest.mark.asyncio
async def test_categorizar_pendientes_solo_acepta_categorias_validas_y_no_pisa(monkeypatch):
    async def sin_categoria(limit):
        return [
            {"id": "f1", "nombre_normalizado": "conejo", "variantes": ["Conejo"], "proveedores": {"nombre": "MATADERO"}},
            {"id": "f2", "nombre_normalizado": "vino brik blanco", "variantes": [], "proveedores": None},
            {"id": "f3", "nombre_normalizado": "misterio", "variantes": [], "proveedores": None},
        ]

    guardadas = []

    async def actualizar(producto_id, categoria, decidido_por, *, solo_si_vacia=False):
        assert solo_si_vacia is True
        guardadas.append((producto_id, categoria, decidido_por))
        return producto_id != "f2"  # f2 ya la había decidido alguien mientras tanto

    async def fake_chat(_client, **kwargs):
        assert kwargs["response_format"] == {"type": "json_object"}
        return _respuesta('{"f1": "Carne", "f2": "bebida", "f3": "helado", "f9": "carne"}')

    async def uso(**kwargs):
        assert kwargs["operation"] == "product_category"

    monkeypatch.setattr(categorias.db, "listar_fichas_sin_categoria", sin_categoria)
    monkeypatch.setattr(categorias.db, "actualizar_categoria_ficha", actualizar)
    from src import query_engine as qe
    monkeypatch.setattr(qe, "_mistral_chat", fake_chat)
    monkeypatch.setattr(qe.db, "registrar_uso_ai", uso)

    assert await categorias.categorizar_pendientes() == 1
    assert [(g[0], g[1]) for g in guardadas] == [("f1", "carne"), ("f2", "bebida")]
    assert guardadas[0][2].startswith("modelo:")


@pytest.mark.asyncio
async def test_categorizar_pendientes_no_llama_al_modelo_sin_fichas(monkeypatch):
    async def nada(limit):
        return []

    async def no_deberia(*_a, **_k):
        raise AssertionError("no hay nada que clasificar")

    monkeypatch.setattr(categorias.db, "listar_fichas_sin_categoria", nada)
    from src import query_engine as qe
    monkeypatch.setattr(qe, "_mistral_chat", no_deberia)
    assert await categorias.categorizar_pendientes() == 0


@pytest.mark.asyncio
async def test_categorizar_pendientes_nunca_lanza(monkeypatch):
    async def rompe(limit):
        raise RuntimeError("sin red")
    monkeypatch.setattr(categorias.db, "listar_fichas_sin_categoria", rompe)
    assert await categorias.categorizar_pendientes() == 0


@pytest.mark.asyncio
async def test_fijar_categoria_actualiza_todas_las_fichas_que_encajan(monkeypatch):
    async def catalogo(tokens):
        assert tokens == ["anchoa"]
        return [
            {"id": "c1", "nombre_normalizado": "anchoa cantabrico cesmar", "proveedores": {"nombre": "LUCAS"}},
            {"id": "c2", "nombre_normalizado": "anchoa noemar", "proveedores": None},
        ]

    guardadas = []

    async def actualizar(producto_id, categoria, decidido_por, *, solo_si_vacia=False):
        guardadas.append((producto_id, categoria, decidido_por, solo_si_vacia))
        return True

    monkeypatch.setattr(categorias.db, "buscar_productos_catalogo", catalogo)
    monkeypatch.setattr(categorias.db, "actualizar_categoria_ficha", actualizar)
    nombres = await categorias.fijar_categoria("anchoas", "Despensa", 77)
    assert nombres == ["anchoa cantabrico cesmar (LUCAS)", "anchoa noemar"]
    assert guardadas == [("c1", "despensa", "telegram_user:77", False), ("c2", "despensa", "telegram_user:77", False)]


@pytest.mark.asyncio
async def test_fijar_categoria_rechaza_familias_desconocidas():
    with pytest.raises(qt.ToolError):
        await categorias.fijar_categoria("anchoas", "helados", 1)


def test_las_categorias_de_python_coinciden_con_la_migracion():
    from pathlib import Path
    sql = (Path(__file__).resolve().parent.parent / "sql/migrations/017_categoria_producto.sql").read_text()
    for categoria in qt.CATEGORIAS:
        assert f"'{categoria}'" in sql
