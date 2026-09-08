"""Identidad de producto por proveedor: proponer con cuidado, no fusionar solo."""
from __future__ import annotations

import pytest

from src.product_names import (
    candidato_identidad, codigo_observado, normalizar_codigo_proveedor, nucleo_producto,
)

LUCAS = [
    {"id": "tomate", "nombre_normalizado": "tomate entero exito", "variantes": ["Tomate Entero Éxito"]},
    {"id": "atun", "nombre_normalizado": "atun en aceite hersan", "variantes": ["Atún en Aceite Hersan"]},
    {"id": "cesmar", "nombre_normalizado": "anchoa cantabrica cesmar 0", "variantes": ["Anchoa Cantábrica Cesmar 0"]},
    {"id": "noemar", "nombre_normalizado": "anchoa cantabrico noemar 0", "variantes": ["Anchoas Cantabrico Noemar 0"]},
    {"id": "queso", "nombre_normalizado": "queso cremette cubo", "variantes": ["Queso Cremette Cubo"]},
]


@pytest.mark.parametrize("nombre, nucleo", [
    ("Tomate Entero Exito 1kg", {"tomate", "entero", "exito"}),
    ("Atun Aceite Bolsa 1kg Hersan", {"atun", "aceite", "hersan"}),
    ("Aceite alto oleico F40% frimasol 25L", {"aceite", "alto", "oleico", "f40", "frimasol"}),
    ("Garbanzos cocidos Miau lata 3kg", {"garbanzo", "cocido", "miau"}),
    ("Chorizo Dulce L/S", {"chorizo", "dulce"}),
])
def test_nucleo_quita_formato_medidas_y_relleno(nombre, nucleo):
    assert nucleo_producto(nombre) == frozenset(nucleo)


def test_los_dos_casos_reales_de_lucas_caballero():
    assert candidato_identidad("Tomate Entero Exito 1kg", LUCAS)["id"] == "tomate"
    assert candidato_identidad("Atun Aceite Bolsa 1kg Hersan", LUCAS)["id"] == "atun"


def test_marcas_distintas_no_se_proponen():
    # Cesmar y Noemar comparten "anchoa" pero no son el mismo producto.
    assert candidato_identidad("Anchoas Cantabrico Noemar 0", LUCAS[:3]) is None
    assert candidato_identidad("Anchoa Cantabrica Cesmar 0", [LUCAS[3]]) is None


def test_subconjunto_con_dos_palabras_propone_solo_si_es_unico():
    assert candidato_identidad("Anchoa Cesmar", LUCAS)["id"] == "cesmar"
    # "anchoa cantabrica" ⊂ Cesmar; "anchoa cantabrico" ≠. Único → propone.
    assert candidato_identidad("Anchoa Cantabrica", LUCAS)["id"] == "cesmar"


def test_una_sola_palabra_nunca_propone():
    assert candidato_identidad("Tomate", LUCAS) is None
    assert candidato_identidad("Pechugas", [{"id": "p", "nombre_normalizado": "pechuga de pollo", "variantes": []}]) is None


def test_dos_candidatas_equivale_a_ninguna():
    fichas = [
        {"id": "a", "nombre_normalizado": "chorizo dulce l s", "variantes": []},
        {"id": "b", "nombre_normalizado": "chorizo dulce b3", "variantes": []},
    ]
    # {chorizo, dulce} es subconjunto de las dos: ambigua, no se propone.
    assert candidato_identidad("Chorizo Dulce", fichas) is None


def test_productos_distintos_del_mismo_proveedor_no_se_confunden():
    assert candidato_identidad("Tomate Marmande", LUCAS) is None
    assert candidato_identidad("Queso Emmental Rallado", LUCAS) is None


def test_codigo_solo_vale_si_esta_impreso():
    ocr = "| TO002 | Tomate entero 1kg. .exito. Lote: RL237MCTE | 1 | 12,000 |"
    assert codigo_observado("TO002", ocr) is True
    assert codigo_observado("to-002", ocr) is True          # normalizado
    assert codigo_observado("TO003", ocr) is False          # inventado
    assert codigo_observado("RL237MCTE", ocr, numero_lote="RL237MCTE") is False  # es el lote
    assert codigo_observado("1", ocr) is False              # demasiado corto
    assert normalizar_codigo_proveedor(" hs-002 ") == "HS002"
