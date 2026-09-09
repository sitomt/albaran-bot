-- Categoría de producto en el catálogo.
--
-- "¿Cuánto gasto en pescado?" no se puede responder mirando nombres sueltos:
-- hace falta una familia por ficha. La lista es cerrada para que el ranking por
-- categoría sea comparable entre meses. La propone el modelo cuando nace la
-- ficha y una persona puede corregirla con /categoria; la corrección humana
-- nunca se sobrescribe (categoria_decidida_por = 'telegram_user:…').
BEGIN;

ALTER TABLE public.productos_catalogo ADD COLUMN IF NOT EXISTS categoria TEXT;
ALTER TABLE public.productos_catalogo ADD COLUMN IF NOT EXISTS categoria_decidida_por TEXT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'productos_catalogo_categoria_valid') THEN
        ALTER TABLE public.productos_catalogo ADD CONSTRAINT productos_catalogo_categoria_valid
            CHECK (categoria IS NULL OR categoria IN (
                'pescado','marisco','carne','charcuteria','lacteos','fruta_verdura',
                'despensa','bebida','limpieza','otros'
            ));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_productos_catalogo_categoria
    ON public.productos_catalogo (categoria);

INSERT INTO public.audit_events (actor_type,actor_id,event_type,data)
VALUES ('migration','017_categoria_producto','schema.productos_catalogo_categoria',
        jsonb_build_object('valores', jsonb_build_array(
            'pescado','marisco','carne','charcuteria','lacteos','fruta_verdura',
            'despensa','bebida','limpieza','otros')))
ON CONFLICT DO NOTHING;

COMMIT;
