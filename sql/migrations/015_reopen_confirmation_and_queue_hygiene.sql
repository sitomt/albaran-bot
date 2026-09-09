-- Cuatro huecos entre lo que hace Python y lo que la base de datos admite.
--
--   1. Confirmar tras reabrir (014) fallaba siempre. Python confirma la revisión
--      N con la clave «…#rN» (la original ya está gastada con otro contenido),
--      pero `accept_confirm_candidate_v1` exigía la clave exacta de la ingesta y
--      lanzaba 22023. El albarán quedaba archivado y su corrección nunca se
--      publicaba: el gasto desaparecía de las consultas. La función deriva ahora
--      la clave esperada de la revisión que consta en la ingesta.
--
--   2. Jobs huérfanos para siempre. `attempts` se incrementa al reclamar, no al
--      terminar. Si el último intento no llega a cerrarse (el contenedor muere,
--      el worker pierde el lease), el job queda en 'procesando' con
--      attempts = max_attempts y lease caducado: ningún worker lo reclama y nadie
--      lo marca como error. `reap_expired_jobs_v1` los cierra y devuelve qué
--      ingestas han fallado para que el bot avise a quien mandó la foto.
--
--   3. Resolver los avisos abiertos de una ingesta era un UPDATE por aviso desde
--      Python (lista + N escrituras por cada dato corregido). Una sola sentencia.
--
--   4. `metadata` se escribía como objeto completo desde el handler de Telegram y
--      desde el worker a la vez, y el último pisaba al primero (se perdía el
--      `telegram_message_id` y el acuse de recibo se quedaba colgado). Un merge
--      en la base de datos no puede perder claves.
BEGIN;

-- 1. Confirmación por revisión ────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION public.accept_confirm_candidate_v1(
    p_ingestion_id UUID,
    p_candidate_artifact_id UUID,
    p_idempotency_key TEXT,
    p_actor_id TEXT,
    p_albaran JSONB,
    p_lineas JSONB
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, extensions AS $$
DECLARE
    v_ingestion public.ingestions%ROWTYPE;
    v_candidate JSONB;
    v_result JSONB;
    v_revision INTEGER;
    v_expected_key TEXT;
BEGIN
    IF p_candidate_artifact_id IS NULL OR btrim(COALESCE(p_actor_id, '')) = '' THEN
        RAISE EXCEPTION 'candidate artifact and actor are required' USING ERRCODE = '22023';
    END IF;

    SELECT * INTO v_ingestion FROM public.ingestions
    WHERE id=p_ingestion_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ingestion not found' USING ERRCODE = 'P0002';
    END IF;
    IF v_ingestion.status NOT IN ('extracted','needs_review') THEN
        RAISE EXCEPTION 'stale review: ingestion state is %', v_ingestion.status
            USING ERRCODE = '40001';
    END IF;
    IF COALESCE(v_ingestion.metadata->>'candidate_artifact_id', '')
       <> p_candidate_artifact_id::text THEN
        RAISE EXCEPTION 'stale review: candidate version changed' USING ERRCODE = '40001';
    END IF;
    -- La primera confirmación usa la clave de la ingesta; cada reapertura (014)
    -- incrementa `metadata.revision` y su confirmación lleva el sufijo «#rN».
    -- Es la misma regla que aplica el bot (review_service.clave_de_confirmacion).
    v_revision := COALESCE((v_ingestion.metadata->>'revision')::int, 1);
    v_expected_key := v_ingestion.idempotency_key
        || CASE WHEN v_revision > 1 THEN '#r' || v_revision::text ELSE '' END;
    IF p_idempotency_key IS DISTINCT FROM v_expected_key THEN
        RAISE EXCEPTION 'idempotency key does not belong to ingestion' USING ERRCODE = '22023';
    END IF;
    SELECT payload INTO v_candidate FROM public.extraction_artifacts
        WHERE id=p_candidate_artifact_id AND ingestion_id=p_ingestion_id AND complete
          AND artifact_type='candidate';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'complete candidate artifact not found' USING ERRCODE = '23503';
    END IF;
    IF v_candidate->'header' IS DISTINCT FROM p_albaran
       OR v_candidate->'lines' IS DISTINCT FROM p_lineas THEN
        RAISE EXCEPTION 'candidate payload does not match immutable artifact'
            USING ERRCODE = '23514';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.review_items
        WHERE ingestion_id=p_ingestion_id AND status='open'
          AND extraction_artifact_id<>p_candidate_artifact_id
    ) THEN
        RAISE EXCEPTION 'stale review: another candidate has open reviews'
            USING ERRCODE = '40001';
    END IF;

    UPDATE public.review_items
    SET status='accepted',
        accepted_value=CASE
            WHEN proposed_value IS NOT NULL THEN proposed_value ELSE observed_value
        END,
        resolved_by='telegram_user:' || p_actor_id,
        resolved_at=clock_timestamp(),
        resolution_note='Confirmación completa desde Telegram',
        actualizado_en=clock_timestamp()
    WHERE ingestion_id=p_ingestion_id
      AND extraction_artifact_id=p_candidate_artifact_id
      AND status='open';

    SELECT public.confirm_albaran_v1(
        p_ingestion_id, p_idempotency_key, 'telegram_user', p_actor_id,
        p_albaran, p_lineas, p_candidate_artifact_id
    ) INTO v_result;
    RETURN v_result || jsonb_build_object('candidate_artifact_id',p_candidate_artifact_id);
END $$;

REVOKE ALL ON FUNCTION public.accept_confirm_candidate_v1(UUID, UUID, TEXT, TEXT, JSONB, JSONB)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.accept_confirm_candidate_v1(UUID, UUID, TEXT, TEXT, JSONB, JSONB)
    TO service_role;

-- 2. Jobs huérfanos ───────────────────────────────────────────────────────────
-- Un job en 'procesando' cuyo lease caducó y que ya no tiene intentos es
-- irrecuperable por la vía normal: `claim_ingestion_job_v1` exige
-- attempts < max_attempts. Se cierra como error y su ingesta pasa a 'failed',
-- que es exactamente el estado desde el que «🔄 Reintentar» (retry_ingestion_v1)
-- vuelve a encolarla con los intentos a cero. Los que aún tienen intentos no se
-- tocan: el siguiente claim los recupera solo.
CREATE OR REPLACE FUNCTION public.reap_expired_jobs_v1()
RETURNS TABLE (job_id UUID, ingestion_id UUID, telegram_chat_id BIGINT, attempts INTEGER)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
BEGIN
    RETURN QUERY
    WITH huerfanos AS (
        SELECT j.id
        FROM public.jobs j
        WHERE j.estado = 'procesando'
          AND j.lease_expires_at IS NOT NULL
          AND j.lease_expires_at < clock_timestamp()
          AND j.attempts >= j.max_attempts
        FOR UPDATE SKIP LOCKED
    ), cerrados AS (
        UPDATE public.jobs j
        SET estado = 'error', stage = 'failed', error_code = 'lease_expired',
            error_detalle = 'El worker perdió el lease en el último intento y el job quedó sin cerrar',
            lease_owner = NULL, lease_expires_at = NULL, actualizado_en = clock_timestamp()
        FROM huerfanos
        WHERE j.id = huerfanos.id
        RETURNING j.id, j.ingestion_id, j.attempts
    ), ingestas AS (
        UPDATE public.ingestions i
        SET status = 'failed', failed_at = clock_timestamp(), updated_at = clock_timestamp()
        FROM cerrados
        WHERE i.id = cerrados.ingestion_id
          AND i.status IN ('received', 'queued', 'processing')
        RETURNING i.id, i.telegram_chat_id
    ), auditoria AS (
        INSERT INTO public.audit_events (ingestion_id, job_id, actor_type, actor_id, event_type, data)
        SELECT c.ingestion_id, c.id, 'system', 'reap_expired_jobs_v1', 'ingestion.failed',
               jsonb_build_object('error_code', 'lease_expired', 'attempt', c.attempts)
        FROM cerrados c
        WHERE c.ingestion_id IS NOT NULL
    )
    SELECT c.id, c.ingestion_id, i.telegram_chat_id, c.attempts
    FROM cerrados c
    LEFT JOIN ingestas i ON i.id = c.ingestion_id;
END $$;

REVOKE ALL ON FUNCTION public.reap_expired_jobs_v1() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reap_expired_jobs_v1() TO service_role;

-- 3. Resolver todos los avisos abiertos de una vez ────────────────────────────
CREATE OR REPLACE FUNCTION public.resolve_open_reviews_v1(
    p_ingestion_id UUID,
    p_status TEXT,
    p_resolved_by TEXT,
    p_note TEXT DEFAULT NULL
) RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE v_count INTEGER;
BEGIN
    IF p_status NOT IN ('accepted', 'corrected', 'rejected') THEN
        RAISE EXCEPTION 'invalid review status: %', p_status USING ERRCODE = '22023';
    END IF;
    IF btrim(COALESCE(p_resolved_by, '')) = '' THEN
        RAISE EXCEPTION 'resolved_by is required' USING ERRCODE = '22023';
    END IF;
    UPDATE public.review_items
    SET status = p_status,
        -- Misma regla que aplicaba Python: la propuesta si la hay, si no lo observado.
        -- Un `null` JSON cuenta como ausencia, igual que `None`.
        accepted_value = CASE
            WHEN proposed_value IS NOT NULL AND jsonb_typeof(proposed_value) <> 'null'
                THEN proposed_value ELSE observed_value
        END,
        resolved_by = p_resolved_by,
        resolved_at = clock_timestamp(),
        resolution_note = p_note,
        actualizado_en = clock_timestamp()
    WHERE ingestion_id = p_ingestion_id AND status = 'open';
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END $$;

REVOKE ALL ON FUNCTION public.resolve_open_reviews_v1(UUID, TEXT, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.resolve_open_reviews_v1(UUID, TEXT, TEXT, TEXT) TO service_role;

-- 4. Merge de metadata ────────────────────────────────────────────────────────
CREATE OR REPLACE FUNCTION public.merge_ingestion_metadata_v1(
    p_ingestion_id UUID,
    p_patch JSONB,
    p_status TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE v_metadata JSONB;
BEGIN
    IF p_patch IS NULL OR jsonb_typeof(p_patch) <> 'object' THEN
        RAISE EXCEPTION 'metadata patch must be a JSON object' USING ERRCODE = '22023';
    END IF;
    UPDATE public.ingestions
    SET metadata = COALESCE(metadata, '{}'::jsonb) || p_patch,
        status = COALESCE(p_status, status),
        updated_at = clock_timestamp()
    WHERE id = p_ingestion_id
    RETURNING metadata INTO v_metadata;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ingestion not found' USING ERRCODE = 'P0002';
    END IF;
    RETURN v_metadata;
END $$;

REVOKE ALL ON FUNCTION public.merge_ingestion_metadata_v1(UUID, JSONB, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.merge_ingestion_metadata_v1(UUID, JSONB, TEXT) TO service_role;

-- 5. Contadores operativos exactos ───────────────────────────────────────────
-- `/estado`, `/metricas` y el monitor contaban filas descargándolas por
-- PostgREST, que corta a 1.000 por respuesta: a partir de ahí los contadores
-- quedaban silenciosamente cortos. Se cuenta en la base de datos.
CREATE OR REPLACE FUNCTION public.operational_counts_v1()
RETURNS JSONB
LANGUAGE sql SECURITY DEFINER STABLE
SET search_path = pg_catalog, public AS $$
    SELECT jsonb_build_object(
        'ingestions', COALESCE((
            SELECT jsonb_object_agg(status, n)
            FROM (SELECT status, count(*) AS n FROM public.ingestions GROUP BY status) s
        ), '{}'::jsonb),
        'jobs', COALESCE((
            SELECT jsonb_object_agg(estado, n)
            FROM (SELECT estado, count(*) AS n FROM public.jobs GROUP BY estado) j
        ), '{}'::jsonb),
        'oldest_review_hours', COALESCE((
            SELECT round(extract(epoch FROM clock_timestamp() - min(received_at)) / 3600.0, 1)
            FROM public.ingestions WHERE status = 'needs_review'
        ), 0)
    );
$$;

REVOKE ALL ON FUNCTION public.operational_counts_v1() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.operational_counts_v1() TO service_role;

INSERT INTO public.audit_events (actor_type, actor_id, event_type, data)
VALUES ('migration', '015_reopen_confirmation_and_queue_hygiene', 'schema.queue_hygiene',
        jsonb_build_object('revision_aware_confirmation', true, 'orphan_job_reaper', true))
ON CONFLICT DO NOTHING;

COMMIT;
