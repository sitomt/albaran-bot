"""
Historial conversacional en memoria por chat_id.
Permite que el motor de consultas resuelva referencias a turnos anteriores.
"""
from __future__ import annotations

from collections import deque

MAX_HISTORY_TURNS = 5  # pares pregunta+respuesta por chat

_history: dict[int, deque[dict]] = {}


def agregar_turno(
    chat_id: int, pregunta: str, respuesta: str, intent: dict | None = None,
) -> None:
    """`intent` es cómo se interpretó la pregunta (tipo, producto, proveedor).

    Sin él, "¿y cuánto me han costado?" tras "¿cuántas anchoas he comprado?" no
    tiene forma de saber que la anterior fue una pregunta de cantidad sobre
    anchoas y vuelve a contestar lo mismo.
    """
    if chat_id not in _history:
        _history[chat_id] = deque(maxlen=MAX_HISTORY_TURNS)
    turno = {"pregunta": pregunta, "respuesta": respuesta}
    if intent:
        turno["intent"] = intent
    _history[chat_id].append(turno)


def obtener_historial(chat_id: int) -> list[dict]:
    return list(_history.get(chat_id, []))


def limpiar_historial(chat_id: int) -> None:
    _history.pop(chat_id, None)
