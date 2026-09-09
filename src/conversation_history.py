"""
Historial conversacional en memoria por chat_id.

Cada turno guarda la pregunta, la respuesta (recortada) y qué consultas se
hicieron con qué parámetros. Con eso "¿y el mes pasado?" puede repetir la misma
consulta cambiando solo el periodo. Se olvida a los 30 minutos sin actividad:
una pregunta de por la tarde no debe heredar el contexto de por la mañana.
"""
from __future__ import annotations

import time
from collections import deque

MAX_HISTORY_TURNS = 6  # pares pregunta+respuesta por chat
CADUCIDAD_SEGUNDOS = 30 * 60
MAX_PREGUNTA = 300
MAX_RESPUESTA = 600

_history: dict[int, deque[dict]] = {}
_ultimo_uso: dict[int, float] = {}


def agregar_turno(
    chat_id: int, pregunta: str, respuesta: str, herramientas: list[dict] | None = None,
) -> None:
    """`herramientas`: [{"tool": nombre, "args": {...}}] tal y como se ejecutaron."""
    if chat_id not in _history:
        _history[chat_id] = deque(maxlen=MAX_HISTORY_TURNS)
    turno = {
        "pregunta": str(pregunta or "")[:MAX_PREGUNTA],
        "respuesta": str(respuesta or "")[:MAX_RESPUESTA],
    }
    if herramientas:
        turno["herramientas"] = list(herramientas)
    _history[chat_id].append(turno)
    _ultimo_uso[chat_id] = time.monotonic()


def obtener_historial(chat_id: int) -> list[dict]:
    ultimo = _ultimo_uso.get(chat_id)
    if ultimo is not None and time.monotonic() - ultimo > CADUCIDAD_SEGUNDOS:
        limpiar_historial(chat_id)
    return list(_history.get(chat_id, []))


def limpiar_historial(chat_id: int) -> None:
    _history.pop(chat_id, None)
    _ultimo_uso.pop(chat_id, None)
