"""Deshacer después de guardar: reabrir un albarán confirmado para corregirlo.

Antes, darse cuenta de un error tras confirmar obligaba a /anular y a volver a
subir la foto desde cero. Ahora el confirmado se archiva —nunca se edita ni se
borra— y la foto vuelve a la pantalla de revisión, donde ya funcionan
«✏️ Corregir un dato», «↩️ Deshacer» y «✅ Confirmar». Al confirmar otra vez se
guarda como una versión nueva con su propia clave de idempotencia.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src import pantallas, review_service
from src.config import settings
from src.review_service import ReviewView, clave_de_confirmacion, es_reabrible


def test_la_primera_confirmacion_usa_la_clave_de_la_ingesta():
    assert clave_de_confirmacion({"idempotency_key": "telegram:1:abc", "metadata": {}}) == "telegram:1:abc"


def test_cada_revision_lleva_su_numero_en_la_clave():
    """La clave original ya está gastada con otro contenido y la base de datos
    la rechaza, con razón: cada revisión se confirma con la suya."""
    ing = {"idempotency_key": "telegram:1:abc", "metadata": {"revision": 2}}
    assert clave_de_confirmacion(ing) == "telegram:1:abc#r2"


def test_solo_lo_que_vino_del_ocr_se_puede_reabrir():
    assert es_reabrible({"metadata": {"candidate_artifact_id": "a"}, "source_type": "telegram"})
    assert not es_reabrible({"metadata": {}, "source_type": "telegram"})            # sin candidato
    assert not es_reabrible({"metadata": {"candidate_artifact_id": "a"}, "source_type": "manual"})


@pytest.mark.asyncio
async def test_reabrir_archiva_y_vuelve_a_la_revision_con_el_candidato(monkeypatch):
    ing = {
        "id": "2" * 36, "status": "confirmed", "source_type": "telegram",
        "metadata": {"candidate_artifact_id": "a" * 36},
    }
    reabierta = {**ing, "status": "needs_review", "metadata": {**ing["metadata"], "revision": 2}}
    reabrir = AsyncMock(return_value={"revision": 2})
    publicado = {}

    async def publicar(ingestion, revised, label, user_id):
        publicado.update(ingestion=ingestion, revised=revised, label=label)
        return ReviewView(ing["id"], "revisión", True, False)

    monkeypatch.setattr(review_service.db, "buscar_ingestion_por_referencia", AsyncMock(return_value=ing))
    monkeypatch.setattr(review_service.db, "reabrir_albaran", reabrir)
    monkeypatch.setattr(review_service.db, "obtener_ingestion", AsyncMock(return_value=reabierta))
    monkeypatch.setattr(review_service, "load_candidate",
                        AsyncMock(return_value=({"header": {"total": 5}, "lines": []}, "a" * 36)))
    monkeypatch.setattr(review_service, "_publicar_candidato", publicar)

    await review_service.reabrir_albaran_guardado("22222222", settings.allowed_users[0])

    reabrir.assert_awaited_once()
    assert publicado["ingestion"]["metadata"]["revision"] == 2     # la reabierta, no la vieja
    assert publicado["revised"]["header"]["total"] == 5
    assert "Reabierto" in publicado["label"]


@pytest.mark.asyncio
async def test_no_se_reabre_lo_que_no_esta_guardado(monkeypatch):
    monkeypatch.setattr(review_service.db, "buscar_ingestion_por_referencia",
                        AsyncMock(return_value={"id": "2" * 36, "status": "needs_review", "metadata": {}}))
    with pytest.raises(ValueError, match="nada que reabrir"):
        await review_service.reabrir_albaran_guardado("22222222", settings.allowed_users[0])


@pytest.mark.asyncio
async def test_lo_metido_a_mano_sigue_con_anular(monkeypatch):
    monkeypatch.setattr(review_service.db, "buscar_ingestion_por_referencia", AsyncMock(return_value={
        "id": "2" * 36, "status": "confirmed", "source_type": "manual", "metadata": {},
    }))
    with pytest.raises(ValueError, match="/anular"):
        await review_service.reabrir_albaran_guardado("22222222", settings.allowed_users[0])


def test_el_mensaje_de_guardado_lleva_el_boton_de_reabrir():
    markup = pantallas.teclado_guardado("2" * 36)
    assert [b.text for f in markup.inline_keyboard for b in f] == ["↩️ Reabrir para corregir"]
    assert markup.inline_keyboard[0][0].callback_data == "rv:reopen:" + "2" * 36


def test_corregir_un_guardado_te_manda_a_reabrir_no_a_anular():
    """La guardia de «ya está cerrado» apunta ahora al camino bueno."""
    import asyncio
    from unittest.mock import patch
    with patch.object(review_service.db, "buscar_ingestion_por_referencia",
                      AsyncMock(return_value={"id": "2" * 36, "status": "confirmed"})):
        with pytest.raises(ValueError, match="Reabrir para corregir"):
            asyncio.run(review_service.correct_candidate("22222222", settings.allowed_users[0], ["total", "1"]))
