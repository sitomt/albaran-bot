"""
Entrada manual de albaranes vía flujo conversacional de Telegram (comando /manual).

Para albaranes manuscritos ilegibles, documentos dañados o casos donde el OCR falla.
Máquina de estados con timeout de 15 min. Solo inserta al confirmar con OK.

Estados (campo `step` del flujo):
  proveedor → [nuevo_nif → nuevo_pago] → cabecera → [fecha] → productos
            → total → forma_pago → foto → confirmacion
(equivale a los pasos 1-7 del enunciado; los sub-estados cubren el alta de proveedor
nuevo y la petición de fecha por separado).
"""
from __future__ import annotations

import logging
import re
import uuid
import hashlib
from datetime import datetime, timedelta

from . import supabase_client as db
from .albaran_processor import _normalizar_numero_albaran, _parsear_numero
from .config import settings
from .intake_service import _validate_image
from .spanish_tax_id import is_valid_spanish_tax_id, normalize_tax_id

logger = logging.getLogger(__name__)

# Estado por chat_id. Estructura del flujo (ver docstring del módulo).
_manual_flows: dict[int, dict] = {}
_TIMEOUT = timedelta(minutes=15)

_MESES = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10,
    "noviembre": 11, "diciembre": 12,
}


# ── Utilidades ────────────────────────────────────────────────────────────────

def _num(v: str) -> float | None:
    """Parsea un número tecleado por el usuario (formato es-ES, miles + decimal)."""
    return _parsear_numero(v)


def _fmt_importe(valor: float) -> str:
    return f"{valor:,.2f}€".replace(",", "X").replace(".", ",").replace("X", ".")


def _parsear_fecha(texto: str) -> str | None:
    """Devuelve fecha ISO (YYYY-MM-DD) desde formatos flexibles, o None."""
    t = texto.strip()
    # Numérica: dd/mm/yyyy, dd-mm-yyyy, dd.mm.yyyy, con año de 2 o 4 dígitos
    m = re.search(r'(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})', t)
    if m:
        d, mes, a = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if a < 100:
            a += 2000
        try:
            return datetime(a, mes, d).strftime("%Y-%m-%d")
        except ValueError:
            return None
    # Textual: "4 mayo 2026", "4 de mayo de 2026"
    m = re.search(r'(\d{1,2})\s+(?:de\s+)?([a-záéíóú]+)\s+(?:de\s+)?(\d{4})', t.lower())
    if m and m.group(2) in _MESES:
        try:
            return datetime(int(m.group(3)), _MESES[m.group(2)], int(m.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            return None
    return None


def _parsear_cabecera(texto: str) -> tuple[str | None, str | None]:
    """
    Parsea 'número y fecha' de forma flexible. Devuelve (numero|None, fecha_iso|None).
      '3950 / 04-05-2026'      → ('3950', '2026-05-04')
      '3950, 4 mayo 2026'      → ('3950', '2026-05-04')
      '04/05/2026'             → (None, '2026-05-04')
      '3950'                   → ('3950', None)
    """
    fecha = _parsear_fecha(texto)
    resto = texto
    if fecha:
        # Eliminar la parte de fecha del texto para quedarnos con el número
        resto = re.sub(r'\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}', '', resto)
        resto = re.sub(r'\d{1,2}\s+(?:de\s+)?[a-záéíóú]+\s+(?:de\s+)?\d{4}', '', resto, flags=re.IGNORECASE)
    resto = resto.replace("/", " ").replace(",", " ").strip()
    numero = resto.split()[0] if resto.split() else None
    return (numero or None), fecha


_PATRON_PRODUCTO = re.compile(
    r'^(?P<nombre>.*?)[,\s]+(?P<cant>\d+(?:[.,]\d+)?)[,\s]+(?P<precio>\d+(?:[.,]\d+)?)\s*$'
)


def _parsear_producto(texto: str) -> tuple[str, float, float] | None:
    """
    'Tomate entero, 12, 1.81' → ('Tomate entero', 12.0, 1.81). None si no encaja.

    Ancla los DOS últimos números (cantidad y precio) al final, tolerando decimal con
    coma o punto. Así 'Aceite Oliva, 2, 46,75' no se rompe por la coma decimal y un
    nombre con comas/números ('Vino 2020, 12, 5,50') se parsea bien.
    """
    m = _PATRON_PRODUCTO.match(texto.strip())
    if not m:
        return None
    nombre = m.group("nombre").strip().rstrip(",").strip()
    cantidad = _num(m.group("cant"))
    precio = _num(m.group("precio"))
    if not nombre or cantidad is None or precio is None or cantidad <= 0 or precio < 0:
        return None
    return nombre, cantidad, precio


def _parsear_producto_detallado(texto: str) -> dict | None:
    """Nombre | cantidad | tarifa | descuento | neto | importe, todo observado."""
    partes = [parte.strip() for parte in texto.split("|")]
    if len(partes) != 6 or not partes[0]:
        return None
    cantidad = _num(partes[1])
    tarifa = _num(partes[2])
    descuento = _num(partes[3].rstrip("% "))
    neto = _num(partes[4])
    importe = _num(partes[5])
    if (
        cantidad is None or cantidad <= 0 or tarifa is None or tarifa < 0
        or descuento is None or not 0 <= descuento < 100
        or neto is None or neto < 0 or importe is None or importe < 0
    ):
        return None
    neto_esperado = tarifa * (1 - descuento / 100)
    if abs(neto - neto_esperado) > 0.02 or min(
        abs(cantidad * neto - importe), abs(cantidad * neto_esperado - importe)
    ) > 0.03:
        return None
    return {
        "nombre": partes[0], "cantidad": cantidad, "precio": importe / cantidad,
        "precio_neto_observado": neto,
        "precio_tarifa": tarifa, "descuento_pct": descuento, "importe": importe,
        "entrada_detallada": True,
    }


def _total_lineas(flow: dict) -> float:
    return round(sum(
        l.get("importe") if l.get("importe") is not None else l["cantidad"] * l["precio"]
        for l in flow["lineas"]
    ), 2)


def _parsear_totales(texto: str, suma_lineas: float) -> tuple[float, float, float] | None:
    """Interpreta OK, TOTAL, IVA x o BASE / IVA / TOTAL y valida el cuadre."""
    raw = texto.strip()
    if raw.casefold() == "ok":
        return suma_lineas, 0.0, suma_lineas

    iva_match = re.fullmatch(r"iva\s*[:=]?\s*(.+?)\s*(%?)", raw, flags=re.IGNORECASE)
    if iva_match:
        iva = _num(iva_match.group(1))
        if iva is None or iva < 0:
            return None
        # «IVA 10%» es un tipo, no un importe: se aplica sobre la base. Es lo
        # que sale de los botones, y lo que la mayoría diría mirando el papel.
        if iva_match.group(2):
            iva = suma_lineas * iva / 100
        return suma_lineas, round(iva, 2), round(suma_lineas + iva, 2)

    partes = [parte.strip() for parte in raw.split("/")]
    if len(partes) == 3:
        valores = [_num(re.sub(r"^(?:base|iva|total)\s*[:=]?\s*", "", p, flags=re.IGNORECASE))
                   for p in partes]
        if any(v is None or v < 0 for v in valores):
            return None
        base, iva, total = (round(float(v), 2) for v in valores)
        if abs(base - suma_lineas) > 0.03 or abs(base + iva - total) > 0.03:
            return None
        return base, iva, total

    total = _num(raw)
    if total is None or total <= 0 or total + 0.03 < suma_lineas:
        return None
    return suma_lineas, round(total - suma_lineas, 2), round(total, 2)


# ── Gestión de estado / ciclo de vida ──────────────────────────────────────────

def flujo_activo(chat_id: int) -> bool:
    """True si hay un flujo manual en curso y no ha expirado. Limpia si expiró."""
    flow = _manual_flows.get(chat_id)
    if not flow:
        return False
    if datetime.now() - flow["timestamp"] > _TIMEOUT:
        del _manual_flows[chat_id]
        return False
    return True


def _expirado(chat_id: int) -> bool:
    flow = _manual_flows.get(chat_id)
    return bool(flow) and (datetime.now() - flow["timestamp"] > _TIMEOUT)


# Cada paso sabe cuál es el anterior. «← Atrás» no borra nada: los productos
# escritos se conservan al volver a la cabecera, y el cuadre al volver a los
# productos.
_PASO_ANTERIOR = {
    "cabecera": "proveedor", "fecha": "cabecera", "productos": "cabecera",
    "total": "productos", "forma_pago": "total", "foto": "total", "confirmacion": "total",
}


def retroceder(chat_id: int) -> str:
    """Vuelve al paso anterior conservando lo escrito."""
    flow = _manual_flows.get(chat_id)
    if not flow:
        return "No hay ninguna entrada manual en curso."
    flow["timestamp"] = datetime.now()
    anterior = _PASO_ANTERIOR.get(flow["step"])
    if anterior is None:
        return "Ya estás al principio. Escribe /cancelar si quieres dejarlo."
    flow["step"] = anterior
    if anterior == "proveedor":
        return "¿De qué proveedor es? Escribe el número de la lista o el nombre."
    if anterior == "cabecera":
        return _pedir_cabecera(flow["proveedor_nombre"] or "el proveedor")
    if anterior == "productos":
        flow["base_manual"] = flow["iva_manual"] = flow["total_manual"] = None
        return _pedir_productos()
    if anterior == "total":
        return _pedir_totales(flow)
    return "Vale."


def teclado(chat_id: int) -> list[list[tuple[str, str]]]:
    """Botones para el paso actual, como (texto, acción). La acción se traduce
    al mismo texto que ya entiende el flujo: no hay dos caminos que mantener."""
    flow = _manual_flows.get(chat_id)
    if not flow:
        return []
    step = flow["step"]
    if step == "productos":
        return [[("← Cambiar la cabecera", "cabecera")], [("✖️ Cancelar", "cancelar")]]
    if step == "total":
        return [
            [("Sin IVA", "ok"), ("IVA 10 %", "iva10"), ("IVA 21 %", "iva21")],
            [("← Atrás", "atras"), ("✖️ Cancelar", "cancelar")],
        ]
    if step in {"forma_pago", "foto"}:
        return [[("No", "no")], [("← Atrás", "atras"), ("✖️ Cancelar", "cancelar")]]
    if step == "confirmacion":
        return [[("✅ Guardar", "ok")], [("← Atrás", "atras"), ("✖️ Cancelar", "cancelar")]]
    return [[("✖️ Cancelar", "cancelar")]]


_TEXTO_DE_ACCION = {
    "cabecera": "CABECERA", "ok": "OK", "iva10": "IVA 10%", "iva21": "IVA 21%", "no": "NO",
}


async def manejar_accion(chat_id: int, accion: str) -> str:
    """Un botón del flujo manual equivale a escribir el texto correspondiente."""
    if accion == "cancelar":
        return cancelar(chat_id)
    if accion == "atras":
        return retroceder(chat_id)
    texto = _TEXTO_DE_ACCION.get(accion)
    if texto is None:
        return "No entiendo ese botón."
    return await manejar_texto(chat_id, texto)


def cancelar(chat_id: int) -> str:
    _manual_flows.pop(chat_id, None)
    return "Entrada manual cancelada. No se ha guardado nada."


# ── Inicio del flujo (paso 1) ──────────────────────────────────────────────────

async def iniciar(chat_id: int, user_id: int | None = None) -> str:
    proveedores = await db.listar_todos_proveedores()
    flow = {
        "step": "proveedor",
        "proveedor_id": None,
        "proveedor_nombre": None,
        "numero_albaran": None,
        "fecha": None,
        "lineas": [],
        "forma_pago": None,
        "base_manual": None,
        "iva_manual": None,
        "total_manual": None,
        "imagen_url": None,
        "timestamp": datetime.now(),
        "_proveedores": proveedores,
        "_nuevo": None,
        "_chat_id": chat_id,
        "_user_id": user_id or chat_id,
        "_imagen_bytes": None,
        "_existing_evidence": False,
        "_durable_ingestion_id": None,
    }
    _manual_flows[chat_id] = flow

    if proveedores:
        listado = "\n".join(f"{i}. {p['nombre']}" for i, p in enumerate(proveedores, 1))
        cuerpo = f"Proveedores registrados:\n{listado}\n\nEscribe el número o el nombre si es uno nuevo."
    else:
        cuerpo = "No hay proveedores registrados todavía. Escribe el nombre del proveedor."
    nota_foto = (
        "📎 Usaré la foto que ya está guardada como archivo del albarán.\n\n"
        if flow["_imagen_bytes"] or flow["_existing_evidence"] else ""
    )
    return (
        "Vamos a registrar un albarán manualmente.\n"
        "(escribe /cancelar en cualquier momento para abortar)\n\n"
        f"{nota_foto}¿De qué proveedor es?\n\n{cuerpo}"
    )


async def _cabecera_ya_leida(flow: dict, ingestion: dict) -> str | None:
    """Rellena la cabecera con lo que el OCR sí supo leer, y devuelve el resumen.

    El caso que motiva esto: un albarán manuscrito en el que el membrete, el
    número y la fecha salen impresos y se leen perfectamente, pero las líneas van
    a mano y no hay quien las entienda. Hasta ahora «Introducir a mano» tiraba
    también lo bueno y volvía a preguntar el proveedor teniéndolo en pantalla.

    Devuelve None si no hay nada aprovechable, para caer al cuestionario normal.
    """
    from .ingestion_service import load_candidate

    # Si el OCR se cayó del todo no hay candidato que reutilizar: se comprueba
    # antes de ir a la base de datos, que es lo caro.
    if not (ingestion.get("metadata") or {}).get("candidate_artifact_id"):
        return None
    try:
        candidate, _ = await load_candidate(ingestion["id"])
    except Exception:
        return None
    header = (candidate or {}).get("header") or {}
    nombre = (header.get("proveedor_nombre") or "").strip()
    if not nombre:
        return None

    nif = header.get("proveedor_nif")
    conocido = next(
        (p for p in flow["_proveedores"] if p["nombre"].strip().casefold() == nombre.casefold()),
        None,
    )
    if conocido:
        flow["proveedor_id"] = conocido["id"]
        flow["proveedor_nombre"] = conocido["nombre"]
        flow["forma_pago"] = conocido.get("forma_pago_habitual") or None
    else:
        # Alta de proveedor nuevo sin preguntar: el NIF ya viene validado por
        # dígito de control desde la extracción, y la forma de pago se pregunta
        # igualmente más adelante en el flujo.
        flow["_nuevo"] = {"nombre": nombre, "nif": nif, "forma_pago": None}
        flow["proveedor_id"] = None
        flow["proveedor_nombre"] = nombre

    flow["numero_albaran"] = header.get("numero_albaran") or None
    flow["fecha"] = header.get("fecha") or None

    tengo = [f"Proveedor: {flow['proveedor_nombre']}"]
    if not conocido:
        tengo[0] += " (nuevo)"
    if flow["numero_albaran"]:
        tengo.append(f"Nº albarán: {flow['numero_albaran']}")
    tengo.append(f"Fecha: {flow['fecha']}" if flow["fecha"] else "Fecha: falta")

    resumen = "Esto ya lo tengo leído de la foto:\n" + "\n".join(f"• {t}" for t in tengo)
    resumen += "\n\n(si algo no cuadra, escribe CABECERA y lo cambiamos)\n\n"

    if not flow["fecha"]:
        flow["step"] = "fecha"
        return resumen + "¿Qué fecha pone el albarán? (04-05-2026, o «hoy»)"
    flow["step"] = "productos"
    return resumen + _pedir_productos()


async def iniciar_desde_ingestion(chat_id: int, user_id: int, ingestion_id: str) -> str:
    """Reutiliza el original durable de un OCR fallido sin volver a subirlo."""
    ingestion = await db.obtener_ingestion(ingestion_id)
    if not ingestion or ingestion.get("status") not in {
        "failed", "rejected", "extracted", "needs_review"
    }:
        raise ValueError("Ese documento no está disponible para entrada manual")
    text = await iniciar(chat_id, user_id)
    flow = _manual_flows[chat_id]
    flow["_durable_ingestion_id"] = ingestion_id
    flow["_source_status"] = ingestion.get("status")
    flow["_existing_evidence"] = bool(
        ingestion.get("storage_bucket") and ingestion.get("storage_path")
    )
    aprovechado = await _cabecera_ya_leida(flow, ingestion)
    if aprovechado:
        text = aprovechado
    if flow["_existing_evidence"]:
        text = "📎 Usaré la foto que ya está guardada como archivo del albarán.\n\n" + text
    return text


# ── Manejador principal de texto ────────────────────────────────────────────────

async def manejar_texto(chat_id: int, texto: str) -> str:
    """Procesa un mensaje de texto dentro del flujo manual. Devuelve la respuesta del bot."""
    if _expirado(chat_id):
        _manual_flows.pop(chat_id, None)
        return "Entrada manual cancelada por inactividad."

    flow = _manual_flows.get(chat_id)
    if not flow:
        return "No hay ninguna entrada manual en curso. Empieza con /manual."

    flow["timestamp"] = datetime.now()
    texto = texto.strip()
    step = flow["step"]

    if step == "proveedor":
        return await _step_proveedor(flow, texto)
    if step == "nuevo_nif":
        return _step_nuevo_nif(flow, texto)
    if step == "nuevo_pago":
        return await _step_nuevo_pago(chat_id, flow, texto)
    if step == "cabecera":
        return _step_cabecera(flow, texto)
    if step == "fecha":
        return _step_fecha(flow, texto)
    if step == "productos":
        return _step_productos(flow, texto)
    if step == "total":
        return _step_total(flow, texto)
    if step == "forma_pago":
        return _step_forma_pago(flow, texto)
    if step == "foto":
        return _step_foto_texto(flow, texto)
    if step == "confirmacion":
        return await _step_confirmacion(chat_id, flow, texto)
    return "Estado desconocido. Usa /cancelar y vuelve a empezar con /manual."


# ── Paso 2: proveedor ───────────────────────────────────────────────────────────

async def _step_proveedor(flow: dict, texto: str) -> str:
    proveedores = flow["_proveedores"]
    # ¿Eligió un número de la lista?
    if texto.isdigit():
        idx = int(texto)
        if 1 <= idx <= len(proveedores):
            p = proveedores[idx - 1]
            flow["proveedor_id"] = p["id"]
            flow["proveedor_nombre"] = p["nombre"]
            flow["forma_pago"] = p.get("forma_pago_habitual") or None
            flow["step"] = "cabecera"
            return _pedir_cabecera(p["nombre"])
        return f"No hay proveedor con el número {idx}. Elige uno de la lista o escribe un nombre nuevo."

    # Nombre escrito: ¿coincide con uno existente (case-insensitive)?
    existente = next((p for p in proveedores if p["nombre"].strip().lower() == texto.lower()), None)
    if existente:
        flow["proveedor_id"] = existente["id"]
        flow["proveedor_nombre"] = existente["nombre"]
        flow["forma_pago"] = existente.get("forma_pago_habitual") or None
        flow["step"] = "cabecera"
        return _pedir_cabecera(existente["nombre"])

    # Proveedor nuevo
    flow["_nuevo"] = {"nombre": texto, "nif": None, "forma_pago": None}
    flow["step"] = "nuevo_nif"
    return f"Proveedor nuevo: «{texto}».\n¿Cuál es su NIF? (escribe NO si no lo tienes)"


def _step_nuevo_nif(flow: dict, texto: str) -> str:
    if texto.lower() not in ("no", "n"):
        nif = texto.strip()
        normalized = normalize_tax_id(nif)
        if normalized in settings.customer_nifs_set:
            return "Ese NIF pertenece al restaurante, no al proveedor. Escribe el NIF del proveedor o NO."
        if not is_valid_spanish_tax_id(nif):
            return "Ese NIF/CIF no supera el dígito de control. Revísalo o escribe NO."
        flow["_nuevo"]["nif"] = nif
    flow["step"] = "nuevo_pago"
    return "¿Forma de pago habitual? (ej: 15 días, 30 días, contado)"


async def _step_nuevo_pago(chat_id: int, flow: dict, texto: str) -> str:
    if texto.lower() not in ("no", "n", ""):
        flow["_nuevo"]["forma_pago"] = texto.strip()
    nuevo = flow["_nuevo"]
    # El proveedor no se crea todavía: se publicará dentro de la misma transacción
    # que el albarán para no dejar catálogos huérfanos al cancelar o fallar.
    flow["proveedor_id"] = None
    flow["proveedor_nombre"] = nuevo["nombre"]
    flow["forma_pago"] = nuevo["forma_pago"]  # se podrá sobrescribir después
    flow["step"] = "cabecera"
    return f"Proveedor nuevo «{nuevo['nombre']}».\n\n" + _pedir_cabecera(nuevo["nombre"])


# ── Paso 3: cabecera (número + fecha) ───────────────────────────────────────────

def _pedir_cabecera(proveedor_nombre: str) -> str:
    return (
        f"Proveedor: {proveedor_nombre}.\n\n"
        "¿Número de albarán y fecha?\n"
        "Escríbelos así: 3950 / 04-05-2026\n"
        "(o solo la fecha si no hay número)"
    )


def _step_cabecera(flow: dict, texto: str) -> str:
    numero, fecha = _parsear_cabecera(texto)
    flow["numero_albaran"] = numero
    if fecha:
        flow["fecha"] = fecha
        flow["step"] = "productos"
        return _pedir_productos()
    flow["step"] = "fecha"
    return "No he reconocido la fecha. Escríbela así: 04-05-2026 (o «4 mayo 2026»)."


def _step_fecha(flow: dict, texto: str) -> str:
    if texto.strip().casefold() in {"hoy", "es de hoy"}:
        flow["fecha"] = datetime.now().date().isoformat()
        flow["step"] = "productos"
        return _pedir_productos()
    fecha = _parsear_fecha(texto)
    if not fecha:
        return "Sigo sin entender la fecha. Prueba con 04-05-2026 o «4 de mayo de 2026»."
    flow["fecha"] = fecha
    flow["step"] = "productos"
    return _pedir_productos()


# ── Paso 4: productos en bucle ──────────────────────────────────────────────────

def _pedir_productos() -> str:
    return (
        "Ahora los productos. Mándalos todos en un mismo mensaje, uno por línea, "
        "con nombre, cantidad y precio:\n\n"
        "Pollos 15,4 2,75\n"
        "Pechugas 3,2 5,70\n"
        "FIN\n\n"
        "Si no puedes leer los productos: SIN DETALLE 133,67 (el total del albarán).\n"
        "Más opciones: /corregir borra el último · CABECERA vuelve atrás · "
        "nombre | cantidad | tarifa | descuento | neto | importe si el papel trae todas las columnas."
    )


# Escapatoria para el albarán realmente ilegible. Guardar solo proveedor, fecha y
# total conserva el control de gasto, que es para lo que sirve el 90% de estos
# documentos; el detalle por producto se pierde, pero la alternativa real no es
# tener el detalle: es que la persona se harte y no registre el albarán.
_SIN_DETALLE = re.compile(
    r"^(?:sin\s*detalle|solo\s*(?:el\s*)?total)\s*[:=]?\s*(?P<total>.*)$", re.IGNORECASE
)
LINEA_SIN_DETALLAR = "Productos sin detallar"


def _step_sin_detalle(flow: dict, importe: float) -> str:
    flow["lineas"] = [{
        "nombre": LINEA_SIN_DETALLAR, "cantidad": 1.0, "precio": importe,
        "importe": importe, "entrada_detallada": False, "sin_detallar": True,
    }]
    flow["step"] = "total"
    return (
        f"Guardado como una sola línea de {_fmt_importe(importe)} «{LINEA_SIN_DETALLAR}».\n"
        "Este albarán contará para el gasto por proveedor y por fecha, pero no para "
        "las consultas por producto.\n\n"
        "¿Lleva IVA?\n"
        "• OK — ese importe es el total y no hay IVA.\n"
        "• IVA 13,37 — se añade a lo anterior.\n"
        "• 147,04 — total final; la diferencia se tratará como IVA."
    )


def _leer_lineas_de_productos(texto: str) -> tuple[list[dict], list[str]]:
    """Interpreta un mensaje con VARIOS productos, uno por línea.

    Teclear un producto por mensaje son tantos viajes de ida y vuelta como
    productos tenga el albarán. Aceptando el bloque entero, un albarán de diez
    líneas pasa de diez mensajes a uno, y quien lo escribe puede copiarlo o
    dictarlo del tirón mirando el papel una sola vez.

    Devuelve (líneas entendidas, textos no entendidos) para poder preguntar solo
    por lo que ha fallado en vez de rechazar el mensaje entero.
    """
    reconocidas: list[dict] = []
    rechazadas: list[str] = []
    for cruda in texto.splitlines():
        renglon = cruda.strip()
        if not renglon or renglon.casefold() in {"fin", "ok"}:
            continue
        detallada = _parsear_producto_detallado(renglon) if "|" in renglon else None
        simple = _parsear_producto(renglon) if detallada is None and "|" not in renglon else None
        if detallada is not None:
            reconocidas.append(detallada)
        elif simple is not None:
            nombre, cantidad, precio = simple
            reconocidas.append({
                "nombre": nombre, "cantidad": cantidad, "precio": precio,
                "importe": round(cantidad * precio, 2), "entrada_detallada": False,
            })
        else:
            rechazadas.append(renglon)
    return reconocidas, rechazadas


def _pedir_totales(flow: dict) -> str:
    total = _total_lineas(flow)
    return (
        f"Base calculada de las líneas: {_fmt_importe(total)}\n\n"
        "Escribe una de estas opciones:\n"
        "• OK — no hay IVA y el total coincide.\n"
        "• IVA 3,78 — añade ese IVA a la base.\n"
        "• 98,43 — total final; la diferencia se tratará como IVA.\n"
        "• 94,65 / 3,78 / 98,43 — BASE / IVA / TOTAL.\n\n"
        "Si falta un porte, envase u otro cargo, escribe ATRÁS y añádelo como producto."
    )


def _step_productos(flow: dict, texto: str) -> str:
    plano = texto.strip()
    if plano.casefold() in {"cabecera", "atrás", "atras"}:
        # Se ha colado un dato de la cabecera que venía del OCR: se puede volver
        # sin perder los productos ya escritos.
        flow["step"] = "cabecera"
        return _pedir_cabecera(flow["proveedor_nombre"] or "el proveedor")

    sin_detalle = _SIN_DETALLE.match(plano)
    if sin_detalle:
        importe = _num(sin_detalle.group("total"))
        if importe is None or importe <= 0:
            return "Necesito el importe total del albarán. Por ejemplo: SIN DETALLE 133,67"
        return _step_sin_detalle(flow, importe)

    termina = any(
        renglon.strip().casefold() == "fin" for renglon in texto.splitlines()
    )
    reconocidas, rechazadas = _leer_lineas_de_productos(texto)
    flow["lineas"].extend(reconocidas)

    if not reconocidas and not termina:
        return (
            "No he entendido ninguna línea. Cada producto va en su renglón, así:\n"
            "Tomate entero 12 1,81\n"
            "o con todas las columnas: nombre | cantidad | tarifa | descuento | neto | importe"
        )

    # Lo entendido se queda; solo se vuelve a preguntar por lo que falló. Rechazar
    # el mensaje entero por un renglón obligaría a reescribir los buenos.
    aviso = ""
    if rechazadas:
        listado = "\n".join(f"   {renglon}" for renglon in rechazadas[:5])
        aviso = (
            f"\n\n⚠️ Esto no lo he entendido y NO se ha guardado:\n{listado}\n"
            "Vuelve a escribirlo como: nombre cantidad precio"
        )

    if termina and not rechazadas:
        if not flow["lineas"]:
            return "No has añadido ningún producto todavía. Añade al menos uno o escribe /cancelar."
        flow["step"] = "total"
        return _resumen_de_lineas(flow, reconocidas) + "\n\n" + _pedir_totales(flow)

    return (
        _resumen_de_lineas(flow, reconocidas) + aviso
        + "\n\nAñade más, o FIN para terminar."
    )


def _resumen_de_lineas(flow: dict, nuevas: list[dict]) -> str:
    """Confirma lo aceptado con su importe, para poder cotejarlo con el papel."""
    if not nuevas:
        return "No he añadido ninguna línea nueva."
    detalle = "\n".join(
        f"✓ {l['nombre']} × {_cant(l['cantidad'])} a {_fmt_importe(l['precio'])}"
        f" = {_fmt_importe(l['importe'])}"
        for l in nuevas
    )
    if len(flow["lineas"]) == len(nuevas):
        return detalle
    return f"{detalle}\n\nLlevas {len(flow['lineas'])} productos, {_fmt_importe(_total_lineas(flow))}."


def corregir_ultimo(chat_id: int) -> str:
    """/corregir — elimina la última línea añadida en el paso de productos."""
    flow = _manual_flows.get(chat_id)
    if not flow:
        return "No hay ninguna entrada manual en curso."
    flow["timestamp"] = datetime.now()
    if flow["step"] != "productos":
        return "/corregir solo sirve mientras añades productos."
    if not flow["lineas"]:
        return "No hay productos que borrar todavía."
    eliminado = flow["lineas"].pop()
    return f"Eliminado: {eliminado['nombre']}. Vuelve a escribir el producto correcto, o FIN."


def _cant(valor: float) -> str:
    texto = f"{valor:.3f}".rstrip("0").rstrip(".")
    return texto.replace(".", ",")


# ── Paso 5: total y forma de pago ───────────────────────────────────────────────

def _step_total(flow: dict, texto: str) -> str:
    if texto.casefold() in {"atrás", "atras", "productos"}:
        flow["step"] = "productos"
        return "Vuelve a añadir el cargo como una línea (por ejemplo: Portes, 1, 4,50). Escribe FIN al terminar."

    suma_lineas = _total_lineas(flow)
    totales = _parsear_totales(texto, suma_lineas)
    if totales is None:
        return (
            "Los importes no cuadran. La BASE debe coincidir con las líneas y BASE + IVA = TOTAL.\n"
            f"Base de líneas: {_fmt_importe(suma_lineas)}.\n"
            "Usa OK, IVA 3,78, un total final, o BASE / IVA / TOTAL."
        )
    base, iva, total = totales
    flow["base_manual"] = base
    flow["iva_manual"] = iva
    flow["total_manual"] = total
    cuadre = f"Cuadre: {_fmt_importe(base)} + IVA {_fmt_importe(iva)} = {_fmt_importe(total)}.\n\n"
    return cuadre + _pedir_forma_pago(flow)


def _pedir_forma_pago(flow: dict) -> str:
    """Si ya sabemos cómo paga ese proveedor, se da por buena y no se pregunta.

    Es un dato que casi nunca cambia de un albarán al siguiente, y sigue estando
    a la vista en el resumen final por si hay que corregirlo.
    """
    if flow.get("forma_pago"):
        flow["step"] = "foto" if not (
            flow.get("_imagen_bytes") or flow.get("_existing_evidence")
        ) else "confirmacion"
        cabecera = f"Forma de pago: {flow['forma_pago']} (la habitual de este proveedor).\n\n"
        if flow["step"] == "confirmacion":
            return cabecera + _resumen(flow)
        return cabecera + (
            "¿Quieres añadir una foto del albarán para archivo?\n"
            "Mándala ahora o escribe NO."
        )
    flow["step"] = "forma_pago"
    return (
        "¿Forma de pago? (ej: 15 días, 30 días, contado)\nO escribe NO si no aplica."
    )


def _step_forma_pago(flow: dict, texto: str) -> str:
    if texto.lower() not in ("no", "n"):
        flow["forma_pago"] = texto.strip()
    # Si ya tenemos la foto (venía de un OCR fallido), saltamos el paso de foto.
    if flow.get("_imagen_bytes") or flow.get("_existing_evidence"):
        flow["step"] = "confirmacion"
        return _resumen(flow)
    flow["step"] = "foto"
    return (
        "¿Quieres añadir una foto del albarán para archivo?\n"
        "Mándala ahora o escribe NO."
    )


# ── Paso 6: foto opcional ───────────────────────────────────────────────────────

def _step_foto_texto(flow: dict, texto: str) -> str:
    if texto.lower() in ("no", "n"):
        flow["step"] = "confirmacion"
        return _resumen(flow)
    return "Manda la foto del albarán, o escribe NO para continuar sin foto."


async def manejar_foto(chat_id: int, imagen_bytes: bytes) -> str | None:
    """Procesa una foto recibida durante el flujo (paso 6). None si no aplica."""
    if _expirado(chat_id):
        _manual_flows.pop(chat_id, None)
        return "Entrada manual cancelada por inactividad."
    flow = _manual_flows.get(chat_id)
    if not flow or flow["step"] != "foto":
        return None
    flow["timestamp"] = datetime.now()
    try:
        _validate_image(imagen_bytes)
        flow["_imagen_bytes"] = imagen_bytes
        msg = "Foto preparada; se guardará al confirmar.\n\n"
    except Exception as e:
        logger.warning("No se pudo subir la foto del albarán manual: %s", e)
        msg = "No pude guardar la foto, pero seguimos sin ella.\n\n"
    flow["step"] = "confirmacion"
    return msg + _resumen(flow)


# ── Paso 7: confirmación e inserción ────────────────────────────────────────────

def _resumen(flow: dict) -> str:
    base = flow["base_manual"] if flow["base_manual"] is not None else _total_lineas(flow)
    iva = flow["iva_manual"] if flow["iva_manual"] is not None else 0.0
    total = flow["total_manual"] if flow["total_manual"] is not None else base + iva
    cabecera = [flow["proveedor_nombre"]]
    if flow["numero_albaran"]:
        cabecera.append(f"Nº {flow['numero_albaran']}")
    cabecera.append(flow["fecha"])
    if flow["forma_pago"]:
        cabecera.append(flow["forma_pago"])
    lineas = [
        "Resumen del albarán:",
        " | ".join(cabecera),
        f"{len(flow['lineas'])} producto" + ("s" if len(flow["lineas"]) != 1 else ""),
        f"Base: {_fmt_importe(base)} + IVA: {_fmt_importe(iva)} = Total: {_fmt_importe(total)}",
        "",
        "Líneas:",
    ]
    for l in flow["lineas"]:
        if l.get("entrada_detallada"):
            lineas.append(
                f" · {l['nombre']} × {_cant(l['cantidad'])} | tarifa {_fmt_importe(l['precio_tarifa'])} "
                f"− {_cant(l['descuento_pct'])}% → neto {_fmt_importe(l['precio_neto_observado'])} "
                f"= {_fmt_importe(l['importe'])}"
            )
        else:
            lineas.append(f" · {l['nombre']} × {_cant(l['cantidad'])} a {_fmt_importe(l['precio'])}")
    if flow.get("imagen_url") or flow.get("_imagen_bytes") or flow.get("_existing_evidence"):
        lineas.append("📎 Con foto adjunta.")
    lineas.append("")
    lineas.append("Escribe OK para guardar o /cancelar para abortar.")
    return "\n".join(lineas)


async def _step_confirmacion(chat_id: int, flow: dict, texto: str) -> str:
    if texto.lower() == "nuevo":
        flow["_duplicate_override"] = True
    elif texto.lower() != "ok":
        return "Escribe OK para guardar el albarán o /cancelar para abortar."
    try:
        resultado = await _insertar(flow)
    except Exception as e:
        logger.error("Error insertando albarán manual: %s", e, exc_info=True)
        flow["timestamp"] = datetime.now()
        return (
            "No se ha guardado el albarán. Tus datos siguen disponibles durante "
            "15 minutos: escribe OK para reintentar o /cancelar."
        )

    if resultado.get("probable_duplicate"):
        duplicate = resultado["dup"]
        return (
            "Posible duplicado: ya existe un albarán del mismo proveedor, fecha y total "
            f"(Nº {duplicate.get('numero_albaran') or 'sin número'}).\n"
            "Si es otra entrega legítima escribe NUEVO; si no, usa /cancelar."
        )

    _manual_flows.pop(chat_id, None)
    if resultado.get("duplicado"):
        dup = resultado["dup"]
        fecha = (dup.get("creado_en") or "")[:10]
        return (
            "Este albarán ya estaba registrado (mismo proveedor, fecha y total).\n"
            f"No se ha duplicado. Original: Nº {dup.get('numero_albaran') or 'sin número'}"
            f"{f', registrado el {fecha}' if fecha else ''}."
        )
    total = resultado["total"]
    return (
        f"✓ Albarán manual guardado — {flow['proveedor_nombre']}\n"
        f"{len(flow['lineas'])} producto"
        + ("s" if len(flow["lineas"]) != 1 else "")
        + f" | Total: {_fmt_importe(total)}\n"
        "Registrado como entrada manual."
    )


async def _insertar(flow: dict) -> dict:
    return await _insertar_atomico(flow)


async def _insertar_atomico(flow: dict) -> dict:
    """Publica un alta manual mediante la misma transacción canónica que el OCR."""
    suma_lineas = _total_lineas(flow)
    total_base = flow["base_manual"] if flow["base_manual"] is not None else suma_lineas
    total_iva = flow["iva_manual"] if flow["iva_manual"] is not None else 0.0
    total = flow["total_manual"] if flow["total_manual"] is not None else total_base + total_iva
    if abs(total_base - suma_lineas) > 0.03 or abs(total_base + total_iva - total) > 0.03:
        raise ValueError("El desglose manual no cumple BASE = líneas y BASE + IVA = TOTAL")

    # El número del proveedor es identidad fuerte. Proveedor+fecha+total solo
    # detiene para comparar: dos entregas legítimas pueden coincidir en importe.
    if flow.get("proveedor_id") and flow.get("numero_albaran"):
        number_duplicate = await db.buscar_albaran_duplicado_norm(
            _normalizar_numero_albaran(flow["numero_albaran"]), flow["proveedor_id"]
        )
        if number_duplicate:
            return {"duplicado": True, "dup": number_duplicate, "total": total}
    probable = await db.buscar_albaran_duplicado_por_nombre_proveedor(
        flow["proveedor_nombre"], flow["fecha"], total
    )
    if probable and not flow.get("_duplicate_override"):
        return {"probable_duplicate": True, "dup": probable, "total": total}

    ingestion_id = flow.get("_durable_ingestion_id") or str(uuid.uuid4())
    durable_already_created = bool(flow.get("_durable_ingestion_id"))
    bucket = path = content_type = image_hash = None
    byte_size = 0
    image_bytes = flow.get("_imagen_bytes")
    if image_bytes and not durable_already_created:
        content_type, extension = _validate_image(image_bytes)
        image_hash = hashlib.sha256(image_bytes).hexdigest()
        bucket = settings.STORAGE_BUCKET
        path = f"manual/{flow.get('proveedor_id') or 'nuevo'}/{ingestion_id}.{extension}"
        await db.subir_original_privado(bucket, path, image_bytes, content_type)
        byte_size = len(image_bytes)
    idempotency_key = f"manual:{flow.get('_chat_id', 'telegram')}:{ingestion_id}"
    if durable_already_created:
        await db.actualizar_ingestion(
            ingestion_id, status="extracted", failed_at=None, duplicate_reason=None
        )
    if not durable_already_created:
        try:
            await db.crear_ingestion_manual(
                ingestion_id=ingestion_id, idempotency_key=idempotency_key,
                telegram_user_id=int(flow.get("_user_id") or flow.get("_chat_id") or 0),
                telegram_chat_id=int(flow.get("_chat_id") or flow.get("_user_id") or 0),
                storage_bucket=bucket, storage_path=path, content_type=content_type,
                byte_size=byte_size, image_hash=image_hash,
                metadata={"provider": flow["proveedor_nombre"], "date": flow["fecha"], "total": total},
            )
            flow["_durable_ingestion_id"] = ingestion_id
        except Exception:
            if bucket and path:
                try:
                    await db.borrar_original_privado(bucket, path)
                except Exception:
                    logger.exception("No se pudo retirar el original huérfano %s", path)
            raise
    header = {
        "proveedor_id": flow.get("proveedor_id"),
        "proveedor_nombre": flow["proveedor_nombre"],
        "proveedor_nif": (flow.get("_nuevo") or {}).get("nif"),
        "forma_pago_habitual": (flow.get("_nuevo") or {}).get("forma_pago"),
        "numero_albaran": flow["numero_albaran"],
        "fecha": flow["fecha"],
        "forma_pago": flow["forma_pago"],
        "base_imponible": total_base,
        "total_iva": total_iva,
        "total": total,
        "detalle_iva": None,
        "origen": "manual",
    }
    if not header["proveedor_id"]:
        header.pop("proveedor_id")
    lines = [{
        "descripcion_original": line["nombre"],
        "descripcion_limpia": line["nombre"],
        "cantidad": line["cantidad"],
        "unidad": line.get("unidad") or "ud",
        "precio_unitario": line["precio"],
        "importe_neto": round(
            line.get("importe") if line.get("importe") is not None
            else line["cantidad"] * line["precio"], 2
        ),
        "descuento_pct": line.get("descuento_pct"),
        "confianza": 100,
        "valores_observados": {
            "source": "manual", "precio_tarifa": line.get("precio_tarifa"),
            "descuento_pct": line.get("descuento_pct"),
            "precio_neto": line.get("precio_neto_observado", line["precio"]),
            "importe_neto": line.get("importe"),
        },
        "valores_calculados": (
            {"precio_unitario_aceptado_desde_importe": line["precio"]}
            if line.get("entrada_detallada") else {}
        ),
        "decisiones": {
            "accepted_by_user": True,
            "input_mode": "detailed" if line.get("entrada_detallada") else "net_fast",
        },
    } for line in flow["lineas"]]
    try:
        attempt = await db.siguiente_intento_extraccion(ingestion_id)
        artifact = await db.registrar_artefacto_extraccion(
            ingestion_id=ingestion_id, attempt=attempt, artifact_type="candidate",
            payload={"header": header, "lines": lines, "observed": {"source": "manual"}},
            prompt_version="manual-v1", complete=True,
        )
        if flow.get("_source_status") in {"extracted", "needs_review"}:
            await db.resolver_revisiones_abiertas(
                ingestion_id, status="rejected",
                resolved_by=f"telegram_user:{flow.get('_user_id') or flow.get('_chat_id')}",
                note="Candidato OCR sustituido por transcripción manual del mismo original",
            )
            await db.registrar_evento_auditoria(
                "candidate.replaced_by_manual", ingestion_id=ingestion_id,
                actor_type="telegram_user",
                actor_id=str(flow.get("_user_id") or flow.get("_chat_id") or "unknown"),
                data={"manual_artifact_id": artifact["id"]},
            )
        result = await db.confirmar_albaran_atomico(
            ingestion_id=ingestion_id, idempotency_key=idempotency_key,
            actor_type="telegram_user",
            actor_id=str(flow.get("_user_id") or flow.get("_chat_id") or "unknown"),
            albaran=header, lineas=lines, extraction_artifact_id=artifact["id"],
        )
    except Exception:
        from datetime import timezone
        await db.actualizar_ingestion(
            ingestion_id, status="failed", failed_at=datetime.now(timezone.utc).isoformat(),
        )
        await db.registrar_evento_auditoria(
            "manual.confirmation_failed", ingestion_id=ingestion_id,
            actor_type="telegram_user",
            actor_id=str(flow.get("_user_id") or flow.get("_chat_id") or "unknown"),
        )
        raise
    return {"duplicado": False, "albaran": {"id": result["albaran_id"]}, "total": total}
