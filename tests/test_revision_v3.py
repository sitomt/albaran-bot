"""Regresiones de la revisión de código y seguridad de septiembre de 2026.

Cada test fija uno de los hallazgos corregidos: si alguien deshace el arreglo
por descuido, esto lo cuenta antes que producción.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import bot, ingestion_service, queue_manager, review_service
from src import supabase_client as db
from src.accounting_validation import (
    LINE_TOLERANCE_CAP, _line_amount_tolerance, validate_candidate,
)
from src.config import settings
from src.ingestion_service import BudgetExhausted
from src.review_service import ReviewView

ROOT = Path(__file__).resolve().parent.parent


def _job(**extra) -> dict:
    return {"id": "job-1", "ingestion_id": "a" * 36, "attempts": 2, "max_attempts": 3, **extra}


# ── Hallazgo 1: confirmar tras reabrir ──────────────────────────────────────

def test_la_rpc_de_confirmacion_acepta_la_clave_de_cada_revision():
    """La regla de Python («…#rN» a partir de la segunda revisión) tiene que
    ser la misma que aplica la base de datos; antes divergían y toda
    reconfirmación tras /reabrir fallaba con 22023."""
    migration = (ROOT / "sql/migrations/015_reopen_confirmation_and_queue_hygiene.sql").read_text()
    assert "'#r' || v_revision::text" in migration
    assert "IF p_idempotency_key IS DISTINCT FROM v_expected_key" in migration
    contract = (ROOT / "sql/tests/production_contract.sql").read_text()
    assert "reopened ingestion could not be confirmed again" in contract
    # Y la regla de Python no ha cambiado por su lado.
    assert review_service.clave_de_confirmacion(
        {"idempotency_key": "k", "metadata": {"revision": 3}}
    ) == "k#r3"


# ── Hallazgo 2: los workers no mueren al publicar un fallo ───────────────────

@pytest.mark.asyncio
async def test_un_fallo_de_red_al_publicar_el_error_no_mata_al_worker(monkeypatch):
    primero, segundo = _job(id="job-1"), _job(id="job-2")
    monkeypatch.setattr(
        queue_manager.db, "reclamar_siguiente_job",
        AsyncMock(side_effect=[primero, segundo, asyncio.CancelledError()]),
    )
    monkeypatch.setattr(queue_manager.db, "obtener_ingestion",
                        AsyncMock(return_value={"id": "a" * 36, "telegram_chat_id": 5}))
    monkeypatch.setattr(queue_manager.db, "finalizar_job_con_lease", AsyncMock(return_value=True))
    # Supabase se cae justo al registrar el fallo del primer job.
    monkeypatch.setattr(queue_manager.db, "actualizar_ingestion",
                        AsyncMock(side_effect=[RuntimeError("connection reset"), None]))
    audit = AsyncMock()
    monkeypatch.setattr(queue_manager.db, "registrar_evento_auditoria", audit)
    procesar = AsyncMock(side_effect=ValueError("OCR inválido"))
    monkeypatch.setattr(queue_manager, "process_ingestion", procesar)
    telegram = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await queue_manager.durable_worker(telegram, "w")

    # El segundo job se procesó igualmente: el worker siguió vivo.
    assert procesar.await_count == 2
    audit.assert_awaited_once()             # solo el segundo llegó a auditarse


@pytest.mark.asyncio
async def test_el_supervisor_relanza_un_worker_que_muere(monkeypatch):
    vidas = []

    async def worker_fragil(bot_, worker_id):
        vidas.append(worker_id)
        if len(vidas) == 1:
            raise RuntimeError("bug inesperado")
        raise asyncio.CancelledError()

    monkeypatch.setattr(queue_manager, "durable_worker", worker_fragil)
    monkeypatch.setattr(queue_manager.asyncio, "sleep", AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await queue_manager.start_durable_workers(SimpleNamespace(), n=1)
    assert len(vidas) == 2


# ── Hallazgo 3: jobs huérfanos ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_el_barrido_cierra_huerfanos_y_avisa_con_boton_de_reintento(monkeypatch):
    monkeypatch.setattr(queue_manager.db, "barrer_jobs_huerfanos", AsyncMock(return_value=[
        {"job_id": "j", "ingestion_id": "a" * 36, "telegram_chat_id": 77, "attempts": 3},
    ]))
    monkeypatch.setattr(queue_manager.db, "obtener_ingestion",
                        AsyncMock(return_value={"metadata": {"telegram_message_id": 9}}))
    telegram = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())

    assert await queue_manager.barrer_jobs_huerfanos(telegram) == 1

    llamada = telegram.edit_message_text.await_args.kwargs
    assert llamada["chat_id"] == 77 and llamada["message_id"] == 9
    assert "No he podido procesarlo" in llamada["text"]
    botones = [b.callback_data for f in llamada["reply_markup"].inline_keyboard for b in f]
    assert any(c.startswith("job:retry:") for c in botones)


@pytest.mark.asyncio
async def test_el_worker_ocioso_barre_como_mucho_una_vez_por_minuto(monkeypatch):
    barrido = AsyncMock(return_value=[])
    monkeypatch.setattr(queue_manager.db, "barrer_jobs_huerfanos", barrido)
    monkeypatch.setattr(queue_manager.db, "reclamar_siguiente_job",
                        AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()]))
    monkeypatch.setattr(queue_manager.asyncio, "sleep", AsyncMock())
    queue_manager._ultimo_barrido = queue_manager._SIN_BARRIDO
    with pytest.raises(asyncio.CancelledError):
        await queue_manager.durable_worker(SimpleNamespace(), "w")
    barrido.assert_awaited_once()


@pytest.mark.asyncio
async def test_el_primer_barrido_no_depende_de_cuanto_lleve_encendida_la_maquina(monkeypatch):
    """time.monotonic() cuenta desde el arranque del sistema. Con un reloj que
    marque pocos segundos (contenedor recién levantado), el primer barrido tiene
    que ocurrir igual: si no, los jobs huérfanos esperan un minuto de más y el
    test que lo vigila falla o pasa según la máquina."""
    barrido = AsyncMock(return_value=[])
    monkeypatch.setattr(queue_manager.db, "barrer_jobs_huerfanos", barrido)
    monkeypatch.setattr(queue_manager.time, "monotonic", lambda: 3.0)
    queue_manager._ultimo_barrido = queue_manager._SIN_BARRIDO

    await queue_manager._barrer_si_toca(SimpleNamespace())
    barrido.assert_awaited_once()

    # Y el segundo, dentro del minuto, no se repite.
    await queue_manager._barrer_si_toca(SimpleNamespace())
    barrido.assert_awaited_once()


def test_la_migracion_del_barrido_solo_toca_jobs_sin_intentos_y_los_deja_reintentables():
    migration = (ROOT / "sql/migrations/015_reopen_confirmation_and_queue_hygiene.sql").read_text()
    assert "j.attempts >= j.max_attempts" in migration
    assert "j.lease_expires_at < clock_timestamp()" in migration
    assert "SET estado = 'error', stage = 'failed', error_code = 'lease_expired'" in migration
    assert "SET status = 'failed', failed_at = clock_timestamp()" in migration
    assert "FOR UPDATE SKIP LOCKED" in migration
    contract = (ROOT / "sql/tests/production_contract.sql").read_text()
    assert "orphan job was not reaped" in contract
    assert "reaped ingestion could not be retried" in contract


# ── Hallazgo 4: metadata se fusiona en la base de datos ─────────────────────

@pytest.mark.asyncio
async def test_apuntar_el_mensaje_del_acuse_no_reescribe_metadata(monkeypatch):
    fusionar = AsyncMock(return_value={})
    monkeypatch.setattr(bot.db, "fusionar_metadata_ingestion", fusionar)
    monkeypatch.setattr(bot.db, "actualizar_ingestion", AsyncMock(side_effect=AssertionError("no")))
    await bot._recordar_mensaje("a" * 36, 42)
    fusionar.assert_awaited_once_with("a" * 36, {"telegram_message_id": 42})


@pytest.mark.asyncio
async def test_fusionar_metadata_usa_la_rpc_de_merge(monkeypatch):
    llamadas = []

    class _Rpc:
        def __init__(self, name, args): llamadas.append((name, args))
        async def execute(self): return SimpleNamespace(data={"a": 1, "b": 2})

    class _Client:
        def rpc(self, name, args=None): return _Rpc(name, args)

    monkeypatch.setattr(db, "get_client", AsyncMock(return_value=_Client()))
    out = await db.fusionar_metadata_ingestion("i", {"b": 2}, status="needs_review")
    assert out == {"a": 1, "b": 2}
    assert llamadas == [("merge_ingestion_metadata_v1",
                         {"p_ingestion_id": "i", "p_patch": {"b": 2}, "p_status": "needs_review"})]


# ── Hallazgo 5: corregir un dato no reenvía la foto ──────────────────────────

@pytest.mark.asyncio
async def test_la_correccion_guiada_reescribe_la_pregunta_y_no_adjunta_la_foto(monkeypatch):
    vista = ReviewView("a" * 36, "revisión", True, False)
    monkeypatch.setattr(bot, "correct_candidate", AsyncMock(return_value=vista))
    mostrar = AsyncMock()
    monkeypatch.setattr(bot.pantallas, "mostrar_revision", mostrar)
    original = AsyncMock()
    monkeypatch.setattr(bot, "_send_review_original", original)
    bot._CORRECCIONES_EN_CURSO[991] = {
        "ingestion_id": "a" * 36, "referencia": "aaaaaaaa", "destino": ["total"],
        "desde": bot.datetime.now(bot.timezone.utc), "message_id": 314,
    }
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=991), effective_user=SimpleNamespace(id=settings.allowed_users[0]),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    contexto = SimpleNamespace(bot=SimpleNamespace(send_document=AsyncMock()))

    await bot._aplicar_correccion_guiada(update, contexto, "12,5")

    original.assert_not_awaited()
    contexto.bot.send_document.assert_not_awaited()
    assert mostrar.await_args.kwargs["editar_message_id"] == 314
    assert 991 not in bot._CORRECCIONES_EN_CURSO


# ── Hallazgo 6: la foto se digiere fuera del event loop ─────────────────────

@pytest.mark.asyncio
async def test_validar_y_hashear_la_foto_ocurre_en_un_hilo_aparte(monkeypatch):
    from src import intake_service as intake
    import io
    from PIL import Image
    buf = io.BytesIO(); Image.new("RGB", (30, 20), "white").save(buf, format="PNG")
    en_hilo = []
    real_to_thread = asyncio.to_thread

    async def espia(fn, *a, **k):
        en_hilo.append(fn.__name__)
        return await real_to_thread(fn, *a, **k)

    monkeypatch.setattr(intake.asyncio, "to_thread", espia)
    capturado = {}

    async def bloqueado(**kwargs):
        capturado.update(kwargs)
        return intake.IntakeResult("x", False, "queued", 1)

    monkeypatch.setattr(intake, "_receive_image_locked", bloqueado)
    await intake.receive_image(data=buf.getvalue(), telegram_user_id=1, telegram_chat_id=1, file_unique_id="f")
    assert en_hilo == ["_digerir"]
    assert len(capturado["p_hash"]) == 16 and len(capturado["image_hash"]) == 64


# ── Hallazgo 7: sin presupuesto no hay fallo ─────────────────────────────────

@pytest.mark.asyncio
async def test_presupuesto_agotado_devuelve_el_job_a_la_cola_sin_gastar_intento(monkeypatch):
    job = _job(attempts=2)
    monkeypatch.setattr(queue_manager.db, "reclamar_siguiente_job",
                        AsyncMock(side_effect=[job, asyncio.CancelledError()]))
    monkeypatch.setattr(queue_manager.db, "obtener_ingestion",
                        AsyncMock(return_value={"id": job["ingestion_id"], "telegram_chat_id": 5}))
    finalize = AsyncMock(return_value=True)
    update = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr(queue_manager.db, "finalizar_job_con_lease", finalize)
    monkeypatch.setattr(queue_manager.db, "actualizar_ingestion", update)
    monkeypatch.setattr(queue_manager.db, "registrar_evento_auditoria", audit)
    monkeypatch.setattr(queue_manager, "process_ingestion",
                        AsyncMock(side_effect=BudgetExhausted("Presupuesto mensual de IA alcanzado")))
    telegram = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await queue_manager.durable_worker(telegram, "w")

    campos = finalize.await_args.kwargs
    assert campos["estado"] == "pendiente" and campos["stage"] == "budget_wait"
    assert campos["attempts"] == 1                     # el intento se devuelve
    assert "available_at" in campos
    assert update.await_args.kwargs == {"status": "queued"}
    assert audit.await_args.args[0] == "ingestion.budget_wait"
    telegram.send_message.assert_not_awaited()         # nada de «prueba otra vez»


@pytest.mark.asyncio
async def test_process_ingestion_lanza_la_excepcion_propia_de_presupuesto(monkeypatch):
    monkeypatch.setattr(ingestion_service.db, "obtener_ingestion", AsyncMock(return_value={"id": "i"}))
    monkeypatch.setattr(ingestion_service.db, "coste_ai_mes_actual", AsyncMock(return_value=999.0))
    with pytest.raises(BudgetExhausted):
        await ingestion_service.process_ingestion("i")


# ── Hallazgo 8: contadores exactos ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_los_contadores_operativos_vienen_de_la_base_de_datos(monkeypatch):
    class _Rpc:
        def __init__(self, name): assert name == "operational_counts_v1"
        async def execute(self):
            return SimpleNamespace(data={
                "ingestions": {"failed": 1500, "needs_review": 3}, "jobs": {"completado": 2500, "error": 7},
                "oldest_review_hours": 26.4,
            })

    class _Client:
        def rpc(self, name, args=None): return _Rpc(name)
        def table(self, *_): raise AssertionError("no se descargan filas para contar")

    monkeypatch.setattr(db, "get_client", AsyncMock(return_value=_Client()))
    monkeypatch.setattr(db, "coste_ai_mes_actual", AsyncMock(return_value=1.0))
    metrics = await db.metricas_operativas()
    assert metrics["ingestions"]["failed"] == 1500         # más allá del tope de 1.000 de PostgREST
    assert metrics["jobs"] == {"pendiente": 0, "procesando": 0, "completado": 2500, "error": 7}
    assert metrics["oldest_review_hours"] == 26.4
    assert (await db.contar_jobs_por_estado())["completado"] == 2500


# ── Hallazgo 9: un solo cliente de Mistral ───────────────────────────────────

@pytest.mark.asyncio
async def test_el_cliente_de_mistral_se_reutiliza_y_se_cierra_al_apagar():
    await ingestion_service.close_mistral_client()
    a = ingestion_service.mistral_client()
    b = ingestion_service.mistral_client()
    assert a is b
    http = ingestion_service._mistral_http
    await ingestion_service.close_mistral_client()
    assert http.is_closed and ingestion_service._mistral is None
    from src import query_engine
    assert query_engine.mistral_client is ingestion_service.mistral_client


# ── Hallazgo 10: menos viajes ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_resolver_avisos_abiertos_es_una_sola_rpc(monkeypatch):
    llamadas = []

    class _Rpc:
        def __init__(self, name, args): llamadas.append((name, args))
        async def execute(self): return SimpleNamespace(data=8)

    class _Client:
        def rpc(self, name, args=None): return _Rpc(name, args)

    monkeypatch.setattr(db, "get_client", AsyncMock(return_value=_Client()))
    monkeypatch.setattr(db, "listar_revisiones_ingestion", AsyncMock(side_effect=AssertionError("N+1")))
    n = await db.resolver_revisiones_abiertas("i", status="rejected", resolved_by="telegram_user:1", note="x")
    assert n == 8 and llamadas[0][0] == "resolve_open_reviews_v1"
    with pytest.raises(ValueError):
        await db.resolver_revisiones_abiertas("i", status="lo-que-sea", resolved_by="u")


@pytest.mark.asyncio
async def test_aprobar_con_la_vista_ya_construida_no_la_reconstruye(monkeypatch):
    ingestion = {"id": "a" * 36, "idempotency_key": "k", "metadata": {"candidate_artifact_id": "b" * 36}}
    monkeypatch.setattr(review_service.db, "obtener_ingestion", AsyncMock(return_value=ingestion))
    monkeypatch.setattr(review_service, "build_review_view", AsyncMock(side_effect=AssertionError("doble")))
    atomic = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(review_service.db, "aceptar_y_confirmar_candidato_atomico", atomic)
    vista = ReviewView("a" * 36, "t", True, False, candidate={"header": {"h": 1}, "lines": []},
                       candidate_artifact_id="b" * 36)
    await review_service.approve_all("a" * 36, settings.allowed_users[0], view=vista)
    assert atomic.await_args.kwargs["idempotency_key"] == "k"


# ── Hallazgo 11: contrato de producción completo ────────────────────────────

def test_el_contrato_de_arranque_y_el_healthcheck_exigen_las_rpc_nuevas():
    nuevas = {
        "reopen_albaran_v1", "decidir_alias_producto_v1", "reap_expired_jobs_v1",
        "resolve_open_reviews_v1", "merge_ingestion_metadata_v1", "operational_counts_v1",
    }
    assert nuevas <= db._REQUIRED_PRODUCTION_RPCS
    healthcheck = (ROOT / "ops/healthcheck.py").read_text()
    assert all(f"/rpc/{name}" in healthcheck for name in nuevas)
    schema = (ROOT / "sql/schema.sql").read_text()
    for path in sorted((ROOT / "sql/migrations").glob("*.sql")):
        assert path.name in schema, f"schema.sql no aplica {path.name}"


# ── Hallazgo 12: tolerancia con tope ────────────────────────────────────────

def test_la_tolerancia_por_linea_tiene_tope_de_medio_euro():
    assert _line_amount_tolerance(Decimal("3.00")) == Decimal("0.03")      # mínimo
    assert _line_amount_tolerance(Decimal("50.00")) == Decimal("0.25")     # 0,5 %
    assert _line_amount_tolerance(Decimal("1000.00")) == LINE_TOLERANCE_CAP


def test_un_digito_mal_leido_en_una_linea_grande_ya_no_pasa_en_silencio():
    candidate = SimpleNamespace(
        proveedor_nombre="P", fecha="2026-06-01", base_imponible=996.0, total_iva=99.6, total=1095.6,
        detalle_iva=[{"tipo": 10, "base": 996.0, "cuota": 99.6}],
        lineas=[{"nombre_producto": "Jamón", "cantidad": 100, "precio_unitario": 10,
                 "importe_neto": 996, "descuento_pct": 0, "confianza": 99}],
    )
    report = validate_candidate(candidate, ocr_confidence=0.98)
    assert "line_amount_mismatch" in {issue.code for issue in report.issues}


# ── Seguridad: nada de errores internos en el chat ──────────────────────────

@pytest.mark.asyncio
async def test_un_error_interno_al_aplicar_un_atajo_no_llega_al_chat(monkeypatch):
    monkeypatch.setattr(bot, "correct_candidate",
                        AsyncMock(side_effect=RuntimeError('{"code":"23505","details":"review_items_pkey"}')))
    query = SimpleNamespace(data="fix:hoy:" + "a" * 36, answer=AsyncMock(),
                            message=SimpleNamespace(message_id=1), edit_message_text=AsyncMock())
    update = SimpleNamespace(
        callback_query=query, effective_chat=SimpleNamespace(id=1),
        effective_user=SimpleNamespace(id=settings.allowed_users[0]),
    )
    contexto = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    await bot.handle_callback(update, contexto)
    texto = contexto.bot.send_message.await_args.kwargs["text"]
    assert "review_items_pkey" not in texto and "23505" not in texto
