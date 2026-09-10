"""Workers durables: PostgreSQL es la cola; nunca se encolan fotos en RAM."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from . import supabase_client as db
from . import pantallas
from .ingestion_service import (
    BudgetExhausted,
    TerminalDocumentRejected,
    confirm_candidate,
    process_ingestion,
)
from .review_service import build_review_view

if TYPE_CHECKING:
    from telegram import Bot

logger = logging.getLogger(__name__)


async def _mensaje_de(ingestion_id: str) -> int | None:
    """El mensaje del chat que representa a esta ingesta (el acuse de recibo)."""
    try:
        ingestion = await db.obtener_ingestion(ingestion_id)
        valor = ((ingestion or {}).get("metadata") or {}).get("telegram_message_id")
        return int(valor) if valor else None
    except Exception:
        return None


async def _pintar(bot: "Bot", ingestion_id: str, chat_id: int, texto: str, markup=None) -> None:
    """Reescribe el acuse de recibo con el resultado; si no puede, manda uno nuevo."""
    message_id = await _mensaje_de(ingestion_id)
    if message_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=texto,
                reply_markup=markup, parse_mode=pantallas.PARSE_MODE,
            )
            return
        except Exception as exc:
            logger.info("No se pudo editar el acuse de %s: %s", ingestion_id[:8], exc)
    await bot.send_message(chat_id=chat_id, text=texto, reply_markup=markup, parse_mode=pantallas.PARSE_MODE)


_LEASE_SECONDS = 300
_HEARTBEAT_INTERVAL_SECONDS = 90
# El límite del proveedor se mide por minuto: reintentar en el mismo segundo solo
# garantiza otro 429 y quema el intento. La primera espera ya cruza un cuarto de
# ventana y la última supera holgadamente el minuto.
_RETRY_BASE_SECONDS = 20.0
_RETRY_MAX_SECONDS = 300.0
_RETRY_JITTER_SECONDS = 5.0
_RETRY_AFTER_PATTERNS = (
    re.compile(r"retry[-_ ]?after[\"'\s:=]+(\d+(?:\.\d+)?)", re.IGNORECASE),
    re.compile(r"(?:try again|reintenta\w*) in (\d+(?:\.\d+)?)\s*s", re.IGNORECASE),
)
# Sin presupuesto, el job no ha fallado: vuelve a la cola sin gastar intento y se
# mira otra vez dentro de una hora (el presupuesto se repone a primeros de mes o
# cuando alguien lo amplía).
_BUDGET_WAIT_SECONDS = 3600.0
# Cada cuánto se cierran los jobs huérfanos (015). Un job queda huérfano cuando su
# último intento muere sin cerrarse (el contenedor se reinicia, el lease se
# pierde); hasta ese barrido la persona ve «leyendo…» sin fin.
_REAP_INTERVAL_SECONDS = 60.0
# «Nunca se ha barrido». No vale 0.0: time.monotonic() cuenta desde el arranque
# de la máquina, así que en un contenedor recién levantado 0.0 está a menos de
# un minuto del presente y el primer barrido se saltaría.
_SIN_BARRIDO = float("-inf")
_ultimo_barrido = _SIN_BARRIDO


class LeaseLostError(RuntimeError):
    """El job ya no pertenece a este worker; no puede publicar ningún estado."""


async def _finalize_owned_job(job_id: str, worker_id: str, **fields) -> bool:
    """Un fallo de red equivale a no poder demostrar propiedad; nunca mata el worker."""
    try:
        return await db.finalizar_job_con_lease(job_id, worker_id, **fields)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("No se pudo finalizar con CAS el job %s", job_id)
        return False


async def _lease_heartbeat(
    job_id: str, worker_id: str, *, lease_seconds: int, interval_seconds: float,
) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            renewed = await db.renovar_lease_job(
                job_id, worker_id, lease_seconds=lease_seconds
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise LeaseLostError("No se pudo demostrar la propiedad del lease") from exc
        if not renewed:
            raise LeaseLostError("El lease venció o fue reclamado por otro worker")


async def _process_with_lease_heartbeat(
    *, ingestion_id: str, attempt: int, job_id: str, worker_id: str,
    lease_seconds: int = _LEASE_SECONDS,
    interval_seconds: float = _HEARTBEAT_INTERVAL_SECONDS,
):
    processing = asyncio.create_task(process_ingestion(ingestion_id, attempt=attempt))
    heartbeat = asyncio.create_task(_lease_heartbeat(
        job_id, worker_id, lease_seconds=lease_seconds,
        interval_seconds=interval_seconds,
    ))
    try:
        done, _ = await asyncio.wait(
            {processing, heartbeat}, return_when=asyncio.FIRST_COMPLETED
        )
        # Si ambos terminan a la vez, perder el lease prevalece sobre el resultado:
        # un worker sin propiedad nunca debe continuar hacia una escritura final.
        if heartbeat in done:
            await heartbeat
        return await processing
    finally:
        for task in (processing, heartbeat):
            if not task.done():
                task.cancel()
        await asyncio.gather(processing, heartbeat, return_exceptions=True)


def _retry_after_seconds(exc: Exception) -> float | None:
    """El proveedor sabe mejor que nosotros cuándo vuelve a aceptar tráfico."""
    text = str(exc)
    for pattern in _RETRY_AFTER_PATTERNS:
        match = pattern.search(text)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                continue
    return None


def _retry_delay_seconds(exc: Exception, attempts: int) -> float:
    """Backoff exponencial con jitter, acotado y respetando el `retry-after`."""
    explicit = _retry_after_seconds(exc)
    if explicit is not None:
        return min(max(explicit, 1.0), _RETRY_MAX_SECONDS)
    delay = _RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1))
    # El jitter evita que varias fotos enviadas a la vez vuelvan a chocar juntas
    # contra el mismo límite por minuto. Se acota después de sumarlo: si no, el
    # tope dejaría de serlo justo en los reintentos más tardíos.
    return min(delay + random.uniform(0, _RETRY_JITTER_SECONDS), _RETRY_MAX_SECONDS)


def _retryable_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(token in text for token in (
        "timeout", "timed out", "429", "capacity", "temporarily", "connection",
        "502", "503", "504", "rate limit",
    ))


async def _avisar_fallo(bot: "Bot", ingestion_id: str | None, chat_id: int | None = None) -> None:
    """Pinta «no he podido procesarlo» con el botón de reintento. Nunca lanza."""
    if not ingestion_id:
        return
    try:
        if not chat_id:
            failed = await db.obtener_ingestion(ingestion_id)
            chat_id = int((failed or {}).get("telegram_chat_id") or 0)
        if chat_id:
            await _pintar(
                bot, ingestion_id, chat_id, pantallas.texto_fallo_tecnico(),
                pantallas.teclado_fallo(ingestion_id),
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("No se pudo notificar el fallo de la ingesta %s", ingestion_id)


async def barrer_jobs_huerfanos(bot: "Bot") -> int:
    """Cierra los jobs que murieron en su último intento y avisa a quien los mandó."""
    huerfanos = await db.barrer_jobs_huerfanos()
    for fila in huerfanos:
        logger.warning(
            "Job %s cerrado por lease caducado sin intentos (ingesta %s)",
            fila.get("job_id"), fila.get("ingestion_id"),
        )
        await _avisar_fallo(bot, fila.get("ingestion_id"), int(fila.get("telegram_chat_id") or 0))
    return len(huerfanos)


async def _barrer_si_toca(bot: "Bot") -> None:
    global _ultimo_barrido
    ahora = time.monotonic()
    if ahora - _ultimo_barrido < _REAP_INTERVAL_SECONDS:
        return
    _ultimo_barrido = ahora
    try:
        await barrer_jobs_huerfanos(bot)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Falló el barrido de jobs huérfanos")


async def _cerrar_fallo(bot: "Bot", job: dict, worker_id: str, exc: Exception) -> None:
    """Publica el resultado de un fallo: reintento con espera, o fallo definitivo."""
    ingestion_id = job.get("ingestion_id")
    attempts = int(job.get("attempts") or 1)
    max_attempts = int(job.get("max_attempts") or 3)
    retryable = _retryable_error(exc) and attempts < max_attempts
    retry_fields: dict = {}
    delay_seconds = 0.0
    if retryable:
        delay_seconds = _retry_delay_seconds(exc, attempts)
        retry_fields["available_at"] = (
            datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        ).isoformat()
        logger.info(
            "Reintento %s/%s del job %s programado en %.1fs",
            attempts + 1, max_attempts, job["id"], delay_seconds,
        )
    finalized = await _finalize_owned_job(
        job["id"], worker_id,
        estado="pendiente" if retryable else "error",
        stage="retry_wait" if retryable else "failed",
        error_code="provider_transient" if retryable else "processing_failed",
        error_detalle=str(exc)[:1000],
        **retry_fields,
    )
    if not finalized:
        logger.warning("No se publicó el fallo: lease perdido para job %s", job["id"])
        return
    if ingestion_id:
        fields = {"status": "queued" if retryable else "failed"}
        if not retryable:
            fields["failed_at"] = datetime.now(timezone.utc).isoformat()
        await db.actualizar_ingestion(ingestion_id, **fields)
        audit_data = {"attempt": attempts, "error": str(exc)[:500]}
        if retryable:
            audit_data["retry_in_seconds"] = round(delay_seconds, 1)
        await db.registrar_evento_auditoria(
            "ingestion.retry_scheduled" if retryable else "ingestion.failed",
            ingestion_id=ingestion_id, job_id=job["id"],
            data=audit_data,
        )
    if not retryable:
        await _avisar_fallo(bot, ingestion_id)


async def _esperar_presupuesto(job: dict, worker_id: str, exc: BudgetExhausted) -> None:
    """Sin presupuesto no hay fallo: el job vuelve a la cola sin gastar intento."""
    attempts = int(job.get("attempts") or 1)
    available_at = datetime.now(timezone.utc) + timedelta(seconds=_BUDGET_WAIT_SECONDS)
    logger.warning(
        "Job %s en espera por presupuesto hasta %s: %s", job["id"], available_at.isoformat(), exc,
    )
    # `attempts` se sumó al reclamar; se devuelve para que la espera no cuente.
    # Solo este worker puede escribirlo (CAS sobre el lease), así que el valor
    # leído al reclamar sigue siendo el actual.
    finalized = await _finalize_owned_job(
        job["id"], worker_id,
        estado="pendiente", stage="budget_wait", error_code="budget_exhausted",
        error_detalle=str(exc)[:1000], available_at=available_at.isoformat(),
        attempts=max(0, attempts - 1), intentos=max(0, attempts - 1),
    )
    if not finalized:
        logger.warning("No se publicó la espera por presupuesto: lease perdido para job %s", job["id"])
        return
    ingestion_id = job.get("ingestion_id")
    if ingestion_id:
        await db.actualizar_ingestion(ingestion_id, status="queued")
        await db.registrar_evento_auditoria(
            "ingestion.budget_wait", ingestion_id=ingestion_id, job_id=job["id"],
            data={"retry_in_seconds": _BUDGET_WAIT_SECONDS, "error": str(exc)[:500]},
        )


async def _cerrar_rechazo(bot: "Bot", job: dict, worker_id: str, exc: TerminalDocumentRejected) -> None:
    ingestion_id = job.get("ingestion_id")
    finalized = await _finalize_owned_job(
        job["id"], worker_id, estado="completado", stage="rejected",
        error_code="document_rejected", error_detalle=str(exc)[:1000],
    )
    if not finalized:
        logger.warning("No se publicó el rechazo: lease perdido para job %s", job["id"])
        return
    if not ingestion_id:
        return
    await db.actualizar_ingestion(
        ingestion_id, status="rejected", duplicate_reason=exc.reason
    )
    await db.registrar_evento_auditoria(
        "ingestion.rejected", ingestion_id=ingestion_id, job_id=job["id"],
        data={"reason": exc.reason},
    )
    rejected = await db.obtener_ingestion(ingestion_id)
    chat_id = int((rejected or {}).get("telegram_chat_id") or 0)
    if chat_id:
        await _pintar(
            bot, ingestion_id, chat_id, pantallas.texto_no_es_albaran(),
            pantallas.teclado_no_es_albaran(ingestion_id),
        )


async def _procesar_job(bot: "Bot", job: dict, worker_id: str) -> None:
    ingestion_id = job.get("ingestion_id")
    if not ingestion_id:
        await _finalize_owned_job(
            job["id"], worker_id, estado="error", stage="failed",
            error_code="missing_ingestion", error_detalle="Job sin ingestion_id",
        )
        return
    ingestion = await db.obtener_ingestion(ingestion_id)
    if not ingestion:
        raise RuntimeError("ingesta durable no encontrada")
    chat_id = int(ingestion["telegram_chat_id"])
    # El acuse de recibo ya dice «leyendo el albarán…» y es el mensaje
    # que se editará con el resultado: no hace falta otro «Procesando».
    result = await _process_with_lease_heartbeat(
        ingestion_id=ingestion_id, attempt=int(job.get("attempts") or 1),
        job_id=job["id"], worker_id=worker_id,
    )

    if not result.needs_review:
        # `confirm_albaran_v1` publica el albarán y completa su job en una
        # sola transacción. Verificamos/extendemos la propiedad justo antes;
        # no intentamos un segundo cierre CAS después de que la RPC libere el lease.
        renewed = await db.renovar_lease_job(
            job["id"], worker_id, lease_seconds=_LEASE_SECONDS
        )
        if not renewed:
            raise LeaseLostError("El lease se perdió antes de la publicación")
        await confirm_candidate(ingestion_id, actor_id=worker_id, actor_type="system")
        header = (result.candidate or {}).get("header") or {}
        await _pintar(
            bot, ingestion_id, chat_id,
            pantallas.texto_guardado(header.get("proveedor_nombre"), header.get("total")),
            pantallas.teclado_guardado(ingestion_id),
        )
    else:
        finalized = await _finalize_owned_job(
            job["id"], worker_id, estado="completado", stage="needs_review",
        )
        if not finalized:
            raise LeaseLostError("El lease se perdió antes de finalizar el job")
        # La revisión completa, directamente: antes había un resumen con
        # un botón «Revisar» que solo servía para pedir la pantalla de
        # verdad. Una pantalla menos que aprender.
        view = await build_review_view(ingestion_id, int(ingestion.get("telegram_user_id") or 0))
        await pantallas.mostrar_revision(
            bot, chat_id, view, ingestion_id,
            editar_message_id=await _mensaje_de(ingestion_id),
        )


async def durable_worker(bot: "Bot", worker_id: str) -> None:
    """Reclama mediante lease; un reinicio recupera el job y su original privado.

    Publicar un fallo también habla con la red (Supabase, Telegram). Si eso
    falla, se registra y el bucle sigue: un corte de cinco segundos no puede
    dejar al bot sin workers hasta el siguiente despliegue.
    """
    logger.info("Worker durable iniciado: %s", worker_id)
    idle_seconds = 0.5
    while True:
        job = None
        try:
            job = await db.reclamar_siguiente_job(worker_id, lease_seconds=_LEASE_SECONDS)
            if not job:
                await _barrer_si_toca(bot)
                await asyncio.sleep(idle_seconds)
                idle_seconds = min(idle_seconds * 1.5, 5.0)
                continue
            idle_seconds = 0.5
            await _procesar_job(bot, job, worker_id)
        except asyncio.CancelledError:
            raise
        except LeaseLostError as exc:
            logger.warning("Worker %s abandonó el job por pérdida de lease: %s", worker_id, exc)
            continue
        except BudgetExhausted as exc:
            if not job:
                continue
            try:
                await _esperar_presupuesto(job, worker_id, exc)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("No se pudo publicar la espera por presupuesto del job %s", job.get("id"))
        except TerminalDocumentRejected as exc:
            if not job:
                continue
            try:
                await _cerrar_rechazo(bot, job, worker_id, exc)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("No se pudo publicar el rechazo del job %s", job.get("id"))
        except Exception as exc:
            logger.error("Fallo de worker durable %s: %s", worker_id, exc, exc_info=True)
            if not job:
                await asyncio.sleep(2)
                continue
            try:
                await _cerrar_fallo(bot, job, worker_id, exc)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("No se pudo publicar el fallo del job %s", job.get("id"))


async def _supervisar(bot: "Bot", worker_id: str) -> None:
    """Relanza el worker si alguna vez termina por una excepción no prevista."""
    while True:
        try:
            await durable_worker(bot, worker_id)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("El worker %s murió; se relanza en 5 s", worker_id)
            await asyncio.sleep(5)


async def start_durable_workers(bot: "Bot", n: int = 2) -> None:
    """Los leases hacen seguros reinicios; long polling exige una sola instancia."""
    host = socket.gethostname()
    workers = [
        _supervisar(bot, f"{host}:{uuid.uuid4().hex[:8]}:{index}")
        for index in range(max(1, n))
    ]
    await asyncio.gather(*workers)
