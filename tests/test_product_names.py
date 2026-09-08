"""Paridad entre la normalización Python y la SQL del catálogo.

Los valores esperados son la salida real de `normalize_product_name` en
Supabase sobre nombres del catálogo (migración 012). Si cambias un lado,
cambia el otro y regenera esta tabla.
"""
from __future__ import annotations

import pytest

from src.product_names import nombre_encaja, normalizar_nombre_producto, tokens_de_busqueda


@pytest.mark.parametrize("nombre, esperado", [
    ("Anchoa Cantábrica Cesmar 0", "anchoa cantabrica cesmar 0"),
    ("Anchoas Cantabrico Noemar 0", "anchoa cantabrico noemar 0"),
    ("Rellenas Anchoa 2kg Fruyper 160/200", "rellena anchoa 2kg fruyper 160 200"),
    ("Harina de Freír Miau", "harina de freir miau"),
    ("Garbanzos Cocidos Miau", "garbanzo cocido miau"),
    ("Aceite Alto Oleico F40% Frimasol", "aceite alto oleico f40 frimasol"),
    ("Aceite de Oliva Virgen Extra Hacienda Doña Carmen",
     "aceite de oliva virgen extra hacienda dona carmen"),
    ("Cajas 24 Latas 1/3 Estrella", "caja 24 lata 1 3 estrella"),
    ("Agua Fuente Liviana 1.5L", "agua fuente liviana 1 5l"),
    ("Pollos 1ª", "pollo 1"),
    ("Tomate Entero Éxito", "tomate entero exito"),
    ("Pacharán Etxeno", "pacharan etxeno"),
    ("Chorizo Dulce L/S", "chorizo dulce l s"),
])
def test_normalizacion_coincide_con_sql(nombre, esperado):
    assert normalizar_nombre_producto(nombre) == esperado


def test_palabras_de_tres_letras_no_pierden_la_s():
    # "gas" y "res" son singulares; solo se recorta a partir de 4 letras.
    assert normalizar_nombre_producto("gas res") == "gas res"


def test_vacio_y_none():
    assert normalizar_nombre_producto(None) == ""
    assert normalizar_nombre_producto("  ") == ""


def test_tokens_sin_duplicados():
    assert tokens_de_busqueda("anchoas Anchoa cesmar") == ["anchoa", "cesmar"]


@pytest.mark.parametrize("pregunta, nombre, encaja", [
    ("anchoas", "Anchoa Cantábrica Cesmar 0", True),
    ("anchoas", "Anchoas Cantabrico Noemar 0", True),
    ("anchoas", "Rellenas Anchoa 2kg Fruyper 160/200", True),
    ("anchoas cesmar", "Anchoa Cantábrica Cesmar 0", True),
    ("anchoas cesmar", "Anchoas Cantabrico Noemar 0", False),
    ("harina Miau", "Harina de Freír Miau", True),
    ("harina", "Harina de Freír Miau", True),
    ("cantábrica", "Anchoas Cantabrico Noemar 0", False),  # a/o: son marcas distintas
    ("tomate", "Tomate Entero Éxito", True),
    ("tomate exito", "Tomate Entero Exito 1kg", True),
])
def test_encaje_palabra_a_palabra(pregunta, nombre, encaja):
    assert nombre_encaja(nombre, tokens_de_busqueda(pregunta)) is encaja
