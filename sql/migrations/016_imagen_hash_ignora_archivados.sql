-- La quinta regla de unicidad que reabrir (014) no tenía en cuenta.
--
-- La tabla de albaranes impide guardar dos veces la misma foto de dos maneras:
-- por `ingestion_id` y por `imagen_hash` (la huella de la imagen). La 014 hizo
-- parcial la primera para que un albarán reabierto —archivado, con su huella
-- intacta— no chocase con su propia reconfirmación. La segunda, del esquema
-- original, siguió siendo absoluta: la reconfirmación fallaba con 23505 sobre
-- `idx_albaranes_imagen_hash`, el candidato corregido nunca se publicaba y el
-- gasto quedaba fuera de las consultas. Un albarán de 379,27 € estuvo así.
--
-- Revisadas las cinco reglas contra el flujo de reabrir:
--   albaranes_pkey               id nuevo por confirmación           ✓
--   uq_albaranes_idempotency     cada revisión usa «…#rN» (015)      ✓
--   uniq_albaran_prov_numnorm    parcial, ignora archivados          ✓
--   uq_albaranes_ingestion       parcial desde la 014                ✓
--   idx_albaranes_imagen_hash    absoluta                            ✗ → esta migración
BEGIN;

DROP INDEX IF EXISTS public.idx_albaranes_imagen_hash;
CREATE UNIQUE INDEX idx_albaranes_imagen_hash
    ON public.albaranes(imagen_hash)
    WHERE imagen_hash IS NOT NULL AND status NOT IN ('rejected','archived');

INSERT INTO public.audit_events (actor_type, actor_id, event_type, data)
VALUES ('migration', '016_imagen_hash_ignora_archivados', 'schema.reopen_image_hash_fixed',
        jsonb_build_object('index', 'idx_albaranes_imagen_hash', 'partial', true))
ON CONFLICT DO NOTHING;

COMMIT;
