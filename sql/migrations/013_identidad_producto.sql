-- Identidad de producto por proveedor.
--
-- Dos compras del mismo producto al mismo proveedor deben caer en la misma
-- ficha del catálogo, y dos productos distintos no deben fundirse nunca. La
-- 012 agrupaba por nombre normalizado; eso no une "Tomate Entero Éxito" con
-- "Tomate Entero Exito 1kg" (la IA escribe el nombre distinto cada día).
--
-- Resolución, en orden y parando en la primera que decide:
--   1. decisión explícita en la línea (una persona o Python ya eligieron ficha)
--   2. código de artículo del proveedor (estable en los que lo imprimen)
--   3. alias aprendido de una persona ("es el mismo" / "es otro")
--   4. nombre normalizado idéntico a una ficha existente
--   5. ficha nueva
-- El parecido de nombres NO decide aquí: solo propone (Python), y una persona
-- responde. Ante la duda, no fusionar.
BEGIN;

ALTER TABLE public.lineas_albaran ADD COLUMN IF NOT EXISTS codigo_proveedor TEXT;
ALTER TABLE public.productos_catalogo ADD COLUMN IF NOT EXISTS codigo_proveedor TEXT;
-- Nombre canónico + todas las variantes vistas, normalizadas: lo que busca el bot.
ALTER TABLE public.productos_catalogo ADD COLUMN IF NOT EXISTS nombres_busqueda TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_productos_catalogo_codigo
    ON public.productos_catalogo (proveedor_id, codigo_proveedor)
    WHERE codigo_proveedor IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.producto_alias (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    proveedor_id UUID NOT NULL REFERENCES public.proveedores(id) ON DELETE CASCADE,
    nombre_normalizado TEXT NOT NULL,
    -- NULL = "es otro producto": nunca proponer fusión para este nombre.
    producto_catalogo_id UUID REFERENCES public.productos_catalogo(id) ON DELETE CASCADE,
    decidido_por TEXT NOT NULL,
    motivo TEXT,
    creado_en TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (proveedor_id, nombre_normalizado)
);
ALTER TABLE public.producto_alias ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.producto_alias FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.producto_alias TO service_role;

CREATE OR REPLACE FUNCTION public.normalize_supplier_code(p_code TEXT)
RETURNS TEXT
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog AS $$
    SELECT NULLIF(regexp_replace(upper(COALESCE(p_code, '')), '[^A-Z0-9]', '', 'g'), '');
$$;

-- ¿Comparten al menos una palabra de 3+ letras? Salvaguarda para códigos
-- reutilizados: un código que apunta a un nombre sin nada en común no se cree.
CREATE OR REPLACE FUNCTION public.product_names_overlap(p_a TEXT, p_b TEXT)
RETURNS BOOLEAN
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog AS $$
    SELECT EXISTS (
        SELECT 1
        FROM regexp_split_to_table(COALESCE(p_a, ''), ' ') a
        JOIN regexp_split_to_table(COALESCE(p_b, ''), ' ') b ON a = b
        WHERE length(a) >= 3 AND a !~ '^[0-9]+$'
    );
$$;

CREATE OR REPLACE FUNCTION public.resolver_producto_catalogo_v1(
    p_proveedor_id UUID, p_codigo TEXT, p_nombre TEXT, p_forzado UUID DEFAULT NULL
) RETURNS TABLE (producto_id UUID, metodo TEXT)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_norm TEXT := public.normalize_product_name(p_nombre);
    v_cod TEXT := public.normalize_supplier_code(p_codigo);
    v_id UUID;
    v_alias RECORD;
    v_ficha RECORD;
BEGIN
    IF p_proveedor_id IS NULL OR v_norm IS NULL THEN
        RETURN;
    END IF;

    -- 1. Decisión explícita (persona o Python), validada contra el proveedor.
    IF p_forzado IS NOT NULL THEN
        SELECT id INTO v_id FROM public.productos_catalogo
        WHERE id = p_forzado AND proveedor_id = p_proveedor_id;
        IF v_id IS NOT NULL THEN
            producto_id := v_id; metodo := 'decision'; RETURN NEXT; RETURN;
        END IF;
    END IF;

    -- 2. Código de artículo del proveedor.
    IF v_cod IS NOT NULL THEN
        SELECT id, nombre_normalizado INTO v_ficha FROM public.productos_catalogo
        WHERE proveedor_id = p_proveedor_id AND codigo_proveedor = v_cod;
        IF FOUND THEN
            IF public.product_names_overlap(v_ficha.nombre_normalizado, v_norm) THEN
                producto_id := v_ficha.id; metodo := 'codigo'; RETURN NEXT; RETURN;
            END IF;
            -- Mismo código, nombre sin nada en común: el proveedor reutiliza
            -- códigos. No se fusiona; se sigue por nombre.
        END IF;
    END IF;

    -- 3. Alias decidido por una persona.
    SELECT producto_catalogo_id INTO v_alias FROM public.producto_alias
    WHERE proveedor_id = p_proveedor_id AND nombre_normalizado = v_norm;
    IF FOUND AND v_alias.producto_catalogo_id IS NOT NULL THEN
        producto_id := v_alias.producto_catalogo_id; metodo := 'alias'; RETURN NEXT; RETURN;
    END IF;

    -- 4. Nombre normalizado idéntico.
    SELECT id, codigo_proveedor INTO v_ficha FROM public.productos_catalogo
    WHERE proveedor_id = p_proveedor_id AND nombre_normalizado = v_norm;
    IF FOUND THEN
        IF v_cod IS NOT NULL AND v_ficha.codigo_proveedor IS NULL AND NOT EXISTS (
            SELECT 1 FROM public.productos_catalogo
            WHERE proveedor_id = p_proveedor_id AND codigo_proveedor = v_cod
        ) THEN
            -- La ficha aprende su código la primera vez que lo vemos impreso.
            UPDATE public.productos_catalogo SET codigo_proveedor = v_cod WHERE id = v_ficha.id;
        END IF;
        producto_id := v_ficha.id; metodo := 'nombre'; RETURN NEXT; RETURN;
    END IF;

    -- 5. Ficha nueva. Si el código ya lo tiene otra ficha (caso "reutilizado"
    -- de arriba), la nueva nace sin código para no violar la unicidad.
    INSERT INTO public.productos_catalogo (nombre_normalizado, proveedor_id, codigo_proveedor)
    VALUES (v_norm, p_proveedor_id,
            CASE WHEN v_cod IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM public.productos_catalogo
                WHERE proveedor_id = p_proveedor_id AND codigo_proveedor = v_cod)
            THEN v_cod END)
    ON CONFLICT (nombre_normalizado, proveedor_id) DO UPDATE SET
        codigo_proveedor = COALESCE(public.productos_catalogo.codigo_proveedor, EXCLUDED.codigo_proveedor)
    RETURNING id INTO v_id;
    producto_id := v_id; metodo := 'nuevo'; RETURN NEXT;
END $$;

-- Estadísticas de una ficha a partir de sus líneas confirmadas. Nunca borra la
-- ficha: conserva los alias que una persona decidió aunque hoy no haya compras.
DROP FUNCTION IF EXISTS public.refresh_producto_catalogo_v1(UUID, TEXT);
CREATE OR REPLACE FUNCTION public.refresh_producto_catalogo_v1(p_producto_id UUID)
RETURNS VOID
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_stats RECORD;
    v_nombre TEXT;
BEGIN
    IF p_producto_id IS NULL THEN RETURN; END IF;
    SELECT nombre_normalizado INTO v_nombre FROM public.productos_catalogo WHERE id = p_producto_id;
    IF NOT FOUND THEN RETURN; END IF;

    SELECT
        count(*) AS num_lineas,
        max(a.fecha) AS ultima_fecha,
        mode() WITHIN GROUP (ORDER BY lower(l.unidad)) AS unidad_base,
        mode() WITHIN GROUP (ORDER BY l.formato_envase) AS formato_habitual,
        (array_agg(l.precio_unitario ORDER BY a.fecha DESC, l.id DESC))[1] AS precio_ultima,
        (array_agg(l.codigo_proveedor ORDER BY a.fecha DESC, l.id DESC)
            FILTER (WHERE l.codigo_proveedor IS NOT NULL))[1] AS codigo,
        jsonb_agg(DISTINCT l.descripcion_limpia) AS variantes,
        string_agg(DISTINCT public.normalize_product_name(l.descripcion_limpia), ' ') AS nombres
    INTO v_stats
    FROM public.lineas_albaran l
    JOIN public.albaranes a ON a.id = l.albaran_id
    WHERE a.status = 'confirmed' AND l.producto_catalogo_id = p_producto_id;

    UPDATE public.productos_catalogo c SET
        variantes = COALESCE(v_stats.variantes, '[]'::jsonb),
        nombres_busqueda = btrim(v_nombre || ' ' || COALESCE(v_stats.nombres, '')),
        unidad_base = v_stats.unidad_base,
        formato_habitual = v_stats.formato_habitual,
        precio_ultima_compra = v_stats.precio_ultima,
        -- Precio medio ponderado solo entre compras en la unidad base: mezclar
        -- kilos con unidades daría un número que no es de nada.
        precio_medio_historico = (
            SELECT CASE WHEN sum(l.cantidad) > 0 THEN round(sum(l.importe_neto) / sum(l.cantidad), 4) END
            FROM public.lineas_albaran l JOIN public.albaranes a ON a.id = l.albaran_id
            WHERE a.status = 'confirmed' AND l.producto_catalogo_id = p_producto_id
              AND lower(l.unidad) IS NOT DISTINCT FROM v_stats.unidad_base
        ),
        ultima_compra_fecha = v_stats.ultima_fecha,
        codigo_proveedor = COALESCE(c.codigo_proveedor, v_stats.codigo)
    WHERE c.id = p_producto_id
      AND (v_stats.codigo IS NULL OR c.codigo_proveedor IS NOT NULL OR NOT EXISTS (
            SELECT 1 FROM public.productos_catalogo o
            WHERE o.proveedor_id = c.proveedor_id AND o.codigo_proveedor = v_stats.codigo AND o.id <> c.id));
END $$;

-- Asigna ficha a cada línea: BEFORE INSERT/UPDATE para que la fila nazca enlazada.
CREATE OR REPLACE FUNCTION public.trg_lineas_albaran_identidad()
RETURNS TRIGGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_proveedor UUID;
    v_ident JSONB := COALESCE(NEW.decisiones->'identidad', '{}'::jsonb);
    v_codigo TEXT := COALESCE(NEW.codigo_proveedor, v_ident->>'codigo_proveedor');
    v_forzado UUID := COALESCE(NEW.producto_catalogo_id,
                               NULLIF(v_ident->>'producto_catalogo_id', '')::uuid);
    v_res RECORD;
BEGIN
    SELECT proveedor_id INTO v_proveedor FROM public.albaranes WHERE id = NEW.albaran_id;
    IF v_proveedor IS NULL THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' AND NEW.producto_catalogo_id IS NOT DISTINCT FROM OLD.producto_catalogo_id
       AND NEW.descripcion_limpia IS NOT DISTINCT FROM OLD.descripcion_limpia
       AND NEW.producto_catalogo_id IS NOT NULL THEN
        RETURN NEW;  -- nada que resolver
    END IF;
    SELECT * INTO v_res FROM public.resolver_producto_catalogo_v1(
        v_proveedor, v_codigo, NEW.descripcion_limpia, v_forzado);
    IF v_res.producto_id IS NOT NULL THEN
        NEW.producto_catalogo_id := v_res.producto_id;
        NEW.codigo_proveedor := public.normalize_supplier_code(v_codigo);
        -- jsonb_set no crea claves intermedias: se garantiza "identidad" antes.
        NEW.decisiones := jsonb_set(
            COALESCE(NEW.decisiones, '{}'::jsonb) || jsonb_build_object('identidad', v_ident),
            '{identidad,resuelto}',
            jsonb_build_object('producto_catalogo_id', v_res.producto_id, 'metodo', v_res.metodo),
            true);
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_lineas_albaran_identidad ON public.lineas_albaran;
CREATE TRIGGER trg_lineas_albaran_identidad
    BEFORE INSERT OR UPDATE OF descripcion_limpia, producto_catalogo_id, decisiones
    ON public.lineas_albaran
    FOR EACH ROW EXECUTE FUNCTION public.trg_lineas_albaran_identidad();

-- Estadísticas: AFTER, por ficha enlazada (ya no por nombre).
CREATE OR REPLACE FUNCTION public.trg_lineas_albaran_catalogo()
RETURNS TRIGGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
BEGIN
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        PERFORM public.refresh_producto_catalogo_v1(NEW.producto_catalogo_id);
    END IF;
    IF TG_OP = 'DELETE' THEN
        PERFORM public.refresh_producto_catalogo_v1(OLD.producto_catalogo_id);
    ELSIF TG_OP = 'UPDATE' AND OLD.producto_catalogo_id IS DISTINCT FROM NEW.producto_catalogo_id THEN
        PERFORM public.refresh_producto_catalogo_v1(OLD.producto_catalogo_id);
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS trg_lineas_albaran_catalogo ON public.lineas_albaran;
CREATE TRIGGER trg_lineas_albaran_catalogo
    AFTER INSERT OR DELETE OR UPDATE OF producto_catalogo_id, descripcion_limpia, cantidad,
        precio_unitario, importe_neto, unidad, formato_envase, codigo_proveedor
    ON public.lineas_albaran
    FOR EACH ROW EXECUTE FUNCTION public.trg_lineas_albaran_catalogo();

CREATE OR REPLACE FUNCTION public.trg_albaranes_catalogo()
RETURNS TRIGGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE v_id UUID;
BEGIN
    FOR v_id IN
        SELECT DISTINCT producto_catalogo_id FROM public.lineas_albaran
        WHERE albaran_id = NEW.id AND producto_catalogo_id IS NOT NULL
    LOOP
        PERFORM public.refresh_producto_catalogo_v1(v_id);
    END LOOP;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS trg_albaranes_catalogo ON public.albaranes;
CREATE TRIGGER trg_albaranes_catalogo
    AFTER UPDATE OF status, proveedor_id ON public.albaranes
    FOR EACH ROW EXECUTE FUNCTION public.trg_albaranes_catalogo();

-- Una persona decide: "este nombre es la ficha X" o "este nombre es otro
-- producto" (p_producto NULL). Reenlaza las compras ya confirmadas.
CREATE OR REPLACE FUNCTION public.decidir_alias_producto_v1(
    p_proveedor_id UUID, p_nombre TEXT, p_producto_id UUID, p_actor_id TEXT, p_motivo TEXT DEFAULT NULL
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_norm TEXT := public.normalize_product_name(p_nombre);
    v_propia UUID;
    v_movidas INTEGER := 0;
    v_anterior UUID;
BEGIN
    IF p_proveedor_id IS NULL OR v_norm IS NULL OR btrim(COALESCE(p_actor_id, '')) = '' THEN
        RAISE EXCEPTION 'proveedor, nombre y actor son obligatorios' USING ERRCODE = '22023';
    END IF;
    IF p_producto_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM public.productos_catalogo WHERE id = p_producto_id AND proveedor_id = p_proveedor_id
    ) THEN
        RAISE EXCEPTION 'la ficha no pertenece al proveedor' USING ERRCODE = '23503';
    END IF;

    INSERT INTO public.producto_alias (proveedor_id, nombre_normalizado, producto_catalogo_id, decidido_por, motivo)
    VALUES (p_proveedor_id, v_norm, p_producto_id, p_actor_id, p_motivo)
    ON CONFLICT (proveedor_id, nombre_normalizado) DO UPDATE SET
        producto_catalogo_id = EXCLUDED.producto_catalogo_id,
        decidido_por = EXCLUDED.decidido_por, motivo = EXCLUDED.motivo, creado_en = now();

    IF p_producto_id IS NOT NULL THEN
        -- Las líneas con ese nombre que hoy cuelgan de otra ficha pasan a la elegida.
        SELECT id INTO v_propia FROM public.productos_catalogo
        WHERE proveedor_id = p_proveedor_id AND nombre_normalizado = v_norm AND id <> p_producto_id;
        FOR v_anterior IN
            SELECT DISTINCT l.producto_catalogo_id
            FROM public.lineas_albaran l JOIN public.albaranes a ON a.id = l.albaran_id
            WHERE a.proveedor_id = p_proveedor_id
              AND public.normalize_product_name(l.descripcion_limpia) = v_norm
              AND l.producto_catalogo_id IS DISTINCT FROM p_producto_id
        LOOP
            UPDATE public.lineas_albaran l SET producto_catalogo_id = p_producto_id
            FROM public.albaranes a
            WHERE a.id = l.albaran_id AND a.proveedor_id = p_proveedor_id
              AND l.producto_catalogo_id IS NOT DISTINCT FROM v_anterior
              AND public.normalize_product_name(l.descripcion_limpia) = v_norm;
            GET DIAGNOSTICS v_movidas = ROW_COUNT;
            PERFORM public.refresh_producto_catalogo_v1(v_anterior);
        END LOOP;
        PERFORM public.refresh_producto_catalogo_v1(p_producto_id);
        -- La ficha propia que quedó vacía se retira; la elegida hereda su código.
        IF v_propia IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM public.lineas_albaran WHERE producto_catalogo_id = v_propia
        ) THEN
            UPDATE public.productos_catalogo c SET codigo_proveedor = COALESCE(c.codigo_proveedor, o.codigo_proveedor)
            FROM public.productos_catalogo o WHERE c.id = p_producto_id AND o.id = v_propia
              AND NOT EXISTS (SELECT 1 FROM public.productos_catalogo x
                              WHERE x.proveedor_id = p_proveedor_id AND x.codigo_proveedor = o.codigo_proveedor AND x.id <> o.id);
            DELETE FROM public.productos_catalogo WHERE id = v_propia;
        END IF;
    END IF;

    INSERT INTO public.audit_events (actor_type, actor_id, event_type, data)
    VALUES ('telegram_user', p_actor_id, 'catalog.alias_decided',
            jsonb_build_object('proveedor_id', p_proveedor_id, 'nombre', v_norm,
                               'producto_catalogo_id', p_producto_id, 'lineas_movidas', v_movidas));
    RETURN jsonb_build_object('nombre', v_norm, 'producto_catalogo_id', p_producto_id,
                              'lineas_movidas', v_movidas);
END $$;

-- Reconstrucción: asigna ficha a lo que no la tenga y recalcula todas.
CREATE OR REPLACE FUNCTION public.rebuild_productos_catalogo_v1()
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_line RECORD;
    v_res RECORD;
    v_id UUID;
    v_count INTEGER := 0;
BEGIN
    FOR v_line IN
        SELECT l.id, l.descripcion_limpia, l.codigo_proveedor, l.decisiones, a.proveedor_id
        FROM public.lineas_albaran l JOIN public.albaranes a ON a.id = l.albaran_id
        WHERE l.producto_catalogo_id IS NULL AND a.proveedor_id IS NOT NULL
        ORDER BY a.fecha, l.id
    LOOP
        SELECT * INTO v_res FROM public.resolver_producto_catalogo_v1(
            v_line.proveedor_id,
            COALESCE(v_line.codigo_proveedor, v_line.decisiones->'identidad'->>'codigo_proveedor'),
            v_line.descripcion_limpia, NULL);
        IF v_res.producto_id IS NOT NULL THEN
            UPDATE public.lineas_albaran SET producto_catalogo_id = v_res.producto_id WHERE id = v_line.id;
        END IF;
    END LOOP;
    FOR v_id IN SELECT id FROM public.productos_catalogo LOOP
        PERFORM public.refresh_producto_catalogo_v1(v_id);
        v_count := v_count + 1;
    END LOOP;
    RETURN v_count;
END $$;

REVOKE ALL ON FUNCTION public.resolver_producto_catalogo_v1(UUID, TEXT, TEXT, UUID) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.refresh_producto_catalogo_v1(UUID) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.decidir_alias_producto_v1(UUID, TEXT, UUID, TEXT, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.rebuild_productos_catalogo_v1() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.decidir_alias_producto_v1(UUID, TEXT, UUID, TEXT, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.rebuild_productos_catalogo_v1() TO service_role;
GRANT EXECUTE ON FUNCTION public.normalize_supplier_code(TEXT) TO service_role;

SELECT public.rebuild_productos_catalogo_v1();

INSERT INTO public.audit_events (actor_type,actor_id,event_type,data)
VALUES ('migration','013_identidad_producto','schema.product_identity_enabled',
        jsonb_build_object('resolution', array['decision','codigo','alias','nombre','nuevo']))
ON CONFLICT DO NOTHING;

COMMIT;
