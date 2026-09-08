-- Catálogo de productos derivado de las líneas confirmadas.
--
-- La V2 dejó de rellenar `productos_catalogo` al reescribir la confirmación, y
-- las consultas se quedaron buscando a pelo sobre el texto crudo de cada línea
-- ("anchoas" no encontraba "Anchoa Cantábrica"). El catálogo vuelve como una
-- vista materializada a mano: se recalcula desde `lineas_albaran` con triggers,
-- así que cualquier ruta de confirmación, corrección o archivo lo deja al día
-- sin que Python tenga que acordarse.
--
-- La clave de agrupación es `nombre_normalizado` por proveedor: minúsculas, sin
-- acentos, sin signos y con los plurales simples reducidos. El mismo algoritmo
-- vive en src/product_names.py; tests/test_product_names.py vigila la paridad.
BEGIN;

CREATE OR REPLACE FUNCTION public.normalize_product_name(p_name TEXT)
RETURNS TEXT
LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT
SET search_path = pg_catalog AS $$
    SELECT NULLIF(btrim(regexp_replace(
        -- plural simple: "anchoas" -> "anchoa", "garbanzos" -> "garbanzo";
        -- solo en palabras de 4+ letras para no tocar "gas", "tres", "res".
        regexp_replace(
            regexp_replace(
                translate(lower(p_name),
                          'áéíóúàèìòùäëïöüâêîôûñç',
                          'aeiouaeiouaeiouaeiounc'),
                '[^a-z0-9]+', ' ', 'g'),
            '(\m[a-z]{3,})s\M', '\1', 'g'),
        '\s+', ' ', 'g')), '');
$$;

-- Recalcula (o elimina) una entrada del catálogo a partir de las líneas
-- confirmadas de ese proveedor con ese nombre normalizado, y enlaza las líneas.
CREATE OR REPLACE FUNCTION public.refresh_producto_catalogo_v1(
    p_proveedor_id UUID, p_nombre_normalizado TEXT
) RETURNS UUID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_id UUID;
    v_stats RECORD;
BEGIN
    IF p_proveedor_id IS NULL OR p_nombre_normalizado IS NULL THEN
        RETURN NULL;
    END IF;

    SELECT
        count(*)                                         AS num_lineas,
        max(a.fecha)                                     AS ultima_fecha,
        -- Precio medio ponderado por cantidad: sum(importe)/sum(cantidad).
        CASE WHEN sum(l.cantidad) > 0
             THEN round(sum(l.importe_neto) / sum(l.cantidad), 4) END AS precio_medio,
        mode() WITHIN GROUP (ORDER BY lower(l.unidad))   AS unidad_base,
        mode() WITHIN GROUP (ORDER BY l.formato_envase)  AS formato_habitual,
        (array_agg(l.precio_unitario ORDER BY a.fecha DESC, l.id DESC))[1] AS precio_ultima,
        jsonb_agg(DISTINCT l.descripcion_limpia)         AS variantes
    INTO v_stats
    FROM public.lineas_albaran l
    JOIN public.albaranes a ON a.id = l.albaran_id
    WHERE a.status = 'confirmed'
      AND a.proveedor_id = p_proveedor_id
      AND public.normalize_product_name(l.descripcion_limpia) = p_nombre_normalizado;

    IF v_stats.num_lineas = 0 THEN
        -- Sin compras confirmadas no hay producto: se desenlaza y se retira.
        UPDATE public.lineas_albaran l SET producto_catalogo_id = NULL
        FROM public.productos_catalogo c
        WHERE l.producto_catalogo_id = c.id
          AND c.proveedor_id = p_proveedor_id
          AND c.nombre_normalizado = p_nombre_normalizado;
        DELETE FROM public.productos_catalogo
        WHERE proveedor_id = p_proveedor_id AND nombre_normalizado = p_nombre_normalizado;
        RETURN NULL;
    END IF;

    INSERT INTO public.productos_catalogo (
        nombre_normalizado, proveedor_id, variantes, unidad_base, formato_habitual,
        precio_ultima_compra, precio_medio_historico, ultima_compra_fecha
    ) VALUES (
        p_nombre_normalizado, p_proveedor_id, COALESCE(v_stats.variantes, '[]'::jsonb),
        v_stats.unidad_base, v_stats.formato_habitual,
        v_stats.precio_ultima, v_stats.precio_medio, v_stats.ultima_fecha
    )
    ON CONFLICT (nombre_normalizado, proveedor_id) DO UPDATE SET
        variantes = EXCLUDED.variantes,
        unidad_base = EXCLUDED.unidad_base,
        formato_habitual = EXCLUDED.formato_habitual,
        precio_ultima_compra = EXCLUDED.precio_ultima_compra,
        precio_medio_historico = EXCLUDED.precio_medio_historico,
        ultima_compra_fecha = EXCLUDED.ultima_compra_fecha
    RETURNING id INTO v_id;

    UPDATE public.lineas_albaran l SET producto_catalogo_id = v_id
    FROM public.albaranes a
    WHERE a.id = l.albaran_id
      AND a.proveedor_id = p_proveedor_id
      AND public.normalize_product_name(l.descripcion_limpia) = p_nombre_normalizado
      AND l.producto_catalogo_id IS DISTINCT FROM v_id;

    RETURN v_id;
END $$;

-- Reconstrucción completa: para el arranque y como red de seguridad.
CREATE OR REPLACE FUNCTION public.rebuild_productos_catalogo_v1()
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_key RECORD;
    v_count INTEGER := 0;
BEGIN
    FOR v_key IN
        SELECT DISTINCT a.proveedor_id, public.normalize_product_name(l.descripcion_limpia) AS nombre
        FROM public.lineas_albaran l JOIN public.albaranes a ON a.id = l.albaran_id
        WHERE a.proveedor_id IS NOT NULL
        UNION
        SELECT proveedor_id, nombre_normalizado FROM public.productos_catalogo
    LOOP
        IF public.refresh_producto_catalogo_v1(v_key.proveedor_id, v_key.nombre) IS NOT NULL THEN
            v_count := v_count + 1;
        END IF;
    END LOOP;
    RETURN v_count;
END $$;

-- Triggers: cada cambio en una línea o en el estado de un albarán recalcula
-- solo los productos afectados.
CREATE OR REPLACE FUNCTION public.trg_lineas_albaran_catalogo()
RETURNS TRIGGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_proveedor UUID;
BEGIN
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT proveedor_id INTO v_proveedor FROM public.albaranes WHERE id = NEW.albaran_id;
        PERFORM public.refresh_producto_catalogo_v1(
            v_proveedor, public.normalize_product_name(NEW.descripcion_limpia));
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT proveedor_id INTO v_proveedor FROM public.albaranes WHERE id = OLD.albaran_id;
        IF TG_OP = 'DELETE'
           OR public.normalize_product_name(OLD.descripcion_limpia)
              IS DISTINCT FROM public.normalize_product_name(NEW.descripcion_limpia) THEN
            PERFORM public.refresh_producto_catalogo_v1(
                v_proveedor, public.normalize_product_name(OLD.descripcion_limpia));
        END IF;
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS trg_lineas_albaran_catalogo ON public.lineas_albaran;
CREATE TRIGGER trg_lineas_albaran_catalogo
    AFTER INSERT OR DELETE OR UPDATE OF descripcion_limpia, cantidad, precio_unitario,
        importe_neto, unidad, formato_envase
    ON public.lineas_albaran
    FOR EACH ROW EXECUTE FUNCTION public.trg_lineas_albaran_catalogo();

CREATE OR REPLACE FUNCTION public.trg_albaranes_catalogo()
RETURNS TRIGGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_key RECORD;
BEGIN
    FOR v_key IN
        SELECT DISTINCT public.normalize_product_name(l.descripcion_limpia) AS nombre
        FROM public.lineas_albaran l WHERE l.albaran_id = NEW.id
    LOOP
        PERFORM public.refresh_producto_catalogo_v1(NEW.proveedor_id, v_key.nombre);
        IF OLD.proveedor_id IS DISTINCT FROM NEW.proveedor_id THEN
            PERFORM public.refresh_producto_catalogo_v1(OLD.proveedor_id, v_key.nombre);
        END IF;
    END LOOP;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS trg_albaranes_catalogo ON public.albaranes;
CREATE TRIGGER trg_albaranes_catalogo
    AFTER UPDATE OF status, proveedor_id ON public.albaranes
    FOR EACH ROW EXECUTE FUNCTION public.trg_albaranes_catalogo();

CREATE INDEX IF NOT EXISTS idx_productos_catalogo_nombre
    ON public.productos_catalogo (nombre_normalizado);
CREATE INDEX IF NOT EXISTS idx_lineas_producto_catalogo
    ON public.lineas_albaran (producto_catalogo_id);

REVOKE ALL ON FUNCTION public.refresh_producto_catalogo_v1(UUID, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.rebuild_productos_catalogo_v1() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.rebuild_productos_catalogo_v1() TO service_role;
GRANT EXECUTE ON FUNCTION public.normalize_product_name(TEXT) TO service_role;

-- Primera carga con lo que ya existe. Idempotente: reaplicar recalcula lo mismo.
SELECT public.rebuild_productos_catalogo_v1();

INSERT INTO public.audit_events (actor_type,actor_id,event_type,data)
VALUES ('migration','012_productos_catalogo','schema.productos_catalogo_derived',
        jsonb_build_object('source','lineas_albaran','maintained_by','triggers'))
ON CONFLICT DO NOTHING;

COMMIT;
