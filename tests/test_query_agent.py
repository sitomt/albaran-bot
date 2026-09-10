"""El bucle del asesor con Mistral simulado: aclaraciones, seguimientos,
argumentos en texto o en objeto, límites y registro de coste."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src import query_engine as qe


def _respuesta(content=None, tool_calls=None):
    return SimpleNamespace(
        id="req", usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20),
        choices=[SimpleNamespace(
            finish_reason="tool_calls" if tool_calls else "stop",
            message=SimpleNamespace(content=content, tool_calls=tool_calls),
        )],
    )


def _llamada(nombre, args, call_id="abc123def"):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=nombre, arguments=args))


@pytest.fixture
def entorno(monkeypatch):
    """Mistral y las herramientas simulados; devuelve lo que se registró."""
    estado = {"llamadas_modelo": [], "herramientas": [], "usos": [], "respuestas": []}

    async def fake_chat(_client, **kwargs):
        estado["llamadas_modelo"].append(kwargs)
        return estado["respuestas"].pop(0)

    async def fake_tool(nombre, args, ctx):
        estado["herramientas"].append((nombre, args))
        return {"datos": {"total": 12.5, "producto": args.get("producto")}}

    async def cero():
        return 0.0

    async def uso(**kwargs):
        estado["usos"].append(kwargs["operation"])

    monkeypatch.setattr(qe, "_mistral_chat", fake_chat)
    monkeypatch.setattr(qe.query_tools, "ejecutar", fake_tool)
    monkeypatch.setattr(qe.db, "coste_ai_mes_actual", cero)
    monkeypatch.setattr(qe.db, "registrar_uso_ai", uso)
    return estado


@pytest.mark.asyncio
async def test_un_saludo_se_contesta_sin_herramientas(entorno):
    entorno["respuestas"] = [_respuesta(content="¡Hola! ¿Qué quieres saber de tus compras?")]
    salida: dict = {}
    texto = await qe.consultar("hola", contexto_salida=salida)
    assert texto.startswith("¡Hola!")
    assert entorno["herramientas"] == []
    assert salida["guardar"] is True and salida["herramientas"] == []


@pytest.mark.asyncio
async def test_argumentos_en_texto_y_en_objeto_se_aceptan_igual(entorno):
    entorno["respuestas"] = [
        _respuesta(tool_calls=[
            _llamada("compras_producto", '{"producto": "anchoas"}', "a"),
            _llamada("gasto_periodo", {"desde": "2026-05-01", "hasta": "2026-05-31"}, "b"),
        ]),
        _respuesta(content="Has gastado 12,50€ en anchoas."),
    ]
    salida: dict = {}
    texto = await qe.consultar("cuánto gasté en anchoas en mayo", contexto_salida=salida)
    assert texto == "Has gastado 12,50€ en anchoas."
    assert entorno["herramientas"] == [
        ("compras_producto", {"producto": "anchoas"}),
        ("gasto_periodo", {"desde": "2026-05-01", "hasta": "2026-05-31"}),
    ]
    assert salida["herramientas"] == [
        {"tool": "compras_producto", "args": {"producto": "anchoas"}},
        {"tool": "gasto_periodo", "args": {"desde": "2026-05-01", "hasta": "2026-05-31"}},
    ]
    # Al modelo se le devolvió el mensaje del asistente con sus llamadas y un `tool` por cada una.
    mensajes = entorno["llamadas_modelo"][1]["messages"]
    asistente = [m for m in mensajes if m["role"] == "assistant"][-1]
    assert [c["id"] for c in asistente["tool_calls"]] == ["a", "b"]
    assert all(isinstance(c["function"]["arguments"], str) for c in asistente["tool_calls"])
    tools = [m for m in mensajes if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tools] == ["a", "b"]
    assert json.loads(tools[0]["content"])["datos"]["producto"] == "anchoas"


@pytest.mark.asyncio
async def test_argumentos_ilegibles_no_ejecutan_nada(entorno):
    entorno["respuestas"] = [
        _respuesta(tool_calls=[_llamada("compras_producto", "{no es json")]),
        _respuesta(content="Dime qué producto te interesa."),
    ]
    texto = await qe.consultar("cuánto")
    assert texto == "Dime qué producto te interesa."
    assert entorno["herramientas"] == []
    tool_msg = [m for m in entorno["llamadas_modelo"][1]["messages"] if m["role"] == "tool"][0]
    assert "ilegibles" in tool_msg["content"]


@pytest.mark.asyncio
async def test_una_llamada_repetida_no_se_reejecuta(entorno):
    misma = {"producto": "anchoas"}
    entorno["respuestas"] = [
        _respuesta(tool_calls=[_llamada("compras_producto", misma, "a")]),
        _respuesta(tool_calls=[_llamada("compras_producto", dict(misma), "b")]),
        _respuesta(content="Listo."),
    ]
    await qe.consultar("anchoas")
    assert len(entorno["herramientas"]) == 1
    tool_msgs = [m for m in entorno["llamadas_modelo"][2]["messages"] if m["role"] == "tool"]
    assert "ya consultado" in tool_msgs[-1]["content"]


@pytest.mark.asyncio
async def test_tras_el_maximo_de_vueltas_se_obliga_a_redactar(entorno):
    llamada = lambda i: _respuesta(tool_calls=[_llamada("albaranes", {"limit": i}, f"c{i}")])
    entorno["respuestas"] = [llamada(1), llamada(2), llamada(3), _respuesta(content="Resumen final.")]
    texto = await qe.consultar("dame todo")
    assert texto == "Resumen final."
    assert len(entorno["llamadas_modelo"]) == qe.MAX_VUELTAS + 1
    # La última llamada no ofrece herramientas: solo puede contestar.
    assert "tools" not in entorno["llamadas_modelo"][-1]
    assert all("tools" in k for k in entorno["llamadas_modelo"][:-1])
    assert entorno["usos"] == ["query_agent"] * qe.MAX_VUELTAS + ["query_agent_answer"]


@pytest.mark.asyncio
async def test_solo_se_ejecutan_cuatro_llamadas_por_vuelta(entorno):
    entorno["respuestas"] = [
        _respuesta(tool_calls=[_llamada("albaranes", {"limit": i}, f"c{i}") for i in range(7)]),
        _respuesta(content="Ok."),
    ]
    await qe.consultar("muchas cosas")
    assert len(entorno["herramientas"]) == qe.MAX_LLAMADAS_POR_VUELTA


@pytest.mark.asyncio
async def test_el_contenido_nulo_junto_a_tool_calls_no_rompe_nada(entorno):
    entorno["respuestas"] = [
        _respuesta(content=None, tool_calls=[_llamada("estado_operativo", {})]),
        _respuesta(content=[SimpleNamespace(text="Nada pendiente.")]),
    ]
    assert await qe.consultar("¿tengo algo pendiente?") == "Nada pendiente."


@pytest.mark.asyncio
async def test_el_historial_viaja_al_modelo_y_hoy_va_en_el_sistema(entorno):
    entorno["respuestas"] = [
        _respuesta(tool_calls=[_llamada("gasto_periodo", {"desde": "2026-08-01", "hasta": "2026-08-31"})]),
        _respuesta(content="El mes pasado, 30,00€."),
    ]
    historial = [{"pregunta": "cuánto gasté este mes", "respuesta": "Este mes, 12,50€.",
                  "herramientas": [{"tool": "gasto_periodo", "args": {"desde": "2026-09-01", "hasta": "2026-09-09"}}]}]
    await qe.consultar("¿y el mes pasado?", historial=historial)
    mensajes = entorno["llamadas_modelo"][0]["messages"]
    assert mensajes[0]["role"] == "system" and "Hoy es" in mensajes[0]["content"]
    assert {"role": "user", "content": "cuánto gasté este mes"} in mensajes
    assert {"role": "assistant", "content": "Este mes, 12,50€."} in mensajes
    pregunta = mensajes.index({"role": "user", "content": "¿y el mes pasado?"})
    assert any(m["role"] == "system" and "gasto_periodo" in m["content"] for m in mensajes[1:pregunta])


@pytest.mark.asyncio
async def test_una_respuesta_en_json_se_traduce_a_frase(entorno):
    entorno["respuestas"] = [_respuesta(content='{"producto": "Tomate", "ultimo_precio": 1.81}')]
    texto = await qe.consultar("precio del tomate")
    assert texto == "producto: Tomate; último precio: 1.81."


@pytest.mark.asyncio
async def test_sin_texto_final_se_avisa_y_no_se_guarda(entorno):
    entorno["respuestas"] = [_respuesta(content="")]
    salida: dict = {}
    texto = await qe.consultar("¿?", contexto_salida=salida)
    assert texto == qe._SIN_RESPUESTA
    assert salida["guardar"] is False


@pytest.mark.asyncio
async def test_el_presupuesto_mensual_bloquea_antes_de_llamar(entorno, monkeypatch):
    async def tope():
        return qe.settings.MONTHLY_AI_BUDGET_USD
    monkeypatch.setattr(qe.db, "coste_ai_mes_actual", tope)
    # El operador ve el motivo real; el restaurante, solo que hay mantenimiento.
    assert "Presupuesto" in await qe.consultar("hola", es_operador=True)
    del_restaurante = await qe.consultar("hola")
    assert del_restaurante == qe._PAUSA_MANTENIMIENTO
    assert "presupuesto" not in del_restaurante.lower() and "IA" not in del_restaurante
    assert entorno["llamadas_modelo"] == []


@pytest.mark.asyncio
async def test_el_turno_tiene_tiempo_maximo(entorno, monkeypatch):
    import asyncio

    async def lento(_client, **_k):
        await asyncio.sleep(1)
        return _respuesta(content="tarde")

    monkeypatch.setattr(qe, "_mistral_chat", lento)
    monkeypatch.setattr(qe, "TIMEOUT_TURNO_SEGUNDOS", 0.01)
    assert "tardando demasiado" in await qe.consultar("todo")


@pytest.mark.asyncio
async def test_redactar_informe_usa_los_datos_y_registra_el_coste(entorno):
    entorno["respuestas"] = [_respuesta(content="Esta semana llevas 862,24€.")]
    texto = await qe.redactar_informe("Resumen", {"gasto": {"total": 862.24}}, user_id=1)
    assert texto == "Esta semana llevas 862,24€."
    assert entorno["usos"] == ["query_report"]
    user_msg = entorno["llamadas_modelo"][0]["messages"][-1]["content"]
    assert "862.24" in user_msg and "tools" not in entorno["llamadas_modelo"][0]


@pytest.mark.asyncio
async def test_una_cifra_sin_consulta_obliga_a_usar_una_herramienta(entorno):
    """Un seguimiento contestado de memoria ("en mayo gastaste 12.345€") es una
    invención: se descarta y se fuerza una consulta real."""
    entorno["respuestas"] = [
        _respuesta(content="En mayo gastaste 12.345,67€ en 18 albaranes."),
        _respuesta(tool_calls=[_llamada("gasto_periodo", {"desde": "2026-05-01", "hasta": "2026-05-31"})]),
        _respuesta(content="En mayo gastaste 12,50€."),
    ]
    texto = await qe.consultar("¿y en mayo?", historial=[{"pregunta": "este mes", "respuesta": "Nada."}])
    assert texto == "En mayo gastaste 12,50€."
    assert entorno["llamadas_modelo"][1]["tool_choice"] == "any"
    assert entorno["llamadas_modelo"][0]["tool_choice"] == "auto"
    assert [h[0] for h in entorno["herramientas"]] == ["gasto_periodo"]


@pytest.mark.asyncio
async def test_una_respuesta_sin_cifras_no_se_fuerza(entorno):
    entorno["respuestas"] = [_respuesta(content="Dime qué producto quieres que mire.")]
    assert await qe.consultar("¿y el otro?") == "Dime qué producto quieres que mire."
    assert len(entorno["llamadas_modelo"]) == 1


def test_detector_de_cifras():
    assert qe._trae_cifras("Llevas 1.234,56€ este mes")
    assert qe._trae_cifras("subió un 9,9%")
    assert qe._trae_cifras("12 kg de tomate")
    assert not qe._trae_cifras("¿Te refiero a las anchoas de Cesmar o de Noemar?")
    assert qe._trae_cifras("La referencia es 05996e76")  # una referencia también es un dato
    assert not qe._trae_cifras("Dime qué producto te interesa.")


@pytest.mark.asyncio
async def test_un_seguimiento_contestado_de_memoria_se_fuerza_aunque_no_lleve_euros(entorno):
    entorno["respuestas"] = [
        _respuesta(content="La referencia del último albarán de Makro es 05996e75."),
        _respuesta(tool_calls=[_llamada("albaranes", {"proveedor": "Makro", "limit": 1})]),
        _respuesta(content="La referencia es 4f5a8e7c."),
    ]
    historial = [{"pregunta": "¿y Lucas?", "respuesta": "Es 05996e76.",
                  "herramientas": [{"tool": "albaranes", "args": {"proveedor": "Lucas"}}]}]
    texto = await qe.consultar("¿y el de Makro?", historial=historial)
    assert texto == "La referencia es 4f5a8e7c."
    assert entorno["llamadas_modelo"][1]["tool_choice"] == "any"
    # El aviso de que faltan datos viaja como mensaje de sistema antes de reintentar.
    assert any(m["role"] == "system" and "No tienes todavía" in m["content"]
               for m in entorno["llamadas_modelo"][1]["messages"])


def test_parece_dato_sin_consultar():
    assert qe._parece_dato_sin_consultar("La referencia es 05996e75.", False)
    assert qe._parece_dato_sin_consultar("Es el de Makro.", True)
    assert not qe._parece_dato_sin_consultar("¿Te refieres al de Makro o al de Lucas?", True)
    assert not qe._parece_dato_sin_consultar("Hola, dime qué miro.", False)


def test_la_salida_pierde_emojis_y_bucles():
    texto = ("Compraste 50 kilos de codillo. ¿Quieres algo más? 😉 Dime. 👍 ¿Qué necesitas? Dime. 👍 "
             "¿Qué quieres? Dime. 👍 ¿Otra cosa? Dime. (me callo de verdad) 😅 ¿Qué más?")
    limpio = qe._respuesta_segura(texto)
    assert limpio.startswith("Compraste 50 kilos de codillo.")
    assert "😉" not in limpio and "👍" not in limpio
    assert limpio.count("Dime.") <= 2
    largo = "Frase útil número uno. " + " ".join(f"Dato {i} de relleno." for i in range(400))
    assert len(qe._respuesta_segura(largo)) <= qe._MAX_RESPUESTA_CHARS
