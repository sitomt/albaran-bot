"""Normalización de nombres de producto, espejo exacto de `normalize_product_name`.

La versión SQL (sql/migrations/012_productos_catalogo.sql) agrupa el catálogo;
esta agrupa lo que escribe la persona al preguntar. Si divergen, "anchoas"
dejaría de encontrar "Anchoa Cantábrica": tests/test_product_names.py compara
ambas sobre nombres reales.
"""
from __future__ import annotations

import re

_ACENTOS = str.maketrans("áéíóúàèìòùäëïöüâêîôûñç", "aeiouaeiouaeiouaeiounc")
_NO_ALNUM = re.compile(r"[^a-z0-9]+")
# Plural simple: "anchoas" -> "anchoa", "garbanzos" -> "garbanzo". Solo palabras
# de 4+ letras para no tocar "gas", "tres", "res".
_PLURAL = re.compile(r"\b([a-z]{3,})s\b")


def normalizar_nombre_producto(nombre: str | None) -> str:
    if not nombre:
        return ""
    texto = str(nombre).lower().translate(_ACENTOS)
    texto = _NO_ALNUM.sub(" ", texto)
    texto = _PLURAL.sub(r"\1", texto)
    return " ".join(texto.split())


def tokens_de_busqueda(texto: str | None) -> list[str]:
    """Palabras normalizadas de una consulta, sin duplicados y en orden."""
    vistos: list[str] = []
    for token in normalizar_nombre_producto(texto).split():
        if token not in vistos:
            vistos.append(token)
    return vistos


def nombre_encaja(nombre_producto: str | None, tokens: list[str]) -> bool:
    """Todas las palabras buscadas aparecen en el nombre, en cualquier orden.

    "anchoas cesmar" encaja con "Anchoa Cantábrica Cesmar 0": las palabras van
    normalizadas por ambos lados y no importa lo que haya entre ellas.
    """
    if not tokens:
        return True
    palabras = set(normalizar_nombre_producto(nombre_producto).split())
    return all(token in palabras for token in tokens)


# ── Identidad por parecido: solo propone, nunca decide ───────────────────────
# Palabras de formato y envase: describen cómo viene el producto, no cuál es.
# "Atún Aceite Bolsa 1kg Hersan" y "Atún en Aceite Hersan" son el mismo atún.
_FORMATO = {
    "kg", "kgs", "g", "gr", "grs", "l", "lt", "ml", "cl", "ud", "uds", "und", "unid",
    "unidad", "unidade", "pza", "pieza", "bolsa", "cubo", "lata", "caja", "bote", "pack",
    "garrafa", "brik", "botella", "envase", "bandeja", "tarrina", "saco", "paquete",
    "granel", "tarro", "frasco", "barril", "bidon", "cajon", "estuche", "sobre",
}
_STOP = {"de", "del", "en", "el", "la", "lo", "los", "las", "con", "sin", "y", "a", "al",
         "para", "por", "un", "una"}
_CIFRA_CON_UNIDAD = re.compile(r"^\d+([a-z]{1,3})?$")


def nucleo_producto(nombre: str | None) -> frozenset[str]:
    """Las palabras que identifican el producto, sin formato, medidas ni relleno."""
    return frozenset(
        t for t in normalizar_nombre_producto(nombre).split()
        if t not in _FORMATO and t not in _STOP
        and not _CIFRA_CON_UNIDAD.match(t) and len(t) > 1
    )


def candidato_identidad(nombre: str | None, fichas: list[dict]) -> dict | None:
    """La única ficha del proveedor que parece el mismo producto, o None.

    Coincide si el núcleo es idéntico, o si uno contiene al otro y el menor
    tiene al menos dos palabras ("pechuga" sola no basta para proponer
    "pechuga de pollo"). Si hay dos candidatas, no se propone ninguna: una
    propuesta ambigua es peor que ninguna, porque se responde sin mirar.
    """
    nucleo = nucleo_producto(nombre)
    if len(nucleo) < 2:
        return None
    candidatas = []
    for ficha in fichas:
        nombres = [ficha.get("nombre_normalizado") or ""]
        nombres += [v for v in (ficha.get("variantes") or []) if isinstance(v, str)]
        for texto in nombres:
            otro = nucleo_producto(texto)
            if len(otro) < 2:
                continue
            if nucleo == otro or (
                (nucleo < otro or otro < nucleo) and min(len(nucleo), len(otro)) >= 2
            ):
                candidatas.append(ficha)
                break
    return candidatas[0] if len(candidatas) == 1 else None


def normalizar_codigo_proveedor(codigo: str | None) -> str | None:
    """Espejo de `normalize_supplier_code`: mayúsculas, solo letras y cifras."""
    if not codigo:
        return None
    limpio = re.sub(r"[^A-Z0-9]", "", str(codigo).upper())
    return limpio or None


def codigo_observado(codigo: str | None, ocr_text: str, numero_lote: str | None = None) -> bool:
    """El código solo vale si está impreso: un identificador inventado por el
    modelo uniría productos que no tienen nada que ver."""
    norm = normalizar_codigo_proveedor(codigo)
    if not norm or len(norm) < 2:
        return False
    if numero_lote and norm == normalizar_codigo_proveedor(numero_lote):
        return False
    return norm in re.sub(r"[^A-Z0-9]", "", ocr_text.upper())
