"""El consumo de IA es del operador del servicio, nunca del restaurante.

Los dueños ven sus compras; lo que cuesta procesarlas es asunto de quien
mantiene el bot. Aquí se fija que ningún comando, menú ni respuesta se lo
enseñe a un usuario que no sea operador.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import bot
from src.config import settings


def _update(user_id: int, texto: str = ""):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, username="quien-sea"),
        effective_chat=SimpleNamespace(id=user_id),
        message=SimpleNamespace(reply_text=AsyncMock(), text=texto),
        callback_query=None,
    )


def _context():
    return SimpleNamespace(args=[], bot=SimpleNamespace(send_message=AsyncMock()))


@pytest.fixture
def roles(monkeypatch):
    """Dos usuarios autorizados; solo el primero opera el servicio."""
    dueño, operador = 111, 222
    monkeypatch.setattr(settings, "TELEGRAM_ALLOWED_USERS", f"{dueño},{operador}")
    monkeypatch.setattr(settings, "TELEGRAM_OPERATOR_USERS", str(operador))
    return SimpleNamespace(dueño=dueño, operador=operador)


def test_el_rol_de_operador_no_se_hereda_de_estar_autorizado(roles):
    assert bot._es_operador(_update(roles.operador)) is True
    assert bot._es_operador(_update(roles.dueño)) is False


@pytest.mark.parametrize("comando", ["cmd_costes", "cmd_metricas"])
@pytest.mark.asyncio
async def test_los_comandos_de_coste_no_existen_para_el_restaurante(roles, comando, monkeypatch):
    no_debe_consultarse = AsyncMock(side_effect=AssertionError("no debe leerse el gasto"))
    monkeypatch.setattr(bot.db, "desglose_costes_ai", no_debe_consultarse)
    monkeypatch.setattr(bot.db, "metricas_operativas", no_debe_consultarse)

    update = _update(roles.dueño)
    await getattr(bot, comando)(update, _context())

    respuesta = update.message.reply_text.await_args.args[0]
    assert "No conozco ese comando" in respuesta
    # Ni una pista de que exista un gasto detrás.
    assert "$" not in respuesta and "coste" not in respuesta.lower()
    no_debe_consultarse.assert_not_awaited()


@pytest.mark.asyncio
async def test_el_operador_si_ve_el_desglose(roles, monkeypatch):
    monkeypatch.setattr(bot.db, "metricas_operativas", AsyncMock(return_value={
        "ingestions": {"confirmed": 3}, "jobs": {}, "monthly_ai_cost_usd": 0.42,
        "oldest_review_hours": 0.0,
    }))
    update = _update(roles.operador)
    await bot.cmd_metricas(update, _context())
    assert "Coste IA del mes" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_el_boton_de_refrescar_costes_ignora_a_quien_no_opera(roles, monkeypatch):
    monkeypatch.setattr(
        bot.db, "desglose_costes_ai", AsyncMock(side_effect=AssertionError("no debe leerse")),
    )
    query = SimpleNamespace(data="cost:refresh", answer=AsyncMock(), edit_message_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=roles.dueño, username="dueño"),
        effective_chat=SimpleNamespace(id=roles.dueño),
        message=None, callback_query=query,
    )
    await bot.handle_callback(update, _context())
    query.edit_message_text.assert_not_awaited()


def test_la_presentacion_del_restaurante_no_nombra_costes():
    for texto in (bot._PRESENTACION, bot._AYUDA):
        minusculas = texto.lower()
        assert "/costes" not in minusculas
        assert "/metricas" not in minusculas
        assert "coste" not in minusculas and "consumo" not in minusculas


@pytest.mark.asyncio
async def test_el_asesor_sabe_quien_pregunta(roles, monkeypatch):
    """handle_text traslada el rol al asesor: si no, el dueño vería el gasto
    en cuanto preguntara '¿cuánto cuesta esto?'."""
    consultar = AsyncMock(return_value="Lo que necesites.")
    monkeypatch.setattr(bot, "consultar", consultar)
    monkeypatch.setattr(bot, "obtener_historial", lambda chat_id: [])
    monkeypatch.setattr(bot, "agregar_turno", lambda *a: None)
    monkeypatch.setattr(bot, "_mostrar_escribiendo", AsyncMock())
    monkeypatch.setattr(bot.manual_albaran, "flujo_activo", lambda chat_id: False)
    bot._CORRECCIONES_EN_CURSO.clear()

    for user_id, esperado in ((roles.dueño, False), (roles.operador, True)):
        await bot.handle_text(_update(user_id, "¿cuánto llevo gastado?"), _context())
        assert consultar.await_args.kwargs["es_operador"] is esperado
