"""Herramientas de lectura del asesor de compras.

El modelo no escribe SQL: elige una de estas funciones y le pasa parámetros en
texto (un producto, un proveedor, dos fechas). Aquí se validan, se resuelven
los nombres contra la base de datos y se ejecuta una lectura fija, o bien por
PostgREST parametrizado o bien por una RPC agregada de la migración 018.

Cada herramienta devuelve siempre un sobre `{"datos": …}` o `{"error": …}`.
Nunca devuelve columnas internas (valores observados, decisiones, rutas de
Storage) ni texto OCR: solo nombres, cifras y fechas, con los textos
recortados. Un nombre de producto raro sigue siendo un nombre, no una orden.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Awaitable, Callable

from . import supabase_client as db
from .product_names import nombre_encaja, tokens_de_busqueda

logger = logging.getLogger(__name__)

CATEGORIAS = (
    "pescado", "marisco", "carne", "charcuteria", "lacteos", "fruta_verdura",
    "despensa", "bebida", "limpieza", "otros",
)
CATEGORIAS_LEGIBLES = {
    "pescado": "pescado", "marisco": "marisco", "carne": "carne",
    "charcuteria": "charcutería", "lacteos": "lácteos", "fruta_verdura": "fruta y verdura",
    "despensa": "despensa", "bebida": "bebida", "limpieza": "limpieza", "otros": "otros",
    "sin_categoria": "sin categoría",
}

_MAX_TEXTO = 120
_MAX_FILAS_LECTURA = 1_000  # el tope de PostgREST; el restaurante no necesita más
_MAX_CONTENIDO = 9_000       # caracteres por resultado que ve el modelo
_FECHA_MINIMA = date(2000, 1, 1)


class ToolError(Exception):
    """Un parámetro inválido o un dato que no existe. Llega al modelo como
    `{"error": …}` para que reformule o pregunte, nunca como excepción."""


@dataclass
class ToolContext:
    user_id: int | None = None
    hoy: date = field(default_factory=date.today)
    # El consumo de IA es un dato del operador del servicio, no del restaurante.
    es_operador: bool = False


# ── Saneado y validación ──────────────────────────────────────────────────────

def limpiar_termino(value: Any) -> str | None:
    """Normaliza un texto que acabará en un filtro. Nunca acepta comodines."""
    if value is None:
        return None
    value = str(value)
    value = re.sub(r"[\x00-\x1f\x7f%_*]", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" .,;:'\"`-()[]{}¿?¡!")
    return value[:80] or None


def _texto(value: Any) -> Any:
    if isinstance(value, str):
        limpio = " ".join(value.split())
        return limpio[:_MAX_TEXTO]
    return value


def _sanear(value: Any) -> Any:
    """Recorta todos los textos de una estructura y normaliza números."""
    if isinstance(value, dict):
        return {str(k)[:60]: _sanear(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanear(v) for v in value]
    if isinstance(value, str):
        return _texto(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, date):
        return value.isoformat()
    try:
        return float(value)
    except (TypeError, ValueError):
        return _texto(str(value))


def _fecha(value: Any, nombre: str) -> date | None:
    if value in (None, "", "null"):
        return None
    try:
        parsed = date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        raise ToolError(f"{nombre} debe ser una fecha AAAA-MM-DD")
    if parsed < _FECHA_MINIMA:
        raise ToolError(f"{nombre} es anterior al año 2000")
    return parsed


def _periodo(args: dict, ctx: ToolContext, *, obligatorio: bool = False) -> tuple[date, date]:
    """Dos fechas inclusivas. Sin `desde` se toma todo el histórico; sin `hasta`, hoy."""
    desde = _fecha(args.get("desde"), "desde")
    hasta = _fecha(args.get("hasta"), "hasta")
    if obligatorio and desde is None and hasta is None:
        raise ToolError("indica un periodo con desde y hasta")
    desde = desde or _FECHA_MINIMA
    hasta = hasta or max(ctx.hoy, desde)
    if desde > hasta:
        raise ToolError("desde no puede ser posterior a hasta")
    return desde, hasta


def _limite(value: Any, por_defecto: int = 20, maximo: int = 50) -> int:
    try:
        return max(1, min(int(value), maximo))
    except (TypeError, ValueError):
        return por_defecto


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _categoria(value: Any) -> str | None:
    if value in (None, ""):
        return None
    texto = str(value).strip().lower()
    texto = texto.translate(str.maketrans("áéíóúñ", "aeioun")).replace(" y ", "_").replace(" ", "_")
    alias = {
        "pescados": "pescado", "mariscos": "marisco", "carnes": "carne",
        "charcuterias": "charcuteria", "embutido": "charcuteria", "embutidos": "charcuteria",
        "lacteo": "lacteos", "queso": "lacteos", "quesos": "lacteos",
        "fruta": "fruta_verdura", "verdura": "fruta_verdura", "frutas": "fruta_verdura",
        "verduras": "fruta_verdura", "fruta_verduras": "fruta_verdura", "frutas_verduras": "fruta_verdura",
        "hortalizas": "fruta_verdura", "bebidas": "bebida", "vino": "bebida", "cerveza": "bebida",
        "seco": "despensa", "secos": "despensa", "conservas": "despensa", "conserva": "despensa",
        "otro": "otros",
    }
    texto = alias.get(texto, texto)
    if texto not in CATEGORIAS:
        raise ToolError("categoría desconocida; las válidas son: " + ", ".join(CATEGORIAS))
    return texto


# ── Resolución de nombres ─────────────────────────────────────────────────────

def _nombre_proveedor(row: dict) -> str:
    provider = row.get("proveedores") or {}
    return str(provider.get("nombre") or "") if isinstance(provider, dict) else ""


def _albaran(row: dict) -> dict:
    nested = row.get("albaranes") or {}
    return nested if isinstance(nested, dict) else {}


async def _resolver_proveedor(texto: Any) -> dict | None:
    """Un proveedor por nombre parcial, o None si no se indicó ninguno.

    Si varios encajan se pide al modelo que concrete: elegir uno al azar daría
    una cifra de otra empresa sin que nadie lo note.
    """
    termino = limpiar_termino(texto)
    if not termino:
        return None
    filas = await db.buscar_proveedores(termino)
    if not filas:
        # Segunda oportunidad palabra a palabra: "Lucas" encuentra "LUCAS CABALLERO S.L.".
        for palabra in termino.split():
            if len(palabra) >= 3:
                filas = await db.buscar_proveedores(palabra)
                if filas:
                    break
    if not filas:
        raise ToolError(f"no hay ningún proveedor que se llame '{termino}'; usa buscar_proveedor para ver los nombres reales")
    if len(filas) > 1:
        exactos = [f for f in filas if str(f.get("nombre", "")).casefold() == termino.casefold()]
        if len(exactos) == 1:
            return exactos[0]
        nombres = ", ".join(str(f.get("nombre")) for f in filas[:6])
        raise ToolError(f"varios proveedores encajan con '{termino}': {nombres}. Pregunta cuál o usa el nombre completo")
    return filas[0]


async def _lineas_producto(
    tokens: list[str], proveedor: str | None, desde: date | None, hasta: date | None,
) -> list[dict]:
    """Líneas confirmadas de un producto, buscando primero en el catálogo
    (nombres normalizados, sin acentos ni plurales) y después por nombre."""
    client = await db.get_client()
    query = client.table("lineas_albaran").select(
        "descripcion_limpia,producto_catalogo_id,cantidad,unidad,precio_unitario,importe_neto,"
        "peso_total_kg,peso_unitario_g,volumen_unitario_l,descuento_pct,"
        "albaranes!inner(id,fecha,numero_albaran,status,proveedores(nombre))"
    )
    query = query.eq("albaranes.status", "confirmed")
    if tokens:
        productos = await db.buscar_productos_catalogo(tokens)
        ids = [p["id"] for p in productos if p.get("id")]
        if ids:
            query = query.in_("producto_catalogo_id", ids)
    if desde:
        query = query.gte("albaranes.fecha", desde.isoformat())
    if hasta:
        query = query.lte("albaranes.fecha", hasta.isoformat())
    query = query.order("fecha", desc=True, foreign_table="albaranes").order("id")
    rows = db._safe_data(await query.limit(_MAX_FILAS_LECTURA).execute(), many=True)
    encajan = [r for r in rows if nombre_encaja(r.get("descripcion_limpia"), tokens)]
    if desde or hasta:
        def en_periodo(r: dict) -> bool:
            try:
                f = date.fromisoformat(str(_albaran(r).get("fecha"))[:10])
            except (TypeError, ValueError):
                return False
            return (desde is None or f >= desde) and (hasta is None or f <= hasta)
        encajan = [r for r in encajan if en_periodo(r)]
    if not proveedor:
        return encajan
    con_proveedor = [
        r for r in encajan
        if proveedor.casefold() in _nombre_proveedor(_albaran(r)).casefold()
    ]
    if con_proveedor or not tokens:
        return con_proveedor
    # "anchoas Cesmar": Cesmar es la marca, no quien la vende. Si ningún
    # proveedor se llama así pero el nombre del producto sí lo contiene, era
    # parte del producto. Nunca al revés: un proveedor real no se degrada.
    marca = tokens_de_busqueda(proveedor)
    como_marca = [r for r in encajan if nombre_encaja(r.get("descripcion_limpia"), marca)]
    if como_marca:
        logger.info("[tools] '%s' no es proveedor; se usa como marca del producto", proveedor)
    return como_marca


def total_kg(lines: list[dict]) -> tuple[float, int]:
    """Kilos totales y cuántas líneas no se pudieron convertir a peso.

    Un producto puede llegar a granel (unidad 'kg') o en envases contables cuyo
    peso unitario sí conocemos ('12 ud de 1 kg' = 12 kg). Las líneas sin peso
    conocido no se estiman: se cuentan aparte para avisar.
    """
    total = 0.0
    desconocidas = 0
    for row in lines:
        if str(row.get("unidad", "")).lower() == "kg":
            total += _num(row.get("peso_total_kg") or row.get("cantidad"))
        elif row.get("peso_total_kg"):
            total += _num(row.get("peso_total_kg"))
        elif row.get("peso_unitario_g"):
            total += _num(row.get("cantidad")) * _num(row.get("peso_unitario_g")) / 1000.0
        else:
            desconocidas += 1
    return total, desconocidas


# ── Herramientas ──────────────────────────────────────────────────────────────

async def buscar_producto(args: dict, ctx: ToolContext) -> dict:
    termino = limpiar_termino(args.get("texto"))
    if not termino:
        raise ToolError("indica el nombre o parte del nombre del producto")
    tokens = tokens_de_busqueda(termino)
    fichas = await db.buscar_productos_catalogo(tokens)
    if not fichas and len(tokens) > 1:
        # "aceite de oliva virgen" no coincide letra a letra: probar con las
        # palabras más largas por separado y unir resultados.
        vistos: dict[str, dict] = {}
        for token in sorted(tokens, key=len, reverse=True)[:2]:
            if len(token) >= 4:
                for ficha in await db.buscar_productos_catalogo([token]):
                    vistos.setdefault(str(ficha.get("id")), ficha)
        fichas = list(vistos.values())
    fichas.sort(key=lambda f: str(f.get("ultima_compra_fecha") or ""), reverse=True)
    datos = [
        {
            "producto": f.get("nombre_normalizado"),
            "nombres_en_albaran": [v for v in (f.get("variantes") or []) if isinstance(v, str)][:3],
            "proveedor": _nombre_proveedor(f),
            "categoria": CATEGORIAS_LEGIBLES.get(f.get("categoria") or "sin_categoria", f.get("categoria")),
            "unidad": f.get("unidad_base"),
            "ultimo_precio": f.get("precio_ultima_compra"),
            "precio_medio": f.get("precio_medio_historico"),
            "ultima_compra": f.get("ultima_compra_fecha"),
        }
        for f in fichas[:25]
    ]
    return {"datos": datos, "n": len(datos), "buscado": termino}


async def buscar_proveedor(args: dict, ctx: ToolContext) -> dict:
    termino = limpiar_termino(args.get("texto")) or ""
    filas = await db.buscar_proveedores(termino)
    if not filas and termino:
        for palabra in termino.split():
            if len(palabra) >= 3:
                filas = await db.buscar_proveedores(palabra)
                if filas:
                    break
    datos = [
        {
            "proveedor": f.get("nombre"), "forma_pago_habitual": f.get("forma_pago_habitual"),
            "telefono": f.get("telefono"), "email": f.get("email"),
        }
        for f in filas[:30]
    ]
    return {"datos": datos, "n": len(datos), "buscado": termino or "todos"}


async def compras_producto(args: dict, ctx: ToolContext) -> dict:
    termino = limpiar_termino(args.get("producto"))
    if not termino:
        raise ToolError("indica el producto")
    proveedor = limpiar_termino(args.get("proveedor"))
    desde, hasta = _periodo(args, ctx)
    periodo_dado = bool(args.get("desde") or args.get("hasta"))
    limite = _limite(args.get("limit"), 20, 50)
    tokens = tokens_de_busqueda(termino)
    lineas = await _lineas_producto(
        tokens, proveedor, desde if periodo_dado else None, hasta if periodo_dado else None,
    )
    if not lineas:
        return {"datos": [], "n": 0, "buscado": termino, "proveedor": proveedor,
                "aviso": "sin compras confirmadas de ese producto en ese periodo"}

    lineas.sort(key=lambda r: str(_albaran(r).get("fecha") or ""), reverse=True)
    compras = []
    for r in lineas[:limite]:
        volumen = _num(r.get("volumen_unitario_l"))
        neto = _num(r.get("precio_unitario"))
        compras.append({
            "fecha": _albaran(r).get("fecha"), "proveedor": _nombre_proveedor(_albaran(r)),
            "producto": r.get("descripcion_limpia"), "cantidad": r.get("cantidad"),
            "unidad": r.get("unidad") or "ud", "precio_unitario": neto,
            "descuento_pct": r.get("descuento_pct") or None, "importe": r.get("importe_neto"),
            "peso_envase_g": r.get("peso_unitario_g") or None,
            "precio_por_litro": round(neto / volumen, 4) if volumen else None,
            "referencia_albaran": str(_albaran(r).get("id") or "")[:8] or None,
        })

    # Resumen sobre TODAS las líneas que encajan, no solo las mostradas.
    por_unidad: dict[str, float] = {}
    for r in lineas:
        unidad = str(r.get("unidad") or "ud").lower()
        por_unidad[unidad] = round(por_unidad.get(unidad, 0.0) + _num(r.get("cantidad")), 3)
    kilos, sin_peso = total_kg(lineas)
    total = round(sum(_num(r.get("importe_neto")) for r in lineas), 2)
    ahorro = 0.0
    for r in lineas:
        dto = _num(r.get("descuento_pct"))
        if 0 < dto < 100:
            neto = _num(r.get("precio_unitario"))
            ahorro += (neto / (1 - dto / 100) - neto) * _num(r.get("cantidad"))
    fechas = sorted(str(_albaran(r).get("fecha") or "") for r in lineas if _albaran(r).get("fecha"))
    ultimos: list[dict] = []
    vistos: set[str] = set()
    for r in lineas:
        clave = str(r.get("producto_catalogo_id") or r.get("descripcion_limpia") or "")
        if clave in vistos:
            continue
        vistos.add(clave)
        dto = _num(r.get("descuento_pct"))
        neto = _num(r.get("precio_unitario"))
        ultimos.append({
            "producto": r.get("descripcion_limpia"), "proveedor": _nombre_proveedor(_albaran(r)),
            "ultimo_precio": neto, "el_precio_es_por": r.get("unidad") or "ud",
            "descuento_pct": dto or None,
            "precio_tarifa": round(neto / (1 - dto / 100), 4) if 0 < dto < 100 else None,
            "fecha": _albaran(r).get("fecha"),
        })
        if len(ultimos) >= 10:
            break
    cantidad_base = sum(_num(r.get("cantidad")) for r in lineas)
    resumen: dict[str, Any] = {
        "n_compras": len(lineas), "total_gastado": total,
        "cantidad_total_por_unidad": por_unidad,
        "kilos_totales": round(kilos, 3) if kilos else None,
        "compras_sin_peso_conocido": sin_peso or None,
        "precio_medio_ponderado": round(total / cantidad_base, 4) if cantidad_base else None,
        "ahorro_por_descuentos": round(ahorro, 2) if ahorro else None,
        "primera_compra": fechas[0] if fechas else None, "ultima_compra": fechas[-1] if fechas else None,
        "proveedores": sorted({_nombre_proveedor(_albaran(r)) for r in lineas} - {""}),
        "productos_distintos": len(vistos),
        "ultimo_precio_por_producto": ultimos,
    }
    if len(fechas) >= 2:
        try:
            dias = (date.fromisoformat(fechas[-1][:10]) - date.fromisoformat(fechas[0][:10])).days
            distintas = len(set(fechas))
            if distintas >= 2 and dias > 0:
                resumen["dias_entre_compras_media"] = round(dias / (distintas - 1), 1)
        except ValueError:
            pass
    return {"datos": compras, "n": len(compras), "n_total": len(lineas), "buscado": termino,
            "proveedor": proveedor, "resumen": resumen}


async def albaranes(args: dict, ctx: ToolContext) -> dict:
    desde, hasta = _periodo(args, ctx)
    periodo_dado = bool(args.get("desde") or args.get("hasta"))
    proveedor = await _resolver_proveedor(args.get("proveedor"))
    orden = "total" if str(args.get("orden") or "").lower() == "total" else "fecha"
    limite = _limite(args.get("limit"), 20, 50)
    client = await db.get_client()
    query = (
        client.table("albaranes")
        .select("id,numero_albaran,fecha,forma_pago,base_imponible,total_iva,total,detalle_iva,origen,proveedores(nombre)")
        .eq("status", "confirmed")
    )
    if proveedor:
        query = query.eq("proveedor_id", proveedor["id"])
    if periodo_dado:
        query = query.gte("fecha", desde.isoformat()).lte("fecha", hasta.isoformat())
    query = query.order("fecha", desc=True).limit(_MAX_FILAS_LECTURA)
    rows = db._safe_data(await query.execute(), many=True)
    if orden == "total":
        rows.sort(key=lambda r: _num(r.get("total")), reverse=True)
    datos = []
    for r in rows[:limite]:
        detalle = r.get("detalle_iva")
        iva_por_tipo = [
            {"tipo_iva": b.get("tipo"), "base": b.get("base"), "cuota": b.get("cuota")}
            for b in (detalle if isinstance(detalle, list) else []) if isinstance(b, dict)
        ]
        datos.append({
            "referencia": str(r.get("id") or "")[:8], "numero_albaran": r.get("numero_albaran"),
            "fecha": r.get("fecha"), "proveedor": _nombre_proveedor(r),
            "total": r.get("total"), "base": r.get("base_imponible"), "iva": r.get("total_iva"),
            "iva_por_tipo": iva_por_tipo or None, "forma_pago": r.get("forma_pago"),
            "origen": "a mano" if r.get("origen") == "manual" else "foto",
        })
    mayor = max(rows, key=lambda r: _num(r.get("total")), default=None)
    resumen = {
        "n_albaranes": len(rows),
        "total": round(sum(_num(r.get("total")) for r in rows), 2),
        "base": round(sum(_num(r.get("base_imponible")) for r in rows), 2),
        "iva": round(sum(_num(r.get("total_iva")) for r in rows), 2),
        "mas_caro": {
            "referencia": str(mayor.get("id") or "")[:8], "proveedor": _nombre_proveedor(mayor),
            "fecha": mayor.get("fecha"), "total": mayor.get("total"),
        } if mayor else None,
        "proveedores": sorted({_nombre_proveedor(r) for r in rows} - {""}),
    }
    return {"datos": datos, "n": len(datos), "n_total": len(rows),
            "proveedor": proveedor.get("nombre") if proveedor else None,
            "desde": desde.isoformat() if periodo_dado else None,
            "hasta": hasta.isoformat() if periodo_dado else None, "resumen": resumen}


async def gasto_periodo(args: dict, ctx: ToolContext) -> dict:
    desde, hasta = _periodo(args, ctx)
    proveedor = await _resolver_proveedor(args.get("proveedor"))
    agrupacion = str(args.get("agrupacion") or "mes").lower()
    if agrupacion not in {"dia", "semana", "mes"}:
        agrupacion = "mes"
    datos = await db.consulta_lectura("q_gasto_periodo_v1", {
        "p_desde": desde.isoformat(), "p_hasta": hasta.isoformat(),
        "p_proveedor_id": proveedor["id"] if proveedor else None, "p_agrupacion": agrupacion,
    })
    if datos.get("error"):
        raise ToolError(str(datos["error"]))
    datos["proveedor"] = proveedor.get("nombre") if proveedor else None
    return {"datos": datos}


async def gasto_por_proveedor(args: dict, ctx: ToolContext) -> dict:
    desde, hasta = _periodo(args, ctx)
    datos = await db.consulta_lectura("q_gasto_por_proveedor_v1", {
        "p_desde": desde.isoformat(), "p_hasta": hasta.isoformat(),
        "p_limit": _limite(args.get("limit"), 20, 50),
    })
    if datos.get("error"):
        raise ToolError(str(datos["error"]))
    for fila in datos.get("ranking") or []:
        if isinstance(fila, dict):
            fila.pop("proveedor_id", None)
    return {"datos": datos, "n": len(datos.get("ranking") or [])}


async def gasto_por_producto(args: dict, ctx: ToolContext) -> dict:
    desde, hasta = _periodo(args, ctx)
    proveedor = await _resolver_proveedor(args.get("proveedor"))
    categoria = _categoria(args.get("categoria"))
    datos = await db.consulta_lectura("q_gasto_por_producto_v1", {
        "p_desde": desde.isoformat(), "p_hasta": hasta.isoformat(),
        "p_proveedor_id": proveedor["id"] if proveedor else None,
        "p_categoria": categoria, "p_limit": _limite(args.get("limit"), 20, 50),
        "p_comparar_anterior": bool(args.get("comparar_con_periodo_anterior")),
    })
    if datos.get("error"):
        raise ToolError(str(datos["error"]))
    for fila in datos.get("ranking") or []:
        if isinstance(fila, dict) and fila.get("categoria"):
            fila["categoria"] = CATEGORIAS_LEGIBLES.get(fila["categoria"], fila["categoria"])
    for fila in datos.get("por_categoria") or []:
        if isinstance(fila, dict) and fila.get("categoria"):
            fila["categoria"] = CATEGORIAS_LEGIBLES.get(fila["categoria"], fila["categoria"])
    datos["proveedor"] = proveedor.get("nombre") if proveedor else None
    if not (datos.get("ranking") or []):
        datos["aviso"] = "sin compras confirmadas con esos filtros en ese periodo"
    return {"datos": datos, "n": len(datos.get("ranking") or [])}


async def variacion_precios(args: dict, ctx: ToolContext) -> dict:
    desde, hasta = _periodo(args, ctx)
    try:
        umbral = max(0.0, min(float(args.get("umbral_pct") or 5), 500.0))
    except (TypeError, ValueError):
        umbral = 5.0
    datos = await db.consulta_lectura("q_variacion_precios_v1", {
        "p_desde": desde.isoformat(), "p_hasta": hasta.isoformat(),
        "p_umbral_pct": umbral, "p_limit": _limite(args.get("limit"), 20, 50),
    })
    if datos.get("error"):
        raise ToolError(str(datos["error"]))
    n = len(datos.get("subidas") or []) + len(datos.get("bajadas") or [])
    if not n and not datos.get("compras_por_encima_de_lo_habitual"):
        datos["aviso"] = (
            "ningún producto comprado más de una vez ha cambiado de precio por encima del umbral "
            "en ese periodo; hacen falta al menos dos compras del mismo producto para comparar"
        )
    return {"datos": datos, "n": n}


async def estado_operativo(args: dict, ctx: ToolContext) -> dict:
    metricas = await db.metricas_operativas()
    pendientes: list[dict] = []
    if ctx.user_id is not None:
        for ing in await db.listar_ingestions_pendientes_revision(ctx.user_id):
            motivos = sorted({
                str(item.get("reason_code") or "") for item in (ing.get("review_items") or [])
                if isinstance(item, dict) and item.get("status") == "open"
            } - {""})
            pendientes.append({
                "referencia": str(ing.get("id") or "")[:8],
                "recibido": str(ing.get("received_at") or "")[:16],
                "motivos": motivos[:5],
            })
    recientes = [
        {
            "referencia": str(r.get("id") or "")[:8], "proveedor": _nombre_proveedor(r),
            "fecha": r.get("fecha"), "total": r.get("total"),
            "estado": "archivado" if r.get("status") == "archived" else "confirmado",
        }
        for r in await db.listar_albaranes_recientes(5)
    ]
    ingestions = metricas.get("ingestions") or {}
    datos = {
        "pendientes_de_revision": pendientes[:10], "n_pendientes": len(pendientes),
        "fotos_en_cola": int(ingestions.get("queued", 0)) + int(ingestions.get("processing", 0)),
        "fotos_fallidas": int(ingestions.get("failed", 0)),
        "revision_mas_antigua_horas": metricas.get("oldest_review_hours"),
        "ultimos_5_albaranes_de_cualquier_proveedor": recientes,
        "como_revisar": "el dueño puede escribir /revisar REFERENCIA o /detalle REFERENCIA",
    }
    # El consumo de IA no se expone aquí para nadie: el operador lo consulta con
    # /costes, que da la cifra exacta. Así ninguna respuesta del chat puede
    # filtrarlo por mucho que se insista en la pregunta.
    return {"datos": datos}


# ── Catálogo de herramientas para el modelo ───────────────────────────────────

_PERIODO_PROPS = {
    "desde": {"type": "string", "description": "Fecha inicial inclusive, AAAA-MM-DD. Vacío = todo el histórico."},
    "hasta": {"type": "string", "description": "Fecha final inclusive, AAAA-MM-DD. Vacío = hoy."},
}

TOOLS: list[dict] = [
    {"type": "function", "function": {
        "name": "buscar_producto",
        "description": "Busca productos del catálogo por nombre parcial (sin acentos ni plurales, cualquier orden de palabras). Busca por el nombre que aparece en el albarán: un genérico como 'cerveza', 'pescado' o 'carne' puede no aparecer (los productos se llaman 'pilsen', 'rodaballo'…); en ese caso usa gasto_por_producto con la categoría. Devuelve cada ficha con su proveedor, categoría, unidad, último precio, precio medio y última compra. Úsala para saber qué productos existen, si un nombre es ambiguo (varias marcas o proveedores) o para comparar precios entre proveedores del mismo producto.",
        "parameters": {"type": "object", "properties": {
            "texto": {"type": "string", "description": "Nombre o parte del nombre del producto, p. ej. 'anchoas' o 'aceite oliva'."},
        }, "required": ["texto"]},
    }},
    {"type": "function", "function": {
        "name": "buscar_proveedor",
        "description": "Lista proveedores por nombre parcial, con su forma de pago habitual y contacto. Con texto vacío lista todos los proveedores.",
        "parameters": {"type": "object", "properties": {
            "texto": {"type": "string", "description": "Nombre o parte del nombre del proveedor. Vacío para listarlos todos."},
        }},
    }},
    {"type": "function", "function": {
        "name": "compras_producto",
        "description": "Compras confirmadas de un producto: cada línea (fecha, proveedor, cantidad, unidad, precio neto, descuento, importe) y un resumen con total gastado, cantidades por unidad, kilos, precio medio ponderado, ahorro por descuentos, primera y última compra, días medios entre compras y último precio de cada producto distinto. Sirve para precio actual, cuánto se ha comprado, cuánto se ha gastado en él, cuándo fue la última compra y con qué frecuencia se compra.",
        "parameters": {"type": "object", "properties": {
            "producto": {"type": "string", "description": "Nombre del producto tal y como lo dice la persona ('anchoas', 'harina Miau', 'tomate entero')."},
            "proveedor": {"type": "string", "description": "Opcional: solo compras a este proveedor."},
            **_PERIODO_PROPS,
            "limit": {"type": "integer", "description": "Máximo de líneas detalladas a devolver (1-50, por defecto 20). El resumen siempre cubre todas."},
        }, "required": ["producto"]},
    }},
    {"type": "function", "function": {
        "name": "albaranes",
        "description": "Lista de albaranes confirmados (referencia, número, fecha, proveedor, total, base, IVA por tipo, forma de pago) con resumen: cuántos hay, total, IVA y cuál es el más caro. Para preguntas sobre albaranes concretos, cuántos ha traído un proveedor, forma de pago de un albarán o desglose de IVA de un periodo.",
        "parameters": {"type": "object", "properties": {
            "proveedor": {"type": "string", "description": "Opcional: solo albaranes de este proveedor."},
            **_PERIODO_PROPS,
            "orden": {"type": "string", "enum": ["fecha", "total"], "description": "'fecha' (más reciente primero) o 'total' (más caro primero)."},
            "limit": {"type": "integer", "description": "Máximo de albaranes a devolver (1-50, por defecto 20)."},
        }},
    }},
    {"type": "function", "function": {
        "name": "gasto_periodo",
        "description": "Gasto total en un periodo (total, base, IVA por tipo, número de albaranes, ahorro por descuentos), desglosado por día, semana o mes (cada tramo trae su fecha de inicio y fin reales), y comparación automática con el periodo anterior de la misma duración (total y variación en %). Para '¿cuánto llevo gastado?', '¿y comparado con el mes pasado?', evolución mensual, IVA soportado, cuánto me ahorro con los descuentos (de un proveedor si se indica).",
        "parameters": {"type": "object", "properties": {
            **_PERIODO_PROPS,
            "proveedor": {"type": "string", "description": "Opcional: solo gasto con este proveedor."},
            "agrupacion": {"type": "string", "enum": ["dia", "semana", "mes"], "description": "Cómo desglosar la evolución. Por defecto 'mes'."},
        }},
    }},
    {"type": "function", "function": {
        "name": "gasto_por_proveedor",
        "description": "Ranking de proveedores por gasto en un periodo: total, número de albaranes, porcentaje del total, gasto en el periodo anterior y variación, forma de pago habitual y ahorro por descuentos con cada uno. Para '¿con quién gasto más?', '¿qué porcentaje es cada proveedor?', 'resumen por proveedor', '¿qué proveedor me hace más descuento?'.",
        "parameters": {"type": "object", "properties": {
            **_PERIODO_PROPS,
            "limit": {"type": "integer", "description": "Máximo de proveedores (1-50, por defecto 20)."},
        }},
    }},
    {"type": "function", "function": {
        "name": "gasto_por_producto",
        "description": "Ranking de productos por importe en un periodo, con cantidad, unidad, último precio y porcentaje, más el reparto del gasto por categoría (pescado, marisco, carne, charcutería, lácteos, fruta y verdura, despensa, bebida, limpieza, otros). Filtrable por proveedor y por categoría. Con comparar_con_periodo_anterior devuelve además los productos que se compraron en el periodo anterior y no en este. Para '¿en qué gasto más?', '¿qué le compro a X?', '¿cuánto gasto en pescado?', '¿qué he dejado de comprar?'.",
        "parameters": {"type": "object", "properties": {
            **_PERIODO_PROPS,
            "proveedor": {"type": "string", "description": "Opcional: solo productos de este proveedor."},
            "categoria": {"type": "string", "enum": list(CATEGORIAS), "description": "Opcional: solo productos de esta categoría."},
            "limit": {"type": "integer", "description": "Máximo de productos (1-50, por defecto 20)."},
            "comparar_con_periodo_anterior": {"type": "boolean", "description": "true para saber qué productos del periodo anterior ya no se compran."},
        }},
    }},
    {"type": "function", "function": {
        "name": "variacion_precios",
        "description": "Productos cuyo precio ha subido o bajado en un periodo (precio de referencia, precio final, fechas, % de variación) y compras pagadas claramente por encima del precio habitual de ese producto, con referencia de albarán. Para '¿qué ha subido?', '¿ha subido el aceite?' (combínalo con compras_producto), '¿me han cobrado algo de más?'.",
        "parameters": {"type": "object", "properties": {
            **_PERIODO_PROPS,
            "umbral_pct": {"type": "number", "description": "Variación mínima en % para listar un producto. Por defecto 5."},
            "limit": {"type": "integer", "description": "Máximo de productos por lista (1-50, por defecto 20)."},
        }},
    }},
    {"type": "function", "function": {
        "name": "estado_operativo",
        "description": "Estado del sistema: albaranes pendientes de revisar (con referencia y motivo), fotos en cola o fallidas y los 5 últimos albaranes registrados de cualquier proveedor. Para '¿tengo algo pendiente?', '¿queda alguna foto por procesar?'. NO sirve para buscar el último albarán de un proveedor concreto: para eso usa albaranes con proveedor y limit 1.",
        "parameters": {"type": "object", "properties": {}},
    }},
]

_HANDLERS: dict[str, Callable[[dict, ToolContext], Awaitable[dict]]] = {
    "buscar_producto": buscar_producto,
    "buscar_proveedor": buscar_proveedor,
    "compras_producto": compras_producto,
    "albaranes": albaranes,
    "gasto_periodo": gasto_periodo,
    "gasto_por_proveedor": gasto_por_proveedor,
    "gasto_por_producto": gasto_por_producto,
    "variacion_precios": variacion_precios,
    "estado_operativo": estado_operativo,
}

NOMBRES = frozenset(_HANDLERS)


def _recortar_contenido(payload: dict) -> dict:
    """Si un resultado es demasiado largo para el modelo, se acortan las listas
    y se avisa, en vez de reventar el contexto."""
    texto = json.dumps(payload, ensure_ascii=False, default=str)
    if len(texto) <= _MAX_CONTENIDO:
        return payload
    recortado = dict(payload)
    for clave in ("datos",):
        valor = recortado.get(clave)
        if isinstance(valor, list) and len(valor) > 5:
            recortado[clave] = valor[: max(5, len(valor) // 2)]
        elif isinstance(valor, dict):
            for k, v in list(valor.items()):
                if isinstance(v, list) and len(v) > 5:
                    valor[k] = v[: max(5, len(v) // 2)]
    recortado["truncado"] = True
    if len(json.dumps(recortado, ensure_ascii=False, default=str)) > _MAX_CONTENIDO:
        return _recortar_contenido(recortado)
    return recortado


async def ejecutar(nombre: str, args: Any, ctx: ToolContext) -> dict:
    """Ejecuta una herramienta por nombre. Nunca lanza: devuelve `{"error"}`."""
    handler = _HANDLERS.get(str(nombre))
    if handler is None:
        return {"error": f"herramienta desconocida: {str(nombre)[:40]}"}
    if not isinstance(args, dict):
        return {"error": "los argumentos deben ser un objeto"}
    try:
        resultado = await asyncio.wait_for(handler(args, ctx), timeout=20)
    except ToolError as exc:
        return {"error": str(exc)}
    except asyncio.TimeoutError:
        return {"error": "la consulta tardó demasiado; prueba con un periodo más corto"}
    except Exception:
        logger.exception("[tools] Error ejecutando %s", nombre)
        return {"error": "no se pudo ejecutar la consulta"}
    return _recortar_contenido(_sanear(resultado))


def resumen_semana(hoy: date) -> tuple[date, date]:
    """Lunes y domingo de la semana anterior completa a `hoy`."""
    lunes_actual = hoy - timedelta(days=hoy.weekday())
    return lunes_actual - timedelta(days=7), lunes_actual - timedelta(days=1)
