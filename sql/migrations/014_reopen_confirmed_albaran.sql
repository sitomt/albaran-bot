-- Reabrir un albarán ya guardado para corregirlo.
--
-- Hasta ahora, darse cuenta de un error DESPUÉS de confirmar obligaba a
-- /anular el albarán y a volver a subir la foto desde cero: un 15,4 mal
-- tecleado costaba repetir todo el proceso. Con el botón «↩️ Deshacer» tan a
-- mano durante la revisión, es lo primero que la gente busca también después.
--
-- La vía limpia es la misma que ya existía para archivar (004): el albarán
-- confirmado pasa a 'archived' —nunca se edita ni se borra— y la ingesta
-- vuelve a 'needs_review' con su candidato, para que la revisión se pueda
-- corregir y confirmar otra vez como una versión nueva. Dos cosas lo impedían:
--
--   1. el índice único sobre albaranes(ingestion_id) no distinguía estados, así
--      que una segunda confirmación de la misma foto chocaba con la archivada;
--      pasa a ser parcial, como ya lo era el de proveedor + nº de albarán;
--   2. no había una operación atómica que archivara y reabriera a la vez: dos
--      pasos sueltos podían dejar un albarán archivado con su ingesta cerrada.
BEGIN;

DROP INDEX IF EXISTS public.uq_albaranes_ingestion;
CREATE UNIQUE INDEX uq_albaranes_ingestion
    ON public.albaranes(ingestion_id)
    WHERE ingestion_id IS NOT NULL AND status NOT IN ('rejected','archived');

CREATE OR REPLACE FUNCTION public.reopen_albaran_v1(
    p_ingestion_id UUID,
    p_actor_id TEXT,
    p_reason TEXT
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_albaran public.albaranes%ROWTYPE;
    v_ingestion public.ingestions%ROWTYPE;
    v_revision INTEGER;
BEGIN
    IF btrim(COALESCE(p_actor_id, '')) = '' THEN
        RAISE EXCEPTION 'actor is required' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO v_ingestion FROM public.ingestions WHERE id = p_ingestion_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ingestion not found' USING ERRCODE = 'P0002';
    END IF;
    IF v_ingestion.status <> 'confirmed' THEN
        RAISE EXCEPTION 'only confirmed ingestions can be reopened: %', v_ingestion.status
            USING ERRCODE = '55000';
    END IF;
    IF COALESCE(v_ingestion.metadata->>'candidate_artifact_id', '') = '' THEN
        RAISE EXCEPTION 'ingestion has no candidate to reopen' USING ERRCODE = '55000';
    END IF;
    SELECT * INTO v_albaran FROM public.albaranes
    WHERE ingestion_id = p_ingestion_id AND status = 'confirmed' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'confirmed delivery note not found' USING ERRCODE = 'P0002';
    END IF;

    UPDATE public.albaranes
    SET status = 'archived', version = version + 1, actualizado_en = clock_timestamp()
    WHERE id = v_albaran.id;

    v_revision := COALESCE((v_ingestion.metadata->>'revision')::int, 1) + 1;
    UPDATE public.ingestions
    SET status = 'needs_review', confirmed_at = NULL,
        metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object(
            'revision', v_revision, 'reopened_from', v_albaran.id),
        updated_at = clock_timestamp()
    WHERE id = p_ingestion_id;
    UPDATE public.jobs SET stage = 'needs_review', actualizado_en = clock_timestamp()
    WHERE ingestion_id = p_ingestion_id;

    INSERT INTO public.audit_events (
        ingestion_id, albaran_id, actor_type, actor_id, event_type, data
    ) VALUES (
        p_ingestion_id, v_albaran.id, 'telegram_user', p_actor_id, 'albaran.reopened',
        jsonb_build_object('reason', left(btrim(COALESCE(p_reason, '')), 500),
                           'archived_version', v_albaran.version + 1, 'revision', v_revision)
    );
    RETURN jsonb_build_object('albaran_id', v_albaran.id, 'revision', v_revision, 'status', 'needs_review');
END $$;

REVOKE ALL ON FUNCTION public.reopen_albaran_v1(UUID, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reopen_albaran_v1(UUID, TEXT, TEXT) TO service_role;

INSERT INTO public.audit_events (actor_type, actor_id, event_type, data)
VALUES ('migration', '014_reopen_confirmed_albaran', 'schema.reopen_enabled',
        jsonb_build_object('archived_notes_free_ingestion_index', true))
ON CONFLICT DO NOTHING;

COMMIT;
