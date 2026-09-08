"""Las pantallas del bot: teclados, textos cortos y cómo se mandan.

Un solo sitio para que el mensaje del OCR, el de corregir y el de la entrada
manual salgan iguales. Aquí viven las reglas de presentación que no dependen
del contenido del albarán:

  - todo se manda en HTML de Telegram (negrita para el veredicto y el total,
    <code> para la referencia), así que el texto ya viene escapado de quien
    lo compone;
  - la acción es el botón: ninguna frase que diga «pulsa X»;
  - un albarán es UN mensaje en el chat: el acuse de recibo se edita en sitio
    hasta convertirse en la revisión, en vez de mandar tres mensajes seguidos.
"""
from __future__ import annotations

import html
import logging
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .review_service import acciones_sugeridas, atajos_de_correccion

logger = logging.getLogger(__name__)

PARSE_MODE = "HTML"
_LIMITE_TELEGRAM = 3800


def _h(valor: Any) -> str:
    return html.escape(str(valor if valor is not None else ""), quote=False)


# ── Teclados ─────────────────────────────────────────────────────────────────

def teclado_revision(view, ingestion_id: str, *, deshacer: bool = False) -> InlineKeyboardMarkup:
    """Los botones de la revisión, en orden de lo más probable a lo más raro.

    Primero lo que resuelve (confirmar, o el arreglo de un toque), después lo
    que corrige, y al final lo que abandona. «✏️ Corregir un dato» sale
    SIEMPRE, aunque el bot lo dé todo por bueno: quien tiene el papel delante
    puede ver un error que el bot no ve.
    """
    version = str(getattr(view, "candidate_artifact_id", ""))[:12]
    suffix = f":{version}" if version else ""
    ref = ingestion_id[:8]
    filas: list[list[InlineKeyboardButton]] = []

    if view.can_approve:
        filas.append([InlineKeyboardButton(
            "✅ Confirmar", callback_data=f"rv:approve:{ingestion_id}{suffix}"
        )])
    if view.probable_duplicate:
        filas.append([
            InlineKeyboardButton("Es el mismo", callback_data=f"rv:duplicate:{ingestion_id}{suffix}"),
            InlineKeyboardButton("Es otro", callback_data=f"rv:notdup:{ingestion_id}{suffix}"),
        ])
    for q in getattr(view, "identity_questions", [])[:6]:
        rid = str(q.get("review_id") or "")[:8]
        if rid:
            filas.append([
                InlineKeyboardButton(f"L{q['line_no']}: sí, es el mismo", callback_data=f"rv:same:{ref}:{rid}"),
                InlineKeyboardButton(f"L{q['line_no']}: no, es otro", callback_data=f"rv:other:{ref}:{rid}"),
            ])
    # Arreglos de un toque: la solución ya hecha, solo hay que aceptarla.
    for texto, accion in acciones_sugeridas(view)[:3]:
        filas.append([InlineKeyboardButton(texto, callback_data=f"fix:{accion}:{ingestion_id}")])
    # Tras una corrección a mano, el dato que casi seguro sigue mal tiene botón propio.
    for texto, destino in atajos_de_correccion(view):
        filas.append([InlineKeyboardButton(texto, callback_data=f"ed:go:{ref}:{'|'.join(destino)}")])

    fila_editar = [InlineKeyboardButton(
        "✏️ Corregir otro" if deshacer else "✏️ Corregir un dato",
        callback_data=f"ed:menu:{ref}",
    )]
    if deshacer:
        fila_editar.insert(0, InlineKeyboardButton("↩️ Deshacer", callback_data=f"fix:undo:{ingestion_id}"))
    filas.append(fila_editar)
    filas.append([
        InlineKeyboardButton("✍️ Introducir a mano", callback_data=f"manual:start:{ingestion_id}"),
        InlineKeyboardButton("🚫 Rechazar", callback_data=f"rv:reject:{ingestion_id}{suffix}"),
    ])
    return InlineKeyboardMarkup(filas)


def teclado_fallo(ingestion_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Reintentar", callback_data=f"job:retry:{ingestion_id}")],
        [InlineKeyboardButton("✍️ Introducir a mano", callback_data=f"manual:start:{ingestion_id}")],
    ])


def teclado_no_es_albaran(ingestion_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✍️ Introducir a mano", callback_data=f"manual:start:{ingestion_id}"),
    ]])


def teclado_guardado(ingestion_id: str) -> InlineKeyboardMarkup:
    """Tras guardar, la única acción que tiene sentido: volver a abrirlo."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("↩️ Reabrir para corregir", callback_data=f"rv:reopen:{ingestion_id}"),
    ]])


def teclado_volver(callback: str, texto: str = "← Volver") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(texto, callback_data=callback)]])


# ── Textos cortos ────────────────────────────────────────────────────────────
# Mismo esqueleto que la revisión: veredicto en negrita, una línea de quién,
# y como mucho una frase de qué hacer.

def texto_recibido(posicion: int = 0) -> str:
    cola = f" · {posicion - 1} por delante" if posicion > 1 else ""
    return f"📥 <b>Recibido</b> · leyendo el albarán…{cola}"


def texto_guardado(proveedor: str | None, total: Any, *, manual: bool = False) -> str:
    quien = _h(proveedor or "Proveedor desconocido")
    try:
        importe = f"{float(total):,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        importe = "sin total"
    nota = (
        "Registrado como entrada manual. Para cambiarlo: /anular y otra entrada."
        if manual else "Ya cuenta para las consultas. Si ves un error, reábrelo."
    )
    return f"✅ <b>Guardado</b>\n{quien} · {importe}\n\n{nota}"


def texto_fallo_tecnico() -> str:
    return (
        "❌ <b>No he podido procesarlo</b>\n"
        "La foto está guardada. Suele ser un corte momentáneo: prueba otra vez, "
        "o mételo a mano con esta misma foto."
    )


def texto_no_es_albaran() -> str:
    return (
        "🔴 <b>No parece un albarán</b>\n"
        "Parece un ticket u otro tipo de documento. Si sí lo es, mételo a mano "
        "y se guarda con esta foto."
    )


def texto_foto_repetida(estado: str, referencia: str) -> str:
    estados = {
        "confirmed": "ya está guardada como albarán",
        "needs_review": "está pendiente de revisar",
        "queued": "se está leyendo ahora mismo",
        "processing": "se está leyendo ahora mismo",
        "failed": "falló al leerse; puedes reintentar",
        "rejected": "se descartó; puedes meterla a mano",
    }
    return (
        f"⚠️ <b>Esta foto ya la tengo</b>\n"
        f"{estados.get(estado, estado)} · <code>ref {referencia}</code>"
    )


def texto_rechazado(duplicado: bool = False) -> str:
    return (
        "🚫 <b>Marcado como duplicado</b>\nNo se ha guardado nada."
        if duplicado else
        "🚫 <b>Rechazado</b>\nLa foto se conserva; no cuenta para nada."
    )


# ── Envío ────────────────────────────────────────────────────────────────────

def paginar(texto: str, limite: int = _LIMITE_TELEGRAM) -> list[str]:
    """Parte sin cortar líneas ni superar el límite de Telegram."""
    paginas: list[str] = []
    actual = ""
    for linea in texto.splitlines() or [""]:
        trozos = [linea[i:i + limite] for i in range(0, len(linea), limite)] or [""]
        for trozo in trozos:
            candidata = f"{actual}\n{trozo}" if actual else trozo
            if len(candidata) > limite:
                paginas.append(actual)
                actual = trozo
            else:
                actual = candidata
    if actual or not paginas:
        paginas.append(actual)
    return paginas


async def mostrar_revision(
    bot, chat_id: int, view, ingestion_id: str, *,
    editar_message_id: int | None = None, deshacer: bool = False,
    cabecera: str | None = None,
) -> None:
    """Pinta la revisión: editando el mensaje anterior si se puede, si no, nuevo.

    `cabecera` va delante del texto (p. ej. «✅ Fecha: 2 sep 2026» tras una
    corrección), para que lo primero que se lea sea lo que acaba de pasar.
    """
    texto = f"{cabecera}\n\n{view.text}" if cabecera else view.text
    paginas = paginar(texto)
    teclado = teclado_revision(view, ingestion_id, deshacer=deshacer)
    if editar_message_id is not None and len(paginas) == 1:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=editar_message_id, text=paginas[0],
                reply_markup=teclado, parse_mode=PARSE_MODE,
            )
            return
        except Exception as exc:          # el mensaje ya no existe, o es idéntico
            logger.info("No se pudo editar el mensaje %s: %s", editar_message_id, exc)
    for i, pagina in enumerate(paginas):
        await bot.send_message(
            chat_id=chat_id, text=pagina, parse_mode=PARSE_MODE,
            reply_markup=teclado if i == len(paginas) - 1 else None,
        )
