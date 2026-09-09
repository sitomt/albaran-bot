-- Consultas agregadas de solo lectura para el asesor de compras.
--
-- El bot no genera SQL: el modelo elige una de estas funciones y le pasa
-- parámetros tipados (fechas, un proveedor, una categoría, un tope). Cada una
-- devuelve un único JSONB agregado, así no tropieza con el límite de 1.000
-- filas de PostgREST ni saca columnas internas. Solo cuentan albaranes
-- confirmados. Todas son STABLE: no escriben nada.
BEGIN;

-- Gasto por periodo, con desglose de IVA y comparación con el periodo anterior
-- de la misma longitud. p_agrupacion: 'dia' | 'semana' | 'mes'.
CREATE OR REPLACE FUNCTION public.q_gasto_periodo_v1(
    p_desde DATE, p_hasta DATE, p_proveedor_id UUID DEFAULT NULL, p_agrupacion TEXT DEFAULT 'mes'
) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_agrup TEXT := CASE WHEN p_agrupacion IN ('dia','semana','mes') THEN p_agrupacion ELSE 'mes' END;
    v_trunc TEXT := CASE v_agrup WHEN 'dia' THEN 'day' WHEN 'semana' THEN 'week' ELSE 'month' END;
    v_dias INTEGER;
    v_prev_desde DATE;
    v_prev_hasta DATE;
    v_actual RECORD;
    v_anterior RECORD;
    v_buckets JSONB;
    v_iva JSONB;
    v_ahorro NUMERIC;
BEGIN
    IF p_desde IS NULL OR p_hasta IS NULL OR p_desde > p_hasta THEN
        RETURN jsonb_build_object('error', 'periodo invalido');
    END IF;
    v_dias := (p_hasta - p_desde) + 1;
    v_prev_hasta := p_desde - 1;
    v_prev_desde := p_desde - v_dias;

    -- Lo que se habría pagado a tarifa menos lo pagado con descuento.
    SELECT COALESCE(sum((l.precio_unitario / (1 - l.descuento_pct / 100) - l.precio_unitario) * l.cantidad), 0)
    INTO v_ahorro
    FROM public.lineas_albaran l
    JOIN public.albaranes a ON a.id = l.albaran_id
    WHERE a.status = 'confirmed' AND a.fecha BETWEEN p_desde AND p_hasta
      AND (p_proveedor_id IS NULL OR a.proveedor_id = p_proveedor_id)
      AND l.descuento_pct > 0 AND l.descuento_pct < 100
      AND l.precio_unitario IS NOT NULL AND l.cantidad IS NOT NULL;

    SELECT count(*) AS n, COALESCE(sum(a.total), 0) AS total,
           COALESCE(sum(a.base_imponible), 0) AS base, COALESCE(sum(a.total_iva), 0) AS iva
    INTO v_actual
    FROM public.albaranes a
    WHERE a.status = 'confirmed' AND a.fecha BETWEEN p_desde AND p_hasta
      AND (p_proveedor_id IS NULL OR a.proveedor_id = p_proveedor_id);

    SELECT count(*) AS n, COALESCE(sum(a.total), 0) AS total
    INTO v_anterior
    FROM public.albaranes a
    WHERE a.status = 'confirmed' AND a.fecha BETWEEN v_prev_desde AND v_prev_hasta
      AND (p_proveedor_id IS NULL OR a.proveedor_id = p_proveedor_id);

    SELECT COALESCE(jsonb_agg(jsonb_build_object(
               'inicio', to_char(GREATEST(b.inicio, p_desde), 'YYYY-MM-DD'),
               'fin', to_char(LEAST(CASE v_agrup
                   WHEN 'dia' THEN b.inicio
                   WHEN 'semana' THEN b.inicio + 6
                   ELSE (b.inicio + interval '1 month' - interval '1 day')::date END, p_hasta), 'YYYY-MM-DD'),
               'total', b.total, 'base', b.base, 'iva', b.iva, 'n_albaranes', b.n
           ) ORDER BY b.inicio), '[]'::jsonb)
    INTO v_buckets
    FROM (
        SELECT date_trunc(v_trunc, a.fecha)::date AS inicio,
               round(sum(a.total), 2) AS total, round(sum(a.base_imponible), 2) AS base,
               round(sum(a.total_iva), 2) AS iva, count(*) AS n
        FROM public.albaranes a
        WHERE a.status = 'confirmed' AND a.fecha BETWEEN p_desde AND p_hasta
          AND (p_proveedor_id IS NULL OR a.proveedor_id = p_proveedor_id)
        GROUP BY 1
    ) b;

    SELECT COALESCE(jsonb_agg(jsonb_build_object(
               'tipo_iva', t.tipo, 'base', t.base, 'cuota', t.cuota
           ) ORDER BY t.tipo), '[]'::jsonb)
    INTO v_iva
    FROM (
        SELECT (d->>'tipo')::numeric AS tipo,
               round(sum((d->>'base')::numeric), 2) AS base,
               round(sum((d->>'cuota')::numeric), 2) AS cuota
        FROM public.albaranes a
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(a.detalle_iva) = 'array' THEN a.detalle_iva ELSE '[]'::jsonb END
        ) d
        WHERE a.status = 'confirmed' AND a.fecha BETWEEN p_desde AND p_hasta
          AND (p_proveedor_id IS NULL OR a.proveedor_id = p_proveedor_id)
          AND (d->>'tipo') ~ '^[0-9.]+$'
        GROUP BY 1
    ) t;

    RETURN jsonb_build_object(
        'desde', p_desde, 'hasta', p_hasta, 'agrupacion', v_agrup,
        'n_albaranes', v_actual.n, 'total', round(v_actual.total, 2),
        'base', round(v_actual.base, 2), 'iva', round(v_actual.iva, 2),
        'iva_por_tipo', v_iva, 'por_periodo', v_buckets,
        'ahorro_por_descuentos', round(v_ahorro, 2),
        'periodo_anterior', jsonb_build_object(
            'desde', v_prev_desde, 'hasta', v_prev_hasta,
            'n_albaranes', v_anterior.n, 'total', round(v_anterior.total, 2)
        ),
        'variacion_pct', CASE WHEN v_anterior.total > 0
            THEN round((v_actual.total - v_anterior.total) / v_anterior.total * 100, 1) END
    );
END $$;

-- Ranking de proveedores por gasto en un periodo, con su peso sobre el total
-- y lo que se gastó con cada uno en el periodo anterior de igual longitud.
CREATE OR REPLACE FUNCTION public.q_gasto_por_proveedor_v1(
    p_desde DATE, p_hasta DATE, p_limit INTEGER DEFAULT 20
) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
    v_limit INTEGER := LEAST(GREATEST(COALESCE(p_limit, 20), 1), 50);
    v_dias INTEGER;
    v_prev_desde DATE;
    v_prev_hasta DATE;
    v_total NUMERIC;
    v_ranking JSONB;
BEGIN
    IF p_desde IS NULL OR p_hasta IS NULL OR p_desde > p_hasta THEN
        RETURN jsonb_build_object('error', 'periodo invalido');
    END IF;
    v_dias := (p_hasta - p_desde) + 1;
    v_prev_hasta := p_desde - 1;
    v_prev_desde := p_desde - v_dias;

    SELECT COALESCE(sum(total), 0) INTO v_total
    FROM public.albaranes WHERE status = 'confirmed' AND fecha BETWEEN p_desde AND p_hasta;

    SELECT COALESCE(jsonb_agg(jsonb_build_object(
               'proveedor', r.nombre, 'proveedor_id', r.id,
               'n_albaranes', r.n, 'total', r.total,
               'pct_del_total', CASE WHEN v_total > 0 THEN round(r.total / v_total * 100, 1) END,
               'total_periodo_anterior', r.total_prev,
               'variacion_pct', CASE WHEN r.total_prev > 0
                   THEN round((r.total - r.total_prev) / r.total_prev * 100, 1) END,
               'forma_pago_habitual', r.forma_pago_habitual,
               'ultima_fecha', r.ultima,
               'ahorro_por_descuentos', (
                   SELECT round(COALESCE(sum((l.precio_unitario / (1 - l.descuento_pct / 100) - l.precio_unitario) * l.cantidad), 0), 2)
                   FROM public.lineas_albaran l
                   JOIN public.albaranes a2 ON a2.id = l.albaran_id
                   WHERE a2.status = 'confirmed' AND a2.proveedor_id = r.id
                     AND a2.fecha BETWEEN p_desde AND p_hasta
                     AND l.descuento_pct > 0 AND l.descuento_pct < 100
                     AND l.precio_unitario IS NOT NULL AND l.cantidad IS NOT NULL)
           ) ORDER BY r.total DESC, r.nombre), '[]'::jsonb)
    INTO v_ranking
    FROM (
        SELECT p.id, p.nombre, p.forma_pago_habitual,
               count(a.id) FILTER (WHERE a.fecha BETWEEN p_desde AND p_hasta) AS n,
               round(COALESCE(sum(a.total) FILTER (WHERE a.fecha BETWEEN p_desde AND p_hasta), 0), 2) AS total,
               round(COALESCE(sum(a.total) FILTER (WHERE a.fecha BETWEEN v_prev_desde AND v_prev_hasta), 0), 2) AS total_prev,
               max(a.fecha) FILTER (WHERE a.fecha BETWEEN p_desde AND p_hasta) AS ultima
        FROM public.proveedores p
        JOIN public.albaranes a ON a.proveedor_id = p.id AND a.status = 'confirmed'
        WHERE a.fecha BETWEEN v_prev_desde AND p_hasta
        GROUP BY p.id, p.nombre, p.forma_pago_habitual
        HAVING count(a.id) FILTER (WHERE a.fecha BETWEEN p_desde AND p_hasta) > 0
        ORDER BY total DESC, p.nombre
        LIMIT v_limit
    ) r;

    RETURN jsonb_build_object(
        'desde', p_desde, 'hasta', p_hasta, 'total', round(v_total, 2),
        'periodo_anterior', jsonb_build_object('desde', v_prev_desde, 'hasta', v_prev_hasta),
        'ranking', v_ranking
    );
END $$;

-- Ranking de productos por importe en un periodo, opcionalmente de un
-- proveedor o de una categoría; incluye el reparto por categoría y, si se
-- pide, los productos que se compraron en el periodo anterior pero no en este.
CREATE OR REPLACE FUNCTION public.q_gasto_por_producto_v1(
    p_desde DATE, p_hasta DATE, p_proveedor_id UUID DEFAULT NULL, p_categoria TEXT DEFAULT NULL,
    p_limit INTEGER DEFAULT 20, p_comparar_anterior BOOLEAN DEFAULT false
) RETURNS JSONB
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
WITH params AS (
    SELECT p_desde AS desde, p_hasta AS hasta,
           LEAST(GREATEST(COALESCE(p_limit, 20), 1), 50) AS lim,
           (p_desde - ((p_hasta - p_desde) + 1))::date AS prev_desde,
           (p_desde - 1)::date AS prev_hasta
),
lineas AS (
    SELECT l.id, l.producto_catalogo_id, l.cantidad, l.unidad, l.importe_neto, l.precio_unitario,
           a.fecha, a.proveedor_id,
           COALESCE(c.nombre_normalizado, public.normalize_product_name(l.descripcion_limpia)) AS producto,
           COALESCE(c.categoria, 'sin_categoria') AS categoria, p.nombre AS proveedor,
           COALESCE(l.producto_catalogo_id::text,
                    COALESCE(c.nombre_normalizado, public.normalize_product_name(l.descripcion_limpia))
                    || '|' || COALESCE(a.proveedor_id::text, '')) AS clave
    FROM public.lineas_albaran l
    JOIN public.albaranes a ON a.id = l.albaran_id AND a.status = 'confirmed'
    LEFT JOIN public.productos_catalogo c ON c.id = l.producto_catalogo_id
    LEFT JOIN public.proveedores p ON p.id = a.proveedor_id
    CROSS JOIN params
    WHERE a.fecha BETWEEN params.prev_desde AND params.hasta
      AND (p_proveedor_id IS NULL OR a.proveedor_id = p_proveedor_id)
      AND (p_categoria IS NULL OR c.categoria = p_categoria)
),
totales AS (
    SELECT COALESCE(sum(importe_neto) FILTER (WHERE fecha BETWEEN params.desde AND params.hasta), 0) AS total,
           COALESCE(sum(importe_neto) FILTER (WHERE fecha BETWEEN params.prev_desde AND params.prev_hasta), 0) AS total_prev
    FROM lineas CROSS JOIN params
    GROUP BY params.desde, params.hasta, params.prev_desde, params.prev_hasta
),
ranking AS (
    SELECT clave, producto, proveedor, categoria, count(*) AS n,
           round(sum(cantidad), 3) AS cantidad,
           mode() WITHIN GROUP (ORDER BY lower(unidad)) AS unidad,
           round(sum(importe_neto), 2) AS importe,
           (array_agg(precio_unitario ORDER BY fecha DESC, id DESC))[1] AS ultimo_precio,
           max(fecha) AS ultima
    FROM lineas CROSS JOIN params
    WHERE fecha BETWEEN params.desde AND params.hasta
    GROUP BY clave, producto, proveedor, categoria
    ORDER BY importe DESC, producto
    LIMIT (SELECT lim FROM params)
),
categorias AS (
    SELECT categoria, round(sum(importe_neto), 2) AS importe, count(DISTINCT clave) AS n
    FROM lineas CROSS JOIN params
    WHERE fecha BETWEEN params.desde AND params.hasta
    GROUP BY categoria
),
solo_anterior AS (
    SELECT prev.producto, prev.proveedor, round(sum(prev.importe_neto), 2) AS importe, max(prev.fecha) AS ultima
    FROM lineas prev CROSS JOIN params
    WHERE p_comparar_anterior
      AND prev.fecha BETWEEN params.prev_desde AND params.prev_hasta
      AND NOT EXISTS (
          SELECT 1 FROM lineas act
          WHERE act.fecha BETWEEN params.desde AND params.hasta AND act.clave = prev.clave
      )
    GROUP BY prev.producto, prev.proveedor
    ORDER BY importe DESC
    LIMIT (SELECT lim FROM params)
)
SELECT CASE
    WHEN p_desde IS NULL OR p_hasta IS NULL OR p_desde > p_hasta
        THEN jsonb_build_object('error', 'periodo invalido')
    ELSE jsonb_build_object(
        'desde', p_desde, 'hasta', p_hasta, 'categoria', p_categoria,
        'total', round(t.total, 2),
        'ranking', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                        'producto', r.producto, 'proveedor', r.proveedor, 'categoria', r.categoria,
                        'n_compras', r.n, 'cantidad', r.cantidad, 'unidad', r.unidad, 'importe', r.importe,
                        'pct_del_total', CASE WHEN t.total > 0 THEN round(r.importe / t.total * 100, 1) END,
                        'ultimo_precio', r.ultimo_precio, 'ultima_fecha', r.ultima
                    ) ORDER BY r.importe DESC, r.producto), '[]'::jsonb) FROM ranking r),
        'por_categoria', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                        'categoria', c.categoria, 'importe', c.importe, 'n_productos', c.n,
                        'pct_del_total', CASE WHEN t.total > 0 THEN round(c.importe / t.total * 100, 1) END
                    ) ORDER BY c.importe DESC), '[]'::jsonb) FROM categorias c),
        'periodo_anterior', jsonb_build_object(
            'desde', (SELECT prev_desde FROM params), 'hasta', (SELECT prev_hasta FROM params),
            'total', round(t.total_prev, 2)),
        'variacion_pct', CASE WHEN t.total_prev > 0
            THEN round((t.total - t.total_prev) / t.total_prev * 100, 1) END,
        'solo_en_periodo_anterior', (SELECT COALESCE(jsonb_agg(jsonb_build_object(
                        'producto', s.producto, 'proveedor', s.proveedor,
                        'importe_periodo_anterior', s.importe, 'ultima_fecha', s.ultima
                    ) ORDER BY s.importe DESC), '[]'::jsonb) FROM solo_anterior s)
    ) END
FROM (SELECT * FROM totales UNION ALL SELECT 0, 0 WHERE NOT EXISTS (SELECT 1 FROM totales)) t;
$$;

-- Productos cuyo precio ha cambiado en el periodo (referencia: última compra
-- antes del periodo o, si no la hay, la primera dentro; frente a la última
-- pagada dentro del periodo), y compras concretas pagadas por encima de lo
-- habitual para esa ficha. p_umbral_pct filtra ruido.
CREATE OR REPLACE FUNCTION public.q_variacion_precios_v1(
    p_desde DATE, p_hasta DATE, p_umbral_pct NUMERIC DEFAULT 5, p_limit INTEGER DEFAULT 20
) RETURNS JSONB
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
WITH params AS (
    SELECT LEAST(GREATEST(COALESCE(p_limit, 20), 1), 50) AS lim,
           GREATEST(COALESCE(p_umbral_pct, 5), 0) AS umbral
),
compras AS (
    SELECT l.producto_catalogo_id, l.precio_unitario, lower(l.unidad) AS unidad, a.fecha, l.id
    FROM public.lineas_albaran l
    JOIN public.albaranes a ON a.id = l.albaran_id AND a.status = 'confirmed'
    JOIN public.productos_catalogo c ON c.id = l.producto_catalogo_id
    WHERE a.fecha <= p_hasta AND l.precio_unitario IS NOT NULL AND l.precio_unitario > 0
      AND lower(l.unidad) IS NOT DISTINCT FROM c.unidad_base
),
finales AS (
    SELECT DISTINCT ON (producto_catalogo_id) producto_catalogo_id, precio_unitario, fecha, unidad
    FROM compras WHERE fecha BETWEEN p_desde AND p_hasta
    ORDER BY producto_catalogo_id, fecha DESC, id DESC
),
iniciales AS (
    SELECT DISTINCT ON (producto_catalogo_id) producto_catalogo_id, precio_unitario, fecha
    FROM compras
    ORDER BY producto_catalogo_id,
             (fecha < p_desde) DESC,
             CASE WHEN fecha < p_desde THEN fecha END DESC,
             CASE WHEN fecha >= p_desde THEN fecha END ASC,
             id
),
variaciones AS (
    SELECT c.nombre_normalizado AS producto, p.nombre AS proveedor, f.unidad,
           i.precio_unitario AS precio_inicial, i.fecha AS fecha_inicial,
           f.precio_unitario AS precio_final, f.fecha AS fecha_final,
           round((f.precio_unitario - i.precio_unitario) / i.precio_unitario * 100, 1) AS variacion_pct
    FROM finales f
    JOIN iniciales i ON i.producto_catalogo_id = f.producto_catalogo_id
    JOIN public.productos_catalogo c ON c.id = f.producto_catalogo_id
    LEFT JOIN public.proveedores p ON p.id = c.proveedor_id
    WHERE i.fecha < f.fecha AND i.precio_unitario > 0
),
anomalias AS (
    SELECT c.nombre_normalizado AS producto, p.nombre AS proveedor, a.fecha, a.numero_albaran,
           left(a.id::text, 8) AS referencia, l.precio_unitario AS precio_pagado,
           c.precio_medio_historico AS precio_habitual, l.unidad,
           round((l.precio_unitario - c.precio_medio_historico) / c.precio_medio_historico * 100, 1) AS desviacion_pct
    FROM public.lineas_albaran l
    JOIN public.albaranes a ON a.id = l.albaran_id AND a.status = 'confirmed'
    JOIN public.productos_catalogo c ON c.id = l.producto_catalogo_id
    LEFT JOIN public.proveedores p ON p.id = a.proveedor_id
    CROSS JOIN params
    WHERE a.fecha BETWEEN p_desde AND p_hasta
      AND c.precio_medio_historico > 0 AND l.precio_unitario IS NOT NULL
      AND lower(l.unidad) IS NOT DISTINCT FROM c.unidad_base
      AND (l.precio_unitario - c.precio_medio_historico) / c.precio_medio_historico * 100
          >= GREATEST(params.umbral, 10)
    ORDER BY desviacion_pct DESC
    LIMIT (SELECT lim FROM params)
)
SELECT CASE
    WHEN p_desde IS NULL OR p_hasta IS NULL OR p_desde > p_hasta
        THEN jsonb_build_object('error', 'periodo invalido')
    ELSE jsonb_build_object(
        'desde', p_desde, 'hasta', p_hasta, 'umbral_pct', (SELECT umbral FROM params),
        'subidas', (SELECT COALESCE(jsonb_agg(to_jsonb(v) ORDER BY v.variacion_pct DESC), '[]'::jsonb)
                    FROM (SELECT variaciones.* FROM variaciones, params WHERE variacion_pct >= params.umbral
                          ORDER BY variacion_pct DESC LIMIT (SELECT lim FROM params)) v),
        'bajadas', (SELECT COALESCE(jsonb_agg(to_jsonb(v) ORDER BY v.variacion_pct ASC), '[]'::jsonb)
                    FROM (SELECT variaciones.* FROM variaciones, params WHERE variacion_pct <= -params.umbral
                          ORDER BY variacion_pct ASC LIMIT (SELECT lim FROM params)) v),
        'compras_por_encima_de_lo_habitual',
            (SELECT COALESCE(jsonb_agg(to_jsonb(x) ORDER BY x.desviacion_pct DESC), '[]'::jsonb) FROM anomalias x)
    ) END;
$$;

REVOKE ALL ON FUNCTION public.q_gasto_periodo_v1(DATE, DATE, UUID, TEXT) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.q_gasto_por_proveedor_v1(DATE, DATE, INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.q_gasto_por_producto_v1(DATE, DATE, UUID, TEXT, INTEGER, BOOLEAN) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.q_variacion_precios_v1(DATE, DATE, NUMERIC, INTEGER) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.q_gasto_periodo_v1(DATE, DATE, UUID, TEXT) TO service_role;
GRANT EXECUTE ON FUNCTION public.q_gasto_por_proveedor_v1(DATE, DATE, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.q_gasto_por_producto_v1(DATE, DATE, UUID, TEXT, INTEGER, BOOLEAN) TO service_role;
GRANT EXECUTE ON FUNCTION public.q_variacion_precios_v1(DATE, DATE, NUMERIC, INTEGER) TO service_role;

INSERT INTO public.audit_events (actor_type,actor_id,event_type,data)
VALUES ('migration','018_consultas_lectura','schema.consultas_lectura',
        jsonb_build_object('funciones', jsonb_build_array(
            'q_gasto_periodo_v1','q_gasto_por_proveedor_v1',
            'q_gasto_por_producto_v1','q_variacion_precios_v1')))
ON CONFLICT DO NOTHING;

COMMIT;
