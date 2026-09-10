"""
Bot de Telegram — Gestor de Compras.
Punto de entrada del sistema. Arranca con: python src/bot.py
"""
from __future__ import annotations

import asyncio
import fcntl
import logging
import io
import os
import re
import sys
from datetime import date, datetime, time, timedelta, timezone

import pytz
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Update,
)
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from .config import settings
from . import supabase_client as db
from . import manual_albaran
from . import categorias, query_tools
from .query_engine import consultar, redactar_informe
from .query_tools import ToolError
from .queue_manager import start_durable_workers
from .conversation_history import agregar_turno, obtener_historial, limpiar_historial
from . import pantallas, review_service
from .intake_service import receive_image
from .ingestion_service import close_mistral_client
from .review_service import (
    approve_all,
    build_review_view,
    campos_de_cabecera,
    campos_de_linea,
    correct_candidate,
    deshacer_ultima_correccion,
    reabrir_albaran_guardado,
    lineas_corregibles,
    pregunta_de_correccion,
    reject_ingestion,
    titulo_de_linea,
)

logging.basicConfig(
    format="%(asctime)s — %(name)s — %(levelname)s — %(message)s",
    level=logging.INFO,
)

# httpx registra la URL completa de cada petición, y la de Telegram lleva el
# token del bot incrustado en la ruta. A INFO acabaría en claro en los logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _usuario_autorizado(update: Update) -> bool:
    """La configuración ya valida una whitelist no vacía; nunca falla abierto."""
    return bool(update.effective_user and update.effective_user.id in settings.allowed_users)


def _es_operador(update: Update) -> bool:
    """Quien opera el servicio (tú), no los dueños del restaurante.

    El gasto de IA es un asunto del proveedor del servicio: los dueños ven sus
    compras, nunca lo que cuesta procesarlas.
    """
    return bool(
        update.effective_user and update.effective_user.id in settings.operator_users
    )


async def _solo_operador(update: Update) -> None:
    """Un comando técnico no existe para quien no lo opera."""
    await update.message.reply_text("No conozco ese comando. Escribe /ayuda para ver qué puedo hacer.")


async def _rechazar(update: Update) -> None:
    await update.message.reply_text("No tienes acceso a este sistema.")
    logger.warning("Acceso denegado a user_id=%s username=%s", update.effective_user.id, update.effective_user.username)
logger = logging.getLogger(__name__)

_ZONA_HORARIA = pytz.timezone("Europe/Madrid")
_last_alert_signature: tuple[str, ...] = ()

_PRESENTACION = """\
Gestor de Compras

Mándame fotos de albaranes para registrarlos. Y pregúntame lo que quieras sobre tus compras, como se lo preguntarías a un encargado: cuánto llevas gastado, qué ha subido de precio, con quién gastas más, qué le compras a cada proveedor… Puedes seguir la conversación ("¿y el mes pasado?", "desglósamelo por proveedor").

/ayuda — Ejemplos de preguntas
/resumen — Resumen de la semana
/manual — Registrar un albarán a mano (manuscritos, OCR fallido)
/revisiones — Albaranes pendientes de revisión
/revisar — Revisar un albarán pendiente
/corregir — Corregir un candidato pendiente
/ultimos — Últimos albaranes y sus referencias
/detalle — Ver cifras y productos de un albarán
/proveedores — Proveedores registrados
/categoria — Cambiar la familia de un producto (pescado, carne, bebida…)
/anular — Archivar un albarán confirmado incorrecto
/reintentar — Reprocesar un documento fallido
/estado — Cola de procesamiento
/feedback [REFERENCIA] texto — Enviar una observación general o sobre un documento
"""

_AYUDA = """\
Pregúntame con tus palabras. Algunos ejemplos:

Gasto
· ¿Cuánto llevo gastado este mes? ¿Y comparado con el anterior?
· ¿Con qué proveedor gasto más y qué porcentaje es?
· ¿Cuánto IVA soporté en mayo?
· ¿Cuántos albaranes tengo de Makro y cuál fue el más caro?

Precios
· ¿A cuánto me sale el tomate entero? ¿Ha subido?
· ¿Qué productos han subido más de un 10% este trimestre?
· ¿Quién me vende más barato el atún?
· ¿Me han cobrado algo por encima de lo habitual?

Compras y hábitos
· ¿Qué le compro a Caja Gómez?
· ¿Cuándo compré anchoas por última vez y cada cuánto las compro?
· ¿Qué productos he dejado de comprar este mes?
· ¿Cuánto gasto en pescado? ¿Y en bebida?

Seguimientos
· "¿Y el mes pasado?", "¿y por proveedor?", "desglósamelo", "¿cuál era el más caro?"

Operación
· ¿Tengo algo pendiente de revisar?
· ¿Cuál es la referencia del último albarán de Lucas Caballero?

Para corregir datos:
/corregir REFERENCIA total 370,38
/corregir REFERENCIA linea 2 cantidad 3
/corregir REFERENCIA linea 2 precio 4,84
/corregir REFERENCIA linea 2 importe 14,52

Usa /ultimos para encontrar referencias y /detalle REFERENCIA para comprobar cifras.

Para cambiar la familia de un producto:
/categoria anchoas despensa
/categoria pollo carne
(familias: pescado, marisco, carne, charcuteria, lacteos, fruta_verdura, despensa, bebida, limpieza, otros)

Para enviar feedback:
/feedback El flujo manual tarda demasiado
/feedback REFERENCIA El importe de la línea 2 salió mal
"""


# ── Comandos ──────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    limpiar_historial(update.effective_chat.id)
    await update.message.reply_text(_PRESENTACION)


async def cmd_estado(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    try:
        conteo = await db.contar_jobs_por_estado()
        texto = (
            f"Cola de procesamiento:\n"
            f"Procesados: {conteo['completado']} | "
            f"En espera: {conteo['pendiente'] + conteo['procesando']} | "
            f"Con error: {conteo['error']}"
        )
    except Exception as e:
        logger.error("No se pudo obtener el estado: %s", e, exc_info=True)
        texto = "No se pudo obtener el estado en este momento."
    await update.message.reply_text(texto)


async def cmd_resumen(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    hoy = date.today()
    lunes = hoy - timedelta(days=hoy.weekday())
    await _mostrar_escribiendo(context, update.effective_chat.id)
    try:
        respuesta = await _informe_periodo(
            f"Resumen de esta semana, del {lunes.strftime('%d/%m/%Y')} al {hoy.strftime('%d/%m/%Y')}",
            lunes, hoy, update.effective_user.id,
        )
    except Exception as exc:
        logger.error("No se pudo generar el resumen: %s", exc, exc_info=True)
        respuesta = "No pude preparar el resumen ahora mismo. Inténtalo en unos minutos."
    await update.message.reply_text(respuesta)


async def _informe_periodo(titulo: str, desde: date, hasta: date, user_id: int | None) -> str:
    """Los datos salen de las mismas herramientas que usa el asesor; el modelo
    solo los redacta. Así el resumen incluye de verdad la variación de precios."""
    ctx = query_tools.ToolContext(user_id=user_id)
    args = {"desde": desde.isoformat(), "hasta": hasta.isoformat()}
    gasto, proveedores, productos, precios = await asyncio.gather(
        query_tools.ejecutar("gasto_periodo", {**args, "agrupacion": "dia"}, ctx),
        query_tools.ejecutar("gasto_por_proveedor", {**args, "limit": 5}, ctx),
        query_tools.ejecutar("gasto_por_producto", {**args, "limit": 8}, ctx),
        query_tools.ejecutar("variacion_precios", {**args, "umbral_pct": 5, "limit": 8}, ctx),
    )
    datos = {
        "gasto": gasto.get("datos", gasto), "proveedores": proveedores.get("datos", proveedores),
        "productos": productos.get("datos", productos), "precios": precios.get("datos", precios),
    }
    n = (gasto.get("datos") or {}).get("n_albaranes") if isinstance(gasto.get("datos"), dict) else None
    if not n:
        anterior = (gasto.get("datos") or {}).get("periodo_anterior") or {}
        extra = ""
        if anterior.get("total"):
            extra = (
                f" En el periodo anterior ({anterior.get('desde')} a {anterior.get('hasta')}) "
                f"hubo {anterior.get('n_albaranes')} albaranes por {_money(anterior.get('total'))}€."
            )
        return f"No hay albaranes confirmados entre el {desde.strftime('%d/%m')} y el {hasta.strftime('%d/%m/%Y')}.{extra}"
    return await redactar_informe(titulo, datos, user_id)


async def _mostrar_escribiendo(context: CallbackContext, chat_id: int) -> None:
    """Un turno del asesor puede tardar varios segundos: que se vea que trabaja."""
    try:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception:
        pass


def _programar_categorizacion() -> None:
    """Tras confirmar un albarán han podido nacer fichas sin categoría. Se
    rellenan en segundo plano; un fallo aquí nunca afecta a la confirmación."""
    try:
        asyncio.get_running_loop().create_task(categorias.categorizar_pendientes())
    except RuntimeError:
        pass


async def cmd_categoria(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    args = list(context.args or [])
    if len(args) < 2:
        await update.message.reply_text(
            "Uso: /categoria PRODUCTO FAMILIA. Por ejemplo: /categoria anchoas despensa\n"
            "Familias: " + ", ".join(query_tools.CATEGORIAS)
        )
        return
    producto = " ".join(args[:-1])
    try:
        actualizadas = await categorias.fijar_categoria(producto, args[-1], update.effective_user.id)
    except ToolError as exc:
        await update.message.reply_text(str(exc)[0].upper() + str(exc)[1:] + ".")
        return
    except Exception as exc:
        logger.error("No se pudo cambiar la categoría: %s", exc, exc_info=True)
        await update.message.reply_text("No pude cambiar la categoría ahora mismo.")
        return
    if not actualizadas:
        await update.message.reply_text(f"No encontré ningún producto que encaje con «{producto}».")
        return
    familia = query_tools.CATEGORIAS_LEGIBLES.get(args[-1].lower(), args[-1])
    await update.message.reply_text(
        f"Hecho: {len(actualizadas)} producto(s) ahora en «{familia}»:\n· " + "\n· ".join(actualizadas)
    )


async def cmd_proveedores(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    try:
        proveedores = await db.listar_proveedores()
        if not proveedores:
            await update.message.reply_text("No hay proveedores registrados aún.")
            return
        lineas = ["Proveedores registrados:\n"]
        for p in proveedores:
            linea = p['nombre']
            if p.get("nif"):
                linea += f" ({p['nif']})"
            if p.get("forma_pago_habitual"):
                linea += f" — {p['forma_pago_habitual']}"
            lineas.append(linea)
        await update.message.reply_text("\n".join(lineas))
    except Exception as e:
        logger.error("Error al obtener proveedores: %s", e, exc_info=True)
        await update.message.reply_text("No pude obtener los proveedores en este momento.")


def _money(value: object) -> str:
    if value in (None, ""):
        return "—"
    try:
        return f"{float(value):.2f}".replace(".", ",")
    except (TypeError, ValueError):
        return str(value)


async def cmd_ultimos(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    try:
        rows = await db.listar_albaranes_recientes(10)
        if not rows:
            await update.message.reply_text("Todavía no hay albaranes registrados.")
            return
        lines = ["Últimos albaranes:"]
        for row in rows:
            provider = (row.get("proveedores") or {}).get("nombre") or "Proveedor desconocido"
            status = "archivado" if row.get("status") == "archived" else "confirmado"
            lines.append(
                f"• {str(row['id'])[:8]} — {provider} — {row.get('fecha') or 'sin fecha'} — "
                f"{_money(row.get('total'))}€ ({status})"
            )
        lines.append("\nUsa /detalle REFERENCIA para ver productos y cifras.")
        await update.message.reply_text("\n".join(lines)[:4000])
    except Exception as exc:
        logger.error("No se pudieron listar albaranes: %s", exc, exc_info=True)
        await update.message.reply_text("No pude obtener los últimos albaranes.")


async def cmd_detalle(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if not context.args:
        await update.message.reply_text("Uso: /detalle REFERENCIA. Encuéntrala con /ultimos.")
        return
    try:
        row = await db.obtener_detalle_albaran(context.args[0])
        if not row:
            await update.message.reply_text("Referencia no encontrada o ambigua.")
            return
        provider = (row.get("proveedores") or {}).get("nombre") or "Proveedor desconocido"
        lines = [
            f"Albarán {str(row['id'])[:8]} — {provider}",
            f"Nº {row.get('numero_albaran') or '—'} | {row.get('fecha') or 'sin fecha'}",
            f"Base {_money(row.get('base_imponible'))}€ + IVA {_money(row.get('total_iva'))}€ "
            f"= TOTAL {_money(row.get('total'))}€",
            f"Estado: {row.get('status') or 'confirmado'} | Origen: {row.get('origen') or '—'}",
            "",
            "Productos:",
        ]
        for index, item in enumerate(row.get("lineas") or [], start=1):
            line_no = item.get("line_no") or index
            lines.append(
                f"{line_no}. {item.get('descripcion_limpia') or 'Sin nombre'} — "
                f"{item.get('cantidad')} {item.get('unidad') or 'ud'} × "
                f"{_money(item.get('precio_unitario'))}€ = {_money(item.get('importe_neto'))}€"
            )
        lines.append(
            f"\nSi algo está mal y aún está pendiente: /corregir {str(row['id'])[:8]} …\n"
            f"Si ya está confirmado: /anular {str(row['id'])[:8]} motivo y vuelve a crearlo con /manual."
        )
        await update.message.reply_text("\n".join(lines)[:4000])
    except Exception as exc:
        logger.error("No se pudo cargar el detalle: %s", exc, exc_info=True)
        await update.message.reply_text("No pude cargar ese albarán.")


async def cmd_ayuda(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    await update.message.reply_text(_AYUDA)


async def cmd_revisiones(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    try:
        pendientes = await db.listar_ingestions_pendientes_revision(update.effective_user.id)
        if not pendientes:
            await update.message.reply_text("No hay albaranes pendientes de revisión.")
            return
        rows = ["Albaranes pendientes de revisión:"]
        for item in pendientes:
            meta = item.get("metadata") or {}
            open_reviews = [
                review for review in (item.get("review_items") or [])
                if review.get("status") == "open"
            ]
            rows.append(
                f"{item['id'][:8]} — {meta.get('provider', '?')} — "
                f"{meta.get('total', '—')}€ — {len(open_reviews)} avisos"
            )
        rows.append("\nUsa /revisar REFERENCIA, por ejemplo /revisar " + pendientes[0]["id"][:8])
        await update.message.reply_text("\n".join(rows))
    except Exception as e:
        logger.error("Error al obtener revisiones: %s", e, exc_info=True)
        await update.message.reply_text("No pude obtener las revisiones en este momento.")


async def cmd_revisar(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if not context.args:
        await cmd_revisiones(update, context)
        return
    ingestion = await db.buscar_ingestion_por_referencia(
        context.args[0], update.effective_user.id
    )
    if not ingestion:
        await update.message.reply_text("Referencia no encontrada o ambigua.")
        return
    try:
        view = await build_review_view(ingestion["id"], update.effective_user.id)
        await _reply_review_command(update, context, view, ingestion["id"])
    except Exception as exc:
        logger.error("No se pudo abrir la revisión: %s", exc, exc_info=True)
        await update.message.reply_text("No pude abrir esa revisión. Consulta /revisiones.")


async def cmd_editar(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if len(context.args) < 3:
        await update.message.reply_text(
            "Uso:\n/editar REFERENCIA total 123,45\n"
            "/editar REFERENCIA linea 2 importe 47,25\n"
            "/editar REFERENCIA linea 2 nombre Sardina"
        )
        return
    try:
        view = await correct_candidate(
            context.args[0], update.effective_user.id, context.args[1:]
        )
        await _reply_review_command(update, context, view, view.ingestion_id)
    except Exception as exc:
        logger.error("No se pudo corregir el candidato: %s", exc, exc_info=True)
        await update.message.reply_text("No pude aplicar esa corrección. Revisa el formato con /revisar.")


async def cmd_reintentar(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if not context.args:
        await update.message.reply_text("Uso: /reintentar REFERENCIA")
        return
    ingestion = await db.buscar_ingestion_por_referencia(context.args[0], update.effective_user.id)
    if not ingestion:
        await update.message.reply_text("Referencia no encontrada o ambigua.")
        return
    if await db.reintentar_ingestion_fallida(ingestion["id"], update.effective_user.id):
        await update.message.reply_text(
            f"Documento puesto de nuevo en cola. Referencia: {ingestion['id'][:8]}"
        )
    else:
        await update.message.reply_text("Ese documento no está fallido o ya se está procesando.")


async def cmd_metricas(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if not _es_operador(update):
        await _solo_operador(update)
        return
    try:
        metrics = await db.metricas_operativas()
        ing = metrics["ingestions"]
        await update.message.reply_text(
            "Estado operativo\n"
            f"Pendientes: {ing.get('queued', 0) + ing.get('processing', 0)}\n"
            f"Por revisar: {ing.get('needs_review', 0)}\n"
            f"Confirmados: {ing.get('confirmed', 0)}\n"
            f"Fallidos: {ing.get('failed', 0)}\n"
            f"Coste IA del mes: ${metrics['monthly_ai_cost_usd']:.4f} / "
            f"${settings.MONTHLY_AI_BUDGET_USD:.2f}\n"
            "Usa /costes para ver OCR, modelos, tokens y llamadas."
        )
    except Exception as exc:
        logger.error("No se pudieron cargar métricas: %s", exc, exc_info=True)
        await update.message.reply_text("No pude obtener las métricas en este momento.")


_COST_OPERATION_LABELS = {
    "ocr": "OCR",
    "classification": "Clasificación visual",
    "extraction": "Extracción del albarán",
    "query_classification": "Clasificación de consulta",
    "query_response": "Respuesta de consulta",
}


def _format_cost(value: float) -> str:
    decimals = 6 if abs(value) < 0.01 else 4
    return f"${value:.{decimals}f}"


def _format_cost_report(report: dict) -> str:
    lines = [
        "Costes en tiempo real",
        f"Actualizado: {str(report['as_of'])[11:19]} (Madrid)",
        "",
        f"IA hoy: {_format_cost(report['ai_today_usd'])}",
        f"IA este mes: {_format_cost(report['ai_month_usd'])} / "
        f"{_format_cost(report['ai_budget_usd'])} ({report['budget_pct']:.1f}%)",
        f"Fijos devengados: {_format_cost(report['fixed_accrued_usd'])}",
        f"Total devengado estimado: {_format_cost(report['total_accrued_usd'])}",
        f"Consumo actual + fijos del mes: {_format_cost(report['projected_committed_usd'])}",
        f"Proyección al ritmo actual: {_format_cost(report['total_run_rate_projection_usd'])}",
        "",
        "Desglose medido del mes:",
    ]
    if not report["breakdown"]:
        lines.append("• Todavía no hay llamadas registradas.")
    for item in report["breakdown"][:12]:
        label = _COST_OPERATION_LABELS.get(item["operation"], item["operation"])
        usage = []
        if item["pages"]:
            usage.append(f"{item['pages']} pág.")
        if item["input_tokens"] or item["output_tokens"]:
            usage.append(f"{item['input_tokens']:,} in / {item['output_tokens']:,} out tok")
        if item.get("retries"):
            usage.append(f"{item['retries']} llamadas de reintento")
        if item.get("invalid_responses"):
            usage.append(f"{item['invalid_responses']} respuestas inválidas facturadas")
        usage_text = " | " + " | ".join(usage) if usage else ""
        lines.append(
            f"• {label} [{item['model']}]: {_format_cost(item['cost_month_usd'])} "
            f"({item['calls']} llamadas; media {_format_cost(item['average_cost_usd'])}; "
            f"hoy {item['calls_today']}){usage_text}"
        )
    fixed = report["fixed"]
    if report.get("by_user"):
        lines.extend(["", "Por usuario este mes:"])
        for item in report["by_user"]:
            label = "Sistema" if item["user_id"] == "system" else f"Telegram {item['user_id']}"
            lines.append(
                f"• {label}: {_format_cost(item['cost_month_usd'])} "
                f"({item['calls']} llamadas)"
            )
    lines.extend([
        "",
        "Costes fijos configurados:",
        f"• Hosting: {_format_cost(fixed['hosting'])}/mes",
        f"• Supabase: {_format_cost(fixed['supabase'])}/mes",
        f"• Otros: {_format_cost(fixed['other'])}/mes",
        "",
        f"Documentos con consumo: {report['documents_with_usage']} | "
        f"Media IA/documento: {_format_cost(report['average_ai_per_document_usd'])}",
    ])
    if report["latest"]:
        lines.extend(["", "Últimas llamadas:"])
        for item in report["latest"][:5]:
            label = _COST_OPERATION_LABELS.get(item["operation"], item["operation"])
            reference = (
                f" doc {str(item['ingestion_id'])[:8]}" if item.get("ingestion_id") else ""
            )
            lines.append(
                f"• {str(item['created_at'])[11:19]} {label}{reference}: "
                f"{_format_cost(item['cost_usd'])}"
            )
    if report["fixed_monthly_usd"] == 0:
        lines.extend([
            "",
            "Aviso: los costes fijos están a 0 hasta configurarlos en el entorno.",
        ])
    if report.get("unpersisted_events"):
        lines.extend([
            "",
            f"⚠️ {report['unpersisted_events']} consumos están protegidos localmente y pendientes "
            "de sincronizar con Supabase.",
        ])
    if report.get("total_budget_usd"):
        lines.append(
            f"Presupuesto total: {_format_cost(report['total_budget_usd'])} "
            f"({report['total_budget_pct']:.1f}% comprometido)"
        )
    return "\n".join(lines)[:4000]


async def cmd_costes(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if not _es_operador(update):
        await _solo_operador(update)
        return
    try:
        report = await db.desglose_costes_ai()
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Actualizar", callback_data="cost:refresh")
        ]])
        await update.message.reply_text(_format_cost_report(report), reply_markup=markup)
    except Exception as exc:
        logger.error("No se pudo cargar el desglose de costes: %s", exc, exc_info=True)
        await update.message.reply_text("No pude obtener el desglose de costes.")


async def cmd_feedback(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    args = list(context.args)
    if not args:
        await update.message.reply_text(
            "Uso: /feedback escribe aquí lo ocurrido, o "
            "/feedback REFERENCIA explica el problema del documento"
        )
        return
    ingestion_id = None
    reference = args[0]
    if re.fullmatch(r"[0-9a-fA-F]{6,36}", reference):
        ingestion = await db.buscar_ingestion_por_referencia(
            reference, update.effective_user.id
        )
        if not ingestion:
            await update.message.reply_text(
                "La referencia de feedback no existe o es ambigua. "
                "Compruébala con /revisiones."
            )
            return
        ingestion_id = ingestion["id"]
        args = args[1:]
        if not args:
            await update.message.reply_text(
                f"Escribe qué ocurrió después de la referencia {reference}."
            )
            return
    message = " ".join(args).strip()
    if not message:
        await update.message.reply_text("El texto del feedback no puede estar vacío.")
        return
    await db.registrar_evento_auditoria(
        "user.feedback", actor_type="telegram_user", actor_id=str(update.effective_user.id),
        ingestion_id=ingestion_id, data={"message": message[:1500]},
    )
    if settings.TELEGRAM_ADMIN_CHAT_ID and int(settings.TELEGRAM_ADMIN_CHAT_ID) != update.effective_chat.id:
        try:
            await context.bot.send_message(
                chat_id=int(settings.TELEGRAM_ADMIN_CHAT_ID),
                text=(
                    f"Nuevo feedback del usuario {update.effective_user.id}"
                    f"{f' sobre {reference}' if ingestion_id else ''}:\n{message[:1500]}"
                ),
            )
        except Exception as exc:
            logger.warning("Feedback guardado pero no notificado al administrador: %s", exc)
    await update.message.reply_text(
        "Feedback guardado y asociado al documento."
        if ingestion_id else "Feedback general guardado. Queda registrado para revisarlo."
    )


async def cmd_reabrir(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if not context.args:
        await update.message.reply_text("Uso: /reabrir REFERENCIA — vuelve a abrir un albarán guardado para corregirlo.")
        return
    try:
        view = await reabrir_albaran_guardado(context.args[0], update.effective_user.id)
        await _reply_review_command(update, context, view, view.ingestion_id)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
    except Exception as exc:
        logger.error("No se pudo reabrir el albarán: %s", exc, exc_info=True)
        await update.message.reply_text("No pude reabrir ese albarán.")


async def cmd_anular(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    if len(context.args) < 2:
        await update.message.reply_text(
            "Uso: /anular REFERENCIA motivo. Después introduce la versión correcta con /manual."
        )
        return
    albaran = await db.buscar_albaran_por_referencia(context.args[0])
    if not albaran:
        await update.message.reply_text("Referencia no encontrada o ambigua.")
        return
    reason = " ".join(context.args[1:]).strip()
    try:
        await db.archivar_albaran(albaran["id"], update.effective_user.id, reason)
        await update.message.reply_text(
            "Albarán archivado sin borrar su trazabilidad. Usa /manual para registrar la versión correcta."
        )
    except Exception as exc:
        logger.error("No se pudo archivar el albarán: %s", exc, exc_info=True)
        await update.message.reply_text("No pude archivar ese albarán.")


# ── Entrada manual de albaranes (/manual) ───────────────────────────────────────

async def cmd_manual(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    chat_id = update.effective_chat.id
    if context.args:
        ingestion = await db.buscar_ingestion_por_referencia(
            context.args[0], update.effective_user.id
        )
        if not ingestion:
            await update.message.reply_text("Referencia no encontrada o ambigua.")
            return
        try:
            texto = await manual_albaran.iniciar_desde_ingestion(
                chat_id, update.effective_user.id, ingestion["id"]
            )
        except ValueError as exc:
            await update.message.reply_text(str(exc))
            return
    else:
        texto = await manual_albaran.iniciar(chat_id, update.effective_user.id)
    await update.message.reply_text(texto, reply_markup=_teclado_manual(chat_id), parse_mode=pantallas.PARSE_MODE)


async def cmd_cancelar(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    chat_id = update.effective_chat.id
    if manual_albaran.flujo_activo(chat_id):
        await update.message.reply_text(manual_albaran.cancelar(chat_id), parse_mode=pantallas.PARSE_MODE)
    else:
        await update.message.reply_text("No hay ninguna entrada manual en curso.")


async def cmd_corregir(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    chat_id = update.effective_chat.id
    if manual_albaran.flujo_activo(chat_id) and not context.args:
        await update.message.reply_text(manual_albaran.corregir_ultimo(chat_id), parse_mode=pantallas.PARSE_MODE)
        return
    if context.args:
        await cmd_editar(update, context)
        return
    await update.message.reply_text(
        "Para corregir un candidato pendiente:\n"
        "/corregir REFERENCIA total 123,45\n"
        "/corregir REFERENCIA linea 2 importe 47,25\n"
        "/corregir REFERENCIA linea 2 nombre Sardina\n\n"
        "Consulta /revisiones. Durante una entrada /manual, /corregir borra el último producto."
    )


def _review_markup(view, ingestion_id: str) -> InlineKeyboardMarkup:
    return pantallas.teclado_revision(view, ingestion_id)


def _split_telegram_text(text: str, limit: int = 3800) -> list[str]:
    return pantallas.paginar(text, limit)


def _teclado_manual(chat_id: int) -> InlineKeyboardMarkup | None:
    """Los botones del paso actual de la entrada manual, si los hay."""
    filas = manual_albaran.teclado(chat_id)
    if not filas:
        return None
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(texto, callback_data=f"mn:{accion}") for texto, accion in fila]
        for fila in filas
    ])


async def _send_review_original(bot, chat_id: int, ingestion_id: str) -> None:
    try:
        ingestion = await db.obtener_ingestion(ingestion_id)
        bucket = (ingestion or {}).get("storage_bucket")
        path = (ingestion or {}).get("storage_path")
        if not bucket or not path:
            return
        content = await db.descargar_original_privado(bucket, path)
        stream = io.BytesIO(content)
        stream.name = str(path).rsplit("/", 1)[-1] or f"{ingestion_id[:8]}.jpg"
        await bot.send_document(
            chat_id=chat_id,
            document=InputFile(stream, filename=stream.name),
            caption=f"Original privado — referencia {ingestion_id[:8]}",
        )
    except Exception as exc:
        logger.warning("No se pudo adjuntar el original de %s: %s", ingestion_id, exc)


async def _reply_review_command(update, context, view, ingestion_id: str) -> None:
    bot_instance = getattr(context, "bot", None)
    if bot_instance is not None:
        await _send_review_original(bot_instance, update.effective_chat.id, ingestion_id)
    pages = _split_telegram_text(view.text)
    for index, page in enumerate(pages):
        await update.message.reply_text(
            page, parse_mode=pantallas.PARSE_MODE,
            reply_markup=_review_markup(view, ingestion_id) if index == len(pages) - 1 else None,
        )


async def _send_review_callback(
    context, chat_id: int, view, ingestion_id: str, *,
    editar: int | None = None, cabecera: str | None = None, deshacer: bool = False,
) -> None:
    """Pinta la revisión. Si se le da un `editar`, reescribe ese mensaje en vez
    de mandar otro: un albarán es un solo mensaje que evoluciona en el chat.

    La foto original solo se adjunta al abrir la revisión por comando
    (`_reply_review_command`): aquí ya está en el chat, y volver a bajarla de
    Storage y subirla a Telegram por cada dato corregido llenaba la
    conversación de copias."""
    await pantallas.mostrar_revision(
        context.bot, chat_id, view, ingestion_id,
        editar_message_id=editar, cabecera=cabecera, deshacer=deshacer,
    )


# ── Corrección guiada de un dato suelto ──────────────────────────────────────
# Lo más habitual al revisar un albarán no es que esté todo mal, es que UNA cifra
# se haya leído regular: un 15,9 donde pone 15,4. Hasta ahora eso obligaba a
# escribir «/corregir 26e63c27 linea 1 cantidad 15,4», con la referencia del
# documento, la palabra "linea", el número correcto y el nombre interno del
# campo. Cuatro cosas que hay que saber para arreglar una.
#
# Ahora son tres toques y un número: se elige el producto, se elige el dato, y el
# bot pregunta y se queda esperando. Nada de sintaxis ni de referencias.
#
# `_CORRECCIONES_EN_CURSO` guarda qué dato está esperando cada chat. Vive en
# memoria a propósito: si el bot se reinicia lo peor que pasa es que el siguiente
# mensaje se trate como una consulta normal, que es lo que era antes de empezar.
_CORRECCIONES_EN_CURSO: dict[int, dict] = {}

# Una pregunta abierta caduca. Si alguien pulsa "corregir la cantidad", se
# distrae y media hora después escribe "cuánto gasté en junio", esa frase no
# puede acabar tratada como el valor de un campo: se perdería la consulta y se
# intentaría meter una pregunta dentro de un albarán.
_ESPERA_MAXIMA = timedelta(minutes=15)


def _correccion_pendiente(chat_id: int) -> dict | None:
    pendiente = _CORRECCIONES_EN_CURSO.get(chat_id)
    if not pendiente:
        return None
    if datetime.now(timezone.utc) - pendiente["desde"] > _ESPERA_MAXIMA:
        _CORRECCIONES_EN_CURSO.pop(chat_id, None)
        return None
    return pendiente


def _codificar_destino(destino: list[str]) -> str:
    return "|".join(destino)


def _teclado_de_correccion(
    opciones: list[tuple[list[str], str]], referencia: str, volver: str
) -> InlineKeyboardMarkup:
    filas = [
        [InlineKeyboardButton(
            etiqueta, callback_data=f"ed:go:{referencia}:{_codificar_destino(destino)}"
        )]
        for destino, etiqueta in opciones
    ]
    filas.append([InlineKeyboardButton("← Volver", callback_data=volver)])
    return InlineKeyboardMarkup(filas)


async def _manejar_correccion_guiada(update: Update, context: CallbackContext, data: str) -> None:
    query = update.callback_query
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    partes = data.split(":", 3)
    accion, referencia = partes[1], partes[2]
    try:
        ingestion = await db.buscar_ingestion_por_referencia(referencia, user_id)
        if not ingestion:
            await query.edit_message_text("Ese documento ya no está pendiente de revisión.")
            return
        if str(ingestion.get("status")) in review_service._ESTADOS_CERRADOS:
            await query.edit_message_text(
                "Ese albarán ya está guardado, así que aquí no se puede tocar.\n"
                f"Archívalo con «/anular {referencia} el motivo» y vuelve a subir la foto."
            )
            return
        view = await build_review_view(ingestion["id"], user_id)

        if accion == "menu":
            _CORRECCIONES_EN_CURSO.pop(chat_id, None)
            filas = [
                [InlineKeyboardButton(etiqueta, callback_data=f"ed:l:{referencia}:{numero}")]
                for numero, etiqueta in lineas_corregibles(view)
            ]
            filas.append([InlineKeyboardButton(
                "📄 Fecha, nº, proveedor, totales", callback_data=f"ed:h:{referencia}"
            )])
            filas.append([InlineKeyboardButton("← Volver a la revisión", callback_data=f"ed:x:{referencia}")])
            await query.edit_message_text(
                "¿Qué dato está mal?", reply_markup=InlineKeyboardMarkup(filas)
            )
            return

        if accion == "l":
            _CORRECCIONES_EN_CURSO.pop(chat_id, None)
            numero = int(partes[3])
            await query.edit_message_text(
                f"{titulo_de_linea(view, numero)}\n\n¿Qué corrijo?",
                reply_markup=_teclado_de_correccion(
                    campos_de_linea(view, numero), referencia, f"ed:menu:{referencia}"
                ),
            )
            return

        if accion == "h":
            _CORRECCIONES_EN_CURSO.pop(chat_id, None)
            await query.edit_message_text(
                "¿Qué corrijo?",
                reply_markup=_teclado_de_correccion(
                    campos_de_cabecera(view), referencia, f"ed:menu:{referencia}"
                ),
            )
            return

        if accion == "go":
            destino = partes[3].split("|")
            _CORRECCIONES_EN_CURSO[chat_id] = {
                "ingestion_id": ingestion["id"], "referencia": referencia,
                "destino": destino, "desde": datetime.now(timezone.utc),
                "message_id": getattr(getattr(query, "message", None), "message_id", None),
            }
            # «← Volver» devuelve al selector de campo sin dejar la pregunta armada.
            volver = (
                f"ed:l:{referencia}:{destino[1]}" if destino[0] == "linea" else f"ed:h:{referencia}"
            )
            await query.edit_message_text(
                pregunta_de_correccion(view, destino),
                reply_markup=pantallas.teclado_volver(volver),
            )
            return

        if accion == "x":
            _CORRECCIONES_EN_CURSO.pop(chat_id, None)
            await _send_review_callback(
                context, chat_id, view, ingestion["id"], editar=query.message.message_id
            )
            return
    except Exception as exc:
        logger.error("Corrección guiada fallida (%s): %s", data, exc, exc_info=True)
        _CORRECCIONES_EN_CURSO.pop(chat_id, None)
        await context.bot.send_message(chat_id=chat_id, text="No pude abrir ese dato para corregirlo.")


_CANCELAR = {"cancelar", "cancela", "nada", "déjalo", "dejalo", "no"}


async def _aplicar_correccion_guiada(update: Update, context: CallbackContext, texto: str) -> None:
    chat_id = update.effective_chat.id
    pendiente = _CORRECCIONES_EN_CURSO.get(chat_id)
    if not pendiente:
        return
    valor = (texto or "").strip()
    # La pregunta («¿Cuánto es?») es el mensaje de la revisión: se reescribe con
    # el resultado en vez de apilar otro debajo.
    editar = pendiente.get("message_id")
    if valor.lower() in _CANCELAR:
        _CORRECCIONES_EN_CURSO.pop(chat_id, None)
        view = await build_review_view(pendiente["ingestion_id"], update.effective_user.id)
        await _send_review_callback(
            context, chat_id, view, pendiente["ingestion_id"], editar=editar,
            cabecera="Cancelado, no he tocado nada.",
        )
        return
    try:
        view = await correct_candidate(
            pendiente["referencia"], update.effective_user.id, pendiente["destino"] + [valor]
        )
    except ValueError as exc:
        # El dato no vale (una fecha imposible, un número con letras). Se mantiene
        # la pregunta abierta: reintentar es escribir otra vez, no volver a navegar.
        await update.message.reply_text(f"{exc}\n\nInténtalo otra vez, o escribe «cancelar».")
        return
    except Exception as exc:
        logger.error("No se pudo aplicar la corrección guiada: %s", exc, exc_info=True)
        _CORRECCIONES_EN_CURSO.pop(chat_id, None)
        await update.message.reply_text("No pude aplicar esa corrección.")
        return
    _CORRECCIONES_EN_CURSO.pop(chat_id, None)
    # Lo primero que se lee es qué ha cambiado y qué ha arrastrado el cambio;
    # debajo, la revisión ya actualizada, con «↩️ Deshacer» por si no era eso.
    await _send_review_callback(
        context, chat_id, view, view.ingestion_id, editar=editar,
        cabecera=f"✅ {pantallas._h(view.ultimo_cambio or 'Corregido')}", deshacer=True,
    )


async def handle_callback(update: Update, context: CallbackContext) -> None:
    """Maneja los botones inline. Por ahora: 'Introducir a mano' tras un OCR fallido."""
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    if not _usuario_autorizado(update):
        return
    chat_id = update.effective_chat.id
    if query.data == "cost:refresh":
        if not _es_operador(update):
            return
        try:
            report = await db.desglose_costes_ai()
            markup = InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Actualizar", callback_data="cost:refresh")
            ]])
            await query.edit_message_text(_format_cost_report(report), reply_markup=markup)
        except Exception as exc:
            logger.error("No se pudo refrescar el coste: %s", exc, exc_info=True)
            await context.bot.send_message(chat_id=chat_id, text="No pude actualizar los costes.")
        return
    if query.data and query.data.startswith("manual:start:"):
        ingestion_id = query.data.split(":", 2)[2]
        try:
            text = await manual_albaran.iniciar_desde_ingestion(
                chat_id, update.effective_user.id, ingestion_id
            )
            await query.edit_message_text(text, reply_markup=_teclado_manual(chat_id), parse_mode=pantallas.PARSE_MODE)
        except Exception as exc:
            logger.error("No se pudo iniciar el modo manual: %s", exc, exc_info=True)
            await context.bot.send_message(chat_id=chat_id, text="No pude abrir ese documento en modo manual.")
        return
    if query.data and query.data.startswith("ed:"):
        await _manejar_correccion_guiada(update, context, query.data)
        return
    if query.data and query.data.startswith("mn:"):
        # Un botón de la entrada manual vale lo mismo que escribir el texto.
        respuesta = await manual_albaran.manejar_accion(chat_id, query.data.split(":", 1)[1])
        await query.edit_message_text(respuesta, reply_markup=_teclado_manual(chat_id), parse_mode=pantallas.PARSE_MODE)
        return

    if query.data and query.data.startswith("fix:"):
        _, accion, ingestion_id = query.data.split(":", 2)
        user_id = update.effective_user.id
        try:
            if accion == "hoy":
                args = ["fecha", date.today().strftime("%d/%m/%Y")]
            elif accion == "cargo":
                args = ["cargo"]
            elif accion == "cuadrar":
                args = ["cuadrar"]
            elif accion == "undo":
                args = None
            else:
                raise ValueError("Acción no reconocida")
            if args is None:
                view = await deshacer_ultima_correccion(ingestion_id[:8], user_id)
                cabecera = "↩️ Deshecho el último cambio"
            else:
                view = await correct_candidate(ingestion_id[:8], user_id, args)
                cabecera = f"✅ {pantallas._h(view.ultimo_cambio or 'Aplicado')}"
            # El mismo mensaje se reescribe con el resultado: no se apilan.
            await _send_review_callback(
                context, chat_id, view, ingestion_id,
                editar=query.message.message_id, cabecera=cabecera, deshacer=args is not None,
            )
        except ValueError as exc:
            # Un motivo legible para la persona (fecha imposible, revisión cerrada…).
            await context.bot.send_message(chat_id=chat_id, text=f"No pude aplicarlo: {exc}")
        except Exception as exc:
            # El detalle (un error de PostgREST, nombres de tablas) va al log, no al chat.
            logger.error("No se pudo aplicar el arreglo rápido: %s", exc, exc_info=True)
            await context.bot.send_message(
                chat_id=chat_id, text="No pude aplicarlo. Inténtalo de nuevo desde la revisión."
            )
        return
    if query.data and query.data.startswith("job:retry:"):
        ingestion_id = query.data.split(":", 2)[2]
        ok = await db.reintentar_ingestion_fallida(ingestion_id, update.effective_user.id)
        await query.edit_message_text(
            pantallas.texto_recibido() if ok else "Ese documento ya no está disponible para reintentar.",
            parse_mode=pantallas.PARSE_MODE,
        )
        if ok:
            # El reintento reescribirá este mismo mensaje al terminar.
            await _recordar_mensaje(ingestion_id, query.message.message_id)
        return
    if query.data and query.data.startswith("rv:"):
        try:
            parts = query.data.split(":", 3)
            if len(parts) < 3:
                raise ValueError("Acción de revisión inválida")
            _, action, ingestion_id = parts[:3]
            expected_artifact = parts[3] if len(parts) == 4 else None
            user_id = update.effective_user.id
            if action == "open":
                view = await build_review_view(ingestion_id, user_id)
                await _send_review_callback(
                    context, chat_id, view, ingestion_id, editar=query.message.message_id
                )
            elif action == "approve":
                if not expected_artifact:
                    view = await build_review_view(ingestion_id, user_id)
                    await _send_review_callback(
                        context, chat_id, view, ingestion_id, editar=query.message.message_id,
                        cabecera="La revisión había cambiado; esta es la actual.",
                    )
                    return
                view = await build_review_view(ingestion_id, user_id)
                await approve_all(
                    ingestion_id, user_id, expected_artifact_prefix=expected_artifact, view=view,
                )
                _programar_categorizacion()
                header = view.candidate.get("header") or {}
                await query.edit_message_text(
                    pantallas.texto_guardado(header.get("proveedor_nombre"), header.get("total")),
                    parse_mode=pantallas.PARSE_MODE,
                    reply_markup=pantallas.teclado_guardado(ingestion_id),
                )
            elif action == "reopen":
                view = await reabrir_albaran_guardado(ingestion_id[:8], user_id)
                await _send_review_callback(
                    context, chat_id, view, view.ingestion_id, editar=query.message.message_id,
                    cabecera="↩️ Reabierto para corregir. Al confirmar se guarda como versión nueva.",
                )
            elif action in {"reject", "duplicate"}:
                if not expected_artifact:
                    view = await build_review_view(ingestion_id, user_id)
                    await _send_review_callback(
                        context, chat_id, view, ingestion_id, editar=query.message.message_id,
                        cabecera="Esta es la revisión actual; rechaza desde aquí si quieres.",
                    )
                    return
                await reject_ingestion(
                    ingestion_id, user_id, as_duplicate=action == "duplicate",
                    expected_artifact_prefix=expected_artifact,
                )
                await query.edit_message_text(
                    pantallas.texto_rechazado(duplicado=action == "duplicate"),
                    parse_mode=pantallas.PARSE_MODE,
                )
            elif action in {"same", "other"}:
                ingestion = await db.buscar_ingestion_por_referencia(ingestion_id, user_id)
                if not ingestion or not expected_artifact:
                    raise ValueError("No encuentro ese documento")
                view = await review_service.decidir_identidad(
                    ingestion["id"], user_id, expected_artifact, es_mismo=action == "same",
                )
                await _send_review_callback(
                    context, chat_id, view, ingestion["id"], editar=query.message.message_id,
                    cabecera=f"✅ {pantallas._h(view.ultimo_cambio or 'Anotado')}",
                )
            elif action == "notdup":
                view = await build_review_view(ingestion_id, user_id)
                if not expected_artifact or not view.candidate_artifact_id.startswith(
                    expected_artifact.lower()
                ):
                    raise ValueError("La revisión ha cambiado; vuelve a abrir el documento")
                reviews = await db.listar_revisiones_ingestion(ingestion_id, only_open=True)
                duplicate_review = next(
                    (r for r in reviews if r.get("reason_code") == "probable_duplicate"), None
                )
                if duplicate_review:
                    await db.resolver_revision(
                        duplicate_review["id"], status="accepted", accepted_value=False,
                        resolved_by=f"telegram_user:{user_id}", note="Confirmado como documento nuevo",
                    )
                view = await build_review_view(ingestion_id, user_id)
                await _send_review_callback(
                    context, chat_id, view, ingestion_id, editar=query.message.message_id,
                    cabecera="✅ Anotado como documento nuevo",
                )
        except Exception as exc:
            logger.error("Error en revisión durable: %s", exc, exc_info=True)
            await context.bot.send_message(
                chat_id=chat_id, text="No pude completar la revisión. Inténtalo de nuevo."
            )


# ── Manejador de fotos ────────────────────────────────────────────────────────

async def _handle_image_file(
    update: Update, context: CallbackContext, *, file_id: str, file_unique_id: str | None,
) -> None:
    chat_id = update.effective_chat.id
    try:
        file = await context.bot.get_file(file_id)
        imagen_bytes = bytes(await file.download_as_bytearray())
    except Exception as e:
        logger.error("Error descargando imagen: %s", e, exc_info=True)
        await update.message.reply_text("No pude descargar la imagen. Inténtalo de nuevo.")
        return

    # En una entrada manual la foto se archiva, pero nunca dispara OCR por sorpresa.
    if manual_albaran.flujo_activo(chat_id):
        respuesta = await manual_albaran.manejar_foto(chat_id, imagen_bytes)
        await update.message.reply_text(
            respuesta or "Estás en una entrada a mano. Termina con FIN u OK, o cancela.",
            reply_markup=_teclado_manual(chat_id), parse_mode=pantallas.PARSE_MODE,
        )
        return

    try:
        intake = await receive_image(
            data=imagen_bytes,
            telegram_user_id=update.effective_user.id,
            telegram_chat_id=chat_id,
            file_unique_id=file_unique_id,
        )
        if intake.duplicate:
            markup = None
            if intake.status == "failed":
                markup = pantallas.teclado_fallo(intake.ingestion_id)
            elif intake.status == "rejected":
                markup = pantallas.teclado_no_es_albaran(intake.ingestion_id)
            elif intake.status in {"needs_review", "extracted"}:
                markup = InlineKeyboardMarkup([[InlineKeyboardButton(
                    "Ver ese albarán", callback_data=f"rv:open:{intake.ingestion_id}"
                )]])
            await update.message.reply_text(
                pantallas.texto_foto_repetida(intake.status, intake.ingestion_id[:8]),
                reply_markup=markup, parse_mode=pantallas.PARSE_MODE,
            )
        else:
            # Este mensaje se editará en sitio hasta convertirse en la revisión:
            # un albarán, un mensaje.
            acuse = await update.message.reply_text(
                pantallas.texto_recibido(intake.queue_position), parse_mode=pantallas.PARSE_MODE,
            )
            await _recordar_mensaje(intake.ingestion_id, getattr(acuse, "message_id", None))
    except ValueError as e:
        await update.message.reply_text(str(e))
    except Exception as e:
        logger.error("Error recibiendo la imagen: %s", e, exc_info=True)
        await update.message.reply_text("No pude guardar la imagen. Inténtalo de nuevo.")


async def _recordar_mensaje(ingestion_id: str, message_id: int | None) -> None:
    """Apunta qué mensaje del chat representa a esta ingesta, para editarlo luego."""
    if not message_id:
        return
    try:
        # Merge en la base de datos: el worker puede estar escribiendo el
        # candidato en la misma fila ahora mismo, y ninguno debe pisar al otro.
        await db.fusionar_metadata_ingestion(ingestion_id, {"telegram_message_id": int(message_id)})
    except Exception as exc:                 # no es crítico: como mucho se manda un mensaje nuevo
        logger.info("No se pudo apuntar el mensaje de %s: %s", ingestion_id[:8], exc)


async def handle_photo(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    # Mandar una foto es empezar otra cosa: si había una pregunta de corrección
    # abierta, se abandona aquí en vez de tragarse el siguiente mensaje suelto.
    _CORRECCIONES_EN_CURSO.pop(update.effective_chat.id, None)
    photo = update.message.photo[-1]
    await _handle_image_file(
        update, context, file_id=photo.file_id,
        file_unique_id=getattr(photo, "file_unique_id", None),
    )


async def handle_image_document(update: Update, context: CallbackContext) -> None:
    """Acepta la foto como archivo para evitar la compresión de Telegram."""
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return
    document = update.message.document
    if not document or document.mime_type not in {"image/jpeg", "image/png"}:
        await update.message.reply_text("Envíame una imagen JPEG o PNG.")
        return
    await _handle_image_file(
        update, context, file_id=document.file_id,
        file_unique_id=getattr(document, "file_unique_id", None),
    )


# ── Manejador de texto ────────────────────────────────────────────────────────

async def handle_text(update: Update, context: CallbackContext) -> None:
    if not _usuario_autorizado(update):
        await _rechazar(update)
        return

    chat_id = update.effective_chat.id

    # Corrección guiada esperando un valor: el siguiente mensaje ES ese valor,
    # no una consulta. Sin esto, escribir "15,4" acabaría en el motor de consultas.
    if _correccion_pendiente(chat_id):
        await _aplicar_correccion_guiada(update, context, update.message.text)
        return

    # Entrada manual en curso: tiene prioridad sobre todo lo demás.
    if manual_albaran.flujo_activo(chat_id):
        respuesta = await manual_albaran.manejar_texto(chat_id, update.message.text)
        await update.message.reply_text(respuesta, reply_markup=_teclado_manual(chat_id), parse_mode=pantallas.PARSE_MODE)
        if not manual_albaran.flujo_activo(chat_id):
            _programar_categorizacion()
        return

    texto = update.message.text.strip()

    # Consulta en lenguaje natural
    try:
        await _mostrar_escribiendo(context, chat_id)
        historial = obtener_historial(chat_id)
        interpretacion: dict = {}
        respuesta = await consultar(
            texto, historial=historial, user_id=update.effective_user.id,
            contexto_salida=interpretacion, es_operador=_es_operador(update),
        )
        await update.message.reply_text(respuesta[:4000])
        # Se guarda el turno (también las aclaraciones) salvo que fuera un
        # error técnico: el asesor lo indica en el contexto de salida.
        if interpretacion.get("guardar"):
            agregar_turno(chat_id, texto, respuesta, interpretacion.get("herramientas"))
    except Exception as e:
        logger.error("Error en consulta: %s", e, exc_info=True)
        await update.message.reply_text("No pude procesar la consulta. Inténtalo de nuevo.")


# ── Resumen semanal ───────────────────────────────────────────────────────────

async def resumen_semanal(context: CallbackContext) -> None:
    if not settings.TELEGRAM_ADMIN_CHAT_ID:
        return

    lunes_pasado, domingo_pasado = query_tools.resumen_semana(date.today())

    try:
        respuesta = await _informe_periodo(
            f"Resumen de la semana del {lunes_pasado.strftime('%d/%m/%Y')} "
            f"al {domingo_pasado.strftime('%d/%m/%Y')}",
            lunes_pasado, domingo_pasado, int(settings.TELEGRAM_ADMIN_CHAT_ID),
        )
        conteo = await db.contar_jobs_por_estado()
        mensaje = (
            f"Resumen semana {lunes_pasado.strftime('%d/%m')} — {domingo_pasado.strftime('%d/%m/%Y')}\n\n"
            f"{respuesta}\n\n"
            f"Albaranes procesados esta semana: {conteo['completado']}"
        )
        await context.bot.send_message(
            chat_id=int(settings.TELEGRAM_ADMIN_CHAT_ID),
            text=mensaje,
        )
    except Exception as e:
        logger.error("Error enviando resumen semanal: %s", e)


async def monitor_operativo(context: CallbackContext) -> None:
    """Alerta al administrador solo cuando cambia el conjunto de incidencias."""
    global _last_alert_signature
    if not settings.TELEGRAM_ADMIN_CHAT_ID:
        return
    try:
        metrics = await db.metricas_operativas()
        ing = metrics["ingestions"]
        alerts: list[str] = []
        if ing.get("failed", 0):
            alerts.append(f"{ing['failed']} ingestas fallidas")
        open_count = ing.get("queued", 0) + ing.get("processing", 0) + ing.get("needs_review", 0)
        if open_count >= max(1, int(settings.MAX_PENDING_GLOBAL * 0.8)):
            alerts.append(f"cola/revisión al {open_count}/{settings.MAX_PENDING_GLOBAL}")
        if metrics.get("oldest_review_hours", 0) >= 24:
            alerts.append(f"revisión sin resolver desde hace {metrics['oldest_review_hours']:.1f} h")
        if metrics["monthly_ai_cost_usd"] >= settings.MONTHLY_AI_BUDGET_USD * 0.8:
            alerts.append(
                f"coste IA ${metrics['monthly_ai_cost_usd']:.2f} / "
                f"${settings.MONTHLY_AI_BUDGET_USD:.2f}"
            )
        if settings.MONTHLY_TOTAL_BUDGET_USD > 0:
            cost_report = await db.desglose_costes_ai()
            if cost_report["projected_committed_usd"] >= settings.MONTHLY_TOTAL_BUDGET_USD * 0.8:
                alerts.append(
                    f"coste total comprometido ${cost_report['projected_committed_usd']:.2f} / "
                    f"${settings.MONTHLY_TOTAL_BUDGET_USD:.2f}"
                )
        signature = tuple(sorted(alerts))
        if alerts and signature != _last_alert_signature:
            await context.bot.send_message(
                chat_id=int(settings.TELEGRAM_ADMIN_CHAT_ID),
                text="Alerta operativa\n• " + "\n• ".join(alerts),
            )
        _last_alert_signature = signature
    except Exception as exc:
        logger.error("Fallo del monitor operativo: %s", exc, exc_info=True)


# ── Arranque ──────────────────────────────────────────────────────────────────

async def post_init(application: Application) -> None:
    contract_issues = await db.verificar_contrato_produccion()
    if contract_issues:
        raise RuntimeError(
            "Supabase no cumple el contrato de producción: " + "; ".join(contract_issues)
        )
    reconciled_costs = await db.reconciliar_spool_costes()
    if reconciled_costs:
        logger.info("Reconciliados %s eventos pendientes de coste de IA", reconciled_costs)
    comandos_del_restaurante = [
        BotCommand("start", "Inicio y comandos"),
        BotCommand("manual", "Registrar un albarán a mano"),
        BotCommand("revisiones", "Documentos que esperan revisión"),
        BotCommand("ultimos", "Últimos albaranes"),
        BotCommand("detalle", "Ver un albarán"),
        BotCommand("corregir", "Corregir un candidato"),
        BotCommand("estado", "Estado de la cola"),
        BotCommand("categoria", "Cambiar la familia de un producto"),
        BotCommand("feedback", "Feedback general o de un documento"),
        BotCommand("ayuda", "Ayuda y ejemplos"),
    ]
    await application.bot.set_my_commands(comandos_del_restaurante)
    # El menú del operador añade lo técnico. Va por chat, así que en el teclado
    # de los dueños ni siquiera aparece que existan estos comandos.
    for operador in settings.operator_users:
        try:
            await application.bot.set_my_commands(
                comandos_del_restaurante + [
                    BotCommand("metricas", "Estado operativo y coste de IA"),
                    BotCommand("costes", "Consumo de IA en tiempo real"),
                ],
                scope=BotCommandScopeChat(chat_id=operador),
            )
        except Exception:
            # Si el operador aún no ha escrito al bot, Telegram rechaza el scope.
            logger.warning("No se pudo fijar el menú de operador para %s", operador)
    # Las fichas de catálogo anteriores a esta versión no tienen familia.
    application.create_task(categorias.categorizar_pendientes())
    # Application conserva y espera esta tarea durante el apagado. Así una
    # actualización no abandona silenciosamente una llamada OCR/LLM facturable.
    application.create_task(start_durable_workers(application.bot, n=2))
    logger.info("Pool durable de 2 workers iniciado")


async def post_shutdown(application: Application) -> None:
    await close_mistral_client()


# El descriptor debe sobrevivir a la función: cerrarlo liberaría el cerrojo y
# permitiría justo lo que este código impide.
_INSTANCE_LOCK_FD: int | None = None


def _adquirir_cerrojo_de_instancia() -> None:
    """Telegram solo admite un consumidor de `getUpdates` por token.

    Dos procesos con el mismo token no se reparten el trabajo: se expulsan
    mutuamente con `Conflict: terminated by other getUpdates request`, y el bot
    deja de responder a los dos propietarios. El cerrojo es un fichero en el
    volumen de runtime, así que el sistema operativo lo libera solo si el
    proceso muere de cualquier forma, incluido un kill -9.
    """
    global _INSTANCE_LOCK_FD

    runtime_dir = settings.RUNTIME_DIR
    os.makedirs(runtime_dir, exist_ok=True)
    lock_path = os.path.join(runtime_dir, "bot.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        logger.error(
            "Ya hay otra instancia del bot con este cerrojo (%s). Dos procesos "
            "compartiendo token se expulsan del long polling y el bot deja de "
            "responder: este arranque se cancela.", lock_path,
        )
        sys.exit(69)
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    _INSTANCE_LOCK_FD = fd
    logger.info("Cerrojo de instancia única adquirido en %s (pid %s)", lock_path, os.getpid())


async def on_error(update: object, context: CallbackContext) -> None:
    """Una excepción no capturada no puede dejar a la persona sin respuesta.

    Sin este handler, python-telegram-bot solo escribe la traza en el log
    ("No error handlers are registered") y quien mandó la foto se queda mirando
    un chat mudo, sin saber si su albarán se perdió. El original ya está
    guardado antes de responder, así que aquí solo hace falta decirlo.
    """
    logger.error("Excepción no capturada en un handler", exc_info=context.error)

    chat_id = None
    if isinstance(update, Update) and update.effective_chat:
        chat_id = update.effective_chat.id
    if chat_id is None:
        return
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=("Se me ha ido algo al procesar eso. Lo que ya habías enviado "
                  "sigue guardado; puedes reintentarlo o escribir /estado para ver "
                  "cómo va la cola."),
        )
    except Exception:
        # Avisar del fallo no puede provocar un segundo fallo en cascada.
        logger.exception("Tampoco se pudo avisar del error al chat %s", chat_id)

    admin_chat = settings.TELEGRAM_ADMIN_CHAT_ID
    if admin_chat and str(admin_chat) != str(chat_id):
        try:
            await context.bot.send_message(
                chat_id=int(admin_chat),
                text=f"⚠️ Error no capturado: {type(context.error).__name__}: "
                     f"{str(context.error)[:300]}",
            )
        except Exception:
            logger.exception("No se pudo avisar al administrador")


def main() -> None:
    _adquirir_cerrojo_de_instancia()
    app = (
        ApplicationBuilder()
        .token(settings.TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("manual", cmd_manual))
    app.add_handler(CommandHandler("cancelar", cmd_cancelar))
    app.add_handler(CommandHandler("corregir", cmd_corregir))
    app.add_handler(CommandHandler("estado", cmd_estado))
    app.add_handler(CommandHandler("resumen", cmd_resumen))
    app.add_handler(CommandHandler("proveedores", cmd_proveedores))
    app.add_handler(CommandHandler("ultimos", cmd_ultimos))
    app.add_handler(CommandHandler("detalle", cmd_detalle))
    app.add_handler(CommandHandler("revisiones", cmd_revisiones))
    app.add_handler(CommandHandler("revisar", cmd_revisar))
    app.add_handler(CommandHandler("editar", cmd_editar))
    app.add_handler(CommandHandler("reintentar", cmd_reintentar))
    app.add_handler(CommandHandler("metricas", cmd_metricas))
    app.add_handler(CommandHandler("costes", cmd_costes))
    app.add_handler(CommandHandler("feedback", cmd_feedback))
    app.add_handler(CommandHandler("anular", cmd_anular))
    app.add_handler(CommandHandler("reabrir", cmd_reabrir))
    app.add_handler(CommandHandler("ayuda", cmd_ayuda))
    app.add_handler(CommandHandler("categoria", cmd_categoria))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.IMAGE, handle_image_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_error_handler(on_error)

    if settings.TELEGRAM_ADMIN_CHAT_ID:
        app.job_queue.run_repeating(monitor_operativo, interval=900, first=60)
        app.job_queue.run_daily(
            resumen_semanal,
            time=time(hour=9, minute=0, tzinfo=_ZONA_HORARIA),
            days=(0,),
        )
        logger.info("Resumen semanal programado para los lunes a las 9:00 (Madrid)")

    logger.info("Bot iniciado. Esperando mensajes...")
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
