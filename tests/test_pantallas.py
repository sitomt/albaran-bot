"""Las pantallas: un esqueleto, un semáforo, y vuelta atrás en todas partes.

Antes el veredicto («Todo cuadra») aparecía en la línea 7, después de una
referencia técnica, el NIF y los totales, y todo iba en texto plano: el
problema y el aviso irrelevante se veían idénticos. Estos tests fijan el
contrato nuevo: lo primero que se lee responde «¿tengo que hacer algo?», la
acción es el botón, y cualquier cosa que se pulse se puede deshacer.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import manual_albaran as m
from src import pantallas, review_service
from src.config import settings
from src.review_service import ReviewView, _veredicto, fecha_humana
from test_manual_flow import CHAT, FakeDB


def _vista(can_approve=True, **kw) -> ReviewView:
    cand = {"header": {"proveedor_nombre": "Matadero INTESA", "total": 132.29}, "lines": []}
    return ReviewView("2" * 36, "texto", can_approve, False, candidate=cand, **kw)


# ── El semáforo ──────────────────────────────────────────────────────────────

def test_sin_bloqueantes_el_semaforo_esta_en_verde():
    assert _veredicto(set(), 0, False) == ("✅", "Todo cuadra")


def test_con_un_problema_arreglable_esta_en_ambar_y_cuenta():
    assert _veredicto({"date_invalid"}, 1, False) == ("⚠️", "Falta 1 cosa")
    assert _veredicto({"date_invalid", "base_lines_mismatch"}, 2, False) == ("⚠️", "Faltan 2 cosas")


def test_si_no_se_pudo_leer_esta_en_rojo():
    """No hay botón que arregle un albarán sin productos: hay que mirar la foto."""
    assert _veredicto({"lines_missing"}, 1, False)[0] == "🔴"
    assert _veredicto({"line_amount_invalid", "line_price_invalid"}, 2, False)[0] == "🔴"


def test_una_sola_linea_ilegible_sigue_siendo_ambar():
    """Una línea suelta se arregla con «✏️ Corregir un dato»; no hace falta rehacerlo todo."""
    assert _veredicto({"line_amount_invalid"}, 1, False)[0] == "⚠️"


def test_las_fechas_se_leen_como_las_dice_la_gente():
    assert fecha_humana("2026-09-02") == "2 sep 2026"
    assert fecha_humana(None) == "sin fecha"


# ── El teclado de la revisión ────────────────────────────────────────────────

def _etiquetas(markup):
    return [b.text for fila in markup.inline_keyboard for b in fila]


def test_corregir_un_dato_sale_siempre_aunque_todo_cuadre():
    """Quien tiene el papel delante puede ver un error que el bot no ve."""
    etiquetas = _etiquetas(pantallas.teclado_revision(_vista(True), "2" * 36))
    assert etiquetas[0] == "✅ Confirmar"
    assert "✏️ Corregir un dato" in etiquetas


def test_tras_una_correccion_hay_deshacer():
    etiquetas = _etiquetas(pantallas.teclado_revision(_vista(True), "2" * 36, deshacer=True))
    assert "↩️ Deshacer" in etiquetas
    assert "✏️ Corregir otro" in etiquetas


def test_todos_los_callbacks_caben_en_64_bytes():
    vista = _vista(True, identity_questions=[{"line_no": 2, "review_id": "abcdef1234"}])
    markup = pantallas.teclado_revision(vista, "2" * 36, deshacer=True)
    for fila in markup.inline_keyboard:
        for boton in fila:
            assert len(boton.callback_data.encode()) <= 64, boton.callback_data


# ── Un albarán, un mensaje ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_la_revision_reescribe_el_acuse_de_recibo():
    bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())

    await pantallas.mostrar_revision(bot, 991, _vista(), "2" * 36, editar_message_id=77)

    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 77
    assert bot.edit_message_text.await_args.kwargs["parse_mode"] == "HTML"
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_si_el_acuse_ya_no_existe_se_manda_uno_nuevo():
    bot = SimpleNamespace(
        edit_message_text=AsyncMock(side_effect=RuntimeError("message to edit not found")),
        send_message=AsyncMock(),
    )

    await pantallas.mostrar_revision(bot, 991, _vista(), "2" * 36, editar_message_id=77)

    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_la_cabecera_del_cambio_va_delante_del_texto():
    bot = SimpleNamespace(send_message=AsyncMock())

    await pantallas.mostrar_revision(bot, 991, _vista(), "2" * 36, cabecera="✅ Fecha: 8 sep 2026")

    assert bot.send_message.await_args.kwargs["text"].startswith("✅ Fecha: 8 sep 2026\n\ntexto")


def test_los_textos_cortos_escapan_lo_que_viene_del_papel():
    texto = pantallas.texto_guardado("Frutas <Paco> & Hijos", 10)
    assert "&lt;Paco&gt; &amp; Hijos" in texto
    assert "<b>Guardado</b>" in texto


# ── Deshacer ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_deshacer_recupera_la_version_anterior(monkeypatch):
    """Cada corrección es una versión nueva y ninguna se borra: deshacer es
    volver a la anterior, y queda auditado como un cambio más."""
    ing = {"id": "2" * 36, "status": "needs_review", "metadata": {"candidate_artifact_id": "v3"}}
    versiones = [
        {"id": "v3", "attempt": 3, "payload": {"header": {"total": 3}, "lines": []}},
        {"id": "v2", "attempt": 2, "payload": {"header": {"total": 2}, "lines": []}},
        {"id": "v1", "attempt": 1, "payload": {"header": {"total": 1}, "lines": []}},
    ]
    publicado = {}

    async def publicar(ingestion, revised, label, user_id):
        publicado.update(revised=revised, label=label)
        return _vista()

    monkeypatch.setattr(review_service.db, "buscar_ingestion_por_referencia", AsyncMock(return_value=ing))
    monkeypatch.setattr(review_service.db, "listar_candidatos", AsyncMock(return_value=versiones))
    monkeypatch.setattr(review_service, "_publicar_candidato", publicar)

    await review_service.deshacer_ultima_correccion("22222222", settings.allowed_users[0])

    assert publicado["revised"]["header"]["total"] == 2          # la anterior, no la primera
    assert "Deshecho" in publicado["label"]


@pytest.mark.asyncio
async def test_sin_version_anterior_no_hay_nada_que_deshacer(monkeypatch):
    ing = {"id": "2" * 36, "status": "needs_review", "metadata": {"candidate_artifact_id": "v1"}}
    monkeypatch.setattr(review_service.db, "buscar_ingestion_por_referencia", AsyncMock(return_value=ing))
    monkeypatch.setattr(review_service.db, "listar_candidatos", AsyncMock(return_value=[
        {"id": "v1", "attempt": 1, "payload": {}},
    ]))

    with pytest.raises(ValueError, match="que deshacer"):
        await review_service.deshacer_ultima_correccion("22222222", settings.allowed_users[0])


@pytest.mark.asyncio
async def test_no_se_deshace_un_albaran_ya_guardado(monkeypatch):
    monkeypatch.setattr(review_service.db, "buscar_ingestion_por_referencia",
                        AsyncMock(return_value={"id": "2" * 36, "status": "confirmed", "metadata": {}}))
    with pytest.raises(ValueError, match="cerrado"):
        await review_service.deshacer_ultima_correccion("22222222", settings.allowed_users[0])


# ── Atrás en la entrada manual ───────────────────────────────────────────────

@pytest.fixture
def db_falsa(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(m, "db", db)
    m._manual_flows.clear()
    return db


@pytest.mark.asyncio
async def test_cada_paso_manual_tiene_sus_botones(db_falsa):
    await m.iniciar(CHAT)
    await m.manejar_texto(CHAT, "1")
    await m.manejar_texto(CHAT, "04/05/2026")
    assert ("← Cambiar la cabecera", "cabecera") in [b for fila in m.teclado(CHAT) for b in fila]

    await m.manejar_texto(CHAT, "Tomate 10 2\nFIN")
    etiquetas = [t for fila in m.teclado(CHAT) for t, _ in fila]
    assert etiquetas[:3] == ["Sin IVA", "IVA 10 %", "IVA 21 %"]
    assert "← Atrás" in etiquetas


@pytest.mark.asyncio
async def test_el_boton_de_iva_aplica_el_tipo_sobre_la_base(db_falsa):
    await m.iniciar(CHAT)
    await m.manejar_texto(CHAT, "1")
    await m.manejar_texto(CHAT, "04/05/2026")
    await m.manejar_texto(CHAT, "Tomate 10 2\nFIN")           # base 20,00

    await m.manejar_accion(CHAT, "iva10")

    flow = m._manual_flows[CHAT]
    assert flow["iva_manual"] == 2.0
    assert flow["total_manual"] == 22.0


@pytest.mark.asyncio
async def test_atras_vuelve_un_paso_sin_perder_los_productos(db_falsa):
    await m.iniciar(CHAT)
    await m.manejar_texto(CHAT, "1")
    await m.manejar_texto(CHAT, "04/05/2026")
    await m.manejar_texto(CHAT, "Tomate 10 2\nFIN")
    assert m._manual_flows[CHAT]["step"] == "total"

    await m.manejar_accion(CHAT, "atras")

    assert m._manual_flows[CHAT]["step"] == "productos"
    assert len(m._manual_flows[CHAT]["lineas"]) == 1


@pytest.mark.asyncio
async def test_atras_desde_el_resumen_permite_cambiar_el_iva(db_falsa):
    await m.iniciar(CHAT)
    await m.manejar_texto(CHAT, "1")
    await m.manejar_texto(CHAT, "04/05/2026")
    await m.manejar_texto(CHAT, "Tomate 10 2\nFIN")
    await m.manejar_accion(CHAT, "ok")
    await m.manejar_texto(CHAT, "NO")                          # forma de pago
    await m.manejar_texto(CHAT, "NO")                          # foto
    assert m._manual_flows[CHAT]["step"] == "confirmacion"

    texto = await m.manejar_accion(CHAT, "atras")

    assert m._manual_flows[CHAT]["step"] == "total"
    assert "suma de las líneas" in texto


@pytest.mark.asyncio
async def test_cancelar_desde_un_boton_borra_el_flujo(db_falsa):
    await m.iniciar(CHAT)
    await m.manejar_accion(CHAT, "cancelar")
    assert not m.flujo_activo(CHAT)
