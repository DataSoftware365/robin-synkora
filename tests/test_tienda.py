"""La tienda en línea: búsqueda propia sobre el catálogo público, solo lectura."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx

from app.formato import con_presentacion, para_el_lead
from app.llm import LlmReply, ToolCall
from app.prompt import build_system_prompt
from app.profile import BusinessProfile
from app.state import Conversation
from app.tienda import Tienda, TiendaNoDisponible
from app.tools import ToolRuntime
from tests.conftest import CRM_CONV_ID, despachar, make_ctx, make_settings, mock_crm_basics

URL = "https://tienda.test"
API = f"{URL}/wp-json/wc/store/v1/products"


def prod(nombre, precio="74900", hay=True, cats=("Filamentos",), **extra):
    return {
        "name": nombre,
        "permalink": f"{URL}/p/{abs(hash(nombre))}",
        "prices": {"price": precio, "regular_price": precio, "currency_code": "COP", "currency_minor_unit": 0, "price_range": None},
        "is_in_stock": hay,
        "categories": [{"name": c} for c in cats],
        "attributes": [],
        "short_description": "",
        **extra,
    }


CATALOGO = [
    prod("Filamento PLA+ Negro"),
    prod("Filamento PLA+ HS Negro 1kg", "79900", hay=False),
    prod("Filamento PETG Negro", "92800"),
    prod("Filamento PLA Silk Bicolor Negro &#8211; P&uacute;rpura", "86400"),
    prod("Boquilla de Latón 0,4 mm Ender 3", "9000", cats=("Boquillas",)),
    prod("Impresora Bambu Lab A1", "2500000", cats=("Impresoras 3D",)),
    prod("Escáner 3D Creality", "3000000", hay=False, cats=("Escáner 3D",)),
]


@pytest.fixture
async def tienda():
    t = Tienda(URL)
    yield t
    await t.aclose()


def nombres(r):
    return [p["nombre"] for p in r["productos"]]


@respx.mock
async def test_encuentra_lo_que_el_buscador_de_la_tienda_no(tienda):
    respx.get(API).respond(json=CATALOGO)
    r = await tienda.buscar("tienen filamentos PLA negros?")
    assert r["coincidencia"] == "exacta"
    assert nombres(r)[0] == "Filamento PLA+ Negro"
    assert all("PETG" not in n for n in nombres(r))
    assert r["productos"][0]["precio"] == "$74.900"
    # Lo agotado va al final, no se esconde.
    assert r["productos"][-1]["existencias"] == "agotado"


@respx.mock
@pytest.mark.parametrize(
    "consulta,esperado",
    [
        ("nozzle 0.4mm", "Boquilla de Latón 0,4 mm Ender 3"),
        ("boquillas 0,4", "Boquilla de Latón 0,4 mm Ender 3"),
        ("filamneto petg", "Filamento PETG Negro"),
        ("impresora bambulab a1", "Impresora Bambu Lab A1"),
        ("scanner", "Escáner 3D Creality"),
    ],
)
async def test_como_lo_escribe_la_gente(tienda, consulta, esperado):
    respx.get(API).respond(json=CATALOGO)
    assert nombres(await tienda.buscar(consulta))[0] == esperado


@respx.mock
async def test_parecida_ninguna_y_tope_de_precio(tienda):
    respx.get(API).respond(json=CATALOGO)
    assert (await tienda.buscar("filamento petg rosado"))["coincidencia"] == "parecida"
    nada = await tienda.buscar("lavadora")
    assert nada["coincidencia"] == "ninguna" and nada["productos"] == []
    assert nombres(await tienda.buscar("filamento negro", 80000)) == [
        "Filamento PLA+ Negro",
        "Filamento PLA+ HS Negro 1kg",
    ]
    assert (await tienda.buscar("que tienen?"))["ok"] is False


@respx.mock
async def test_descarta_enlaces_de_otro_sitio_y_dice_desde(tienda):
    variable = prod("Boquilla TZ")
    variable["prices"]["price_range"] = {"min_amount": "12000", "max_amount": "20000"}
    ajeno = prod("Boquilla falsa", permalink="https://otro.test/x")
    respx.get(API).respond(json=[variable, ajeno, prod("Boquilla gratis", "0")])
    r = await tienda.buscar("boquilla")
    assert {p["nombre"]: p["precio"] for p in r["productos"]} == {
        "Boquilla TZ": "desde $12.000",
        "Boquilla gratis": "sin precio publicado",
    }


@respx.mock
async def test_lee_todas_las_paginas_una_vez_y_aguanta_una_caida():
    ruta = respx.get(API).mock(
        side_effect=[
            httpx.Response(200, json=CATALOGO[:4], headers={"x-wp-totalpages": "2"}),
            httpx.Response(200, json=CATALOGO[4:], headers={"x-wp-totalpages": "2"}),
            httpx.Response(503),
        ]
    )
    t = Tienda(URL, ttl=600)
    assert len(await t.productos()) == len(CATALOGO)
    await t.buscar("filamento")
    assert ruta.call_count == 2
    t._ttl = 0
    assert len(await t.productos()) == len(CATALOGO)  # caída: lo último leído
    await t.aclose()


@respx.mock
async def test_sin_catalogo_no_hay_precio_de_memoria():
    respx.get(API).respond(500)
    ctx = make_ctx(make_settings(tienda_url=URL))
    ctx.tienda = Tienda(URL)
    with pytest.raises(TiendaNoDisponible):
        await ctx.tienda.productos()
    r = await ToolRuntime(ctx, Conversation(id=1, wa_identity="x"), CRM_CONV_ID).execute(
        "buscar_producto", {"consulta": "pla"}
    )
    assert r["error"] == "tienda_no_disponible"
    await ctx.tienda.aclose()


def test_solo_con_tienda_y_nunca_con_varios_negocios():
    assert not make_settings().tienda_activa
    assert make_settings(tienda_url=URL).tienda_activa
    assert not make_settings(tienda_url=URL, vocero_mode="cloud").tienda_activa
    with pytest.raises(ValueError):
        make_settings(tienda_url="http://sin-candado.test")
    base = dict(profile=BusinessProfile(), context=None, conv=Conversation(id=1, wa_identity="x"))
    assert "buscar_producto" not in build_system_prompt(**base)
    assert "buscar_producto" in build_system_prompt(**base, tienda="impresoras 3D")


def test_sin_signos_de_apertura():
    assert para_el_lead("¡Hola! ¿Cómo está?", True) == "Hola! Cómo está?"
    assert para_el_lead("¡Hola!") == "¡Hola!"


def test_la_cita_se_confirma_con_la_frase_del_negocio():
    frase = "Listo, su visita quedó para {cita}. Lo esperamos en la tienda."
    ctx = make_ctx(make_settings(cita_confirmada=frase))
    rt = ToolRuntime(ctx, Conversation(id=1, wa_identity="x"), CRM_CONV_ID)
    rt.booking_confirmation = {"label": "lunes 4, 10:00"}
    assert rt.finalize_reply("x") == "Listo, su visita quedó para lunes 4, 10:00. Lo esperamos en la tienda."


async def test_turno_completo_usa_la_tienda(client, ctx, respx_mock):
    routes = mock_crm_basics(respx_mock)
    respx_mock.get(API).respond(json=CATALOGO)
    ctx.tienda = Tienda(URL)
    ctx.settings.sin_signos_de_apertura = True
    ctx.llm.replies = [
        LlmReply(
            content=None,
            tool_calls=[ToolCall(id="t1", name="buscar_producto", arguments={"consulta": "petg negro"})],
        ),
        LlmReply(content="¡Claro! El *Filamento PETG Negro* vale $92.800. ¿Se lo enseño?"),
    ]
    await despachar(client, ctx, text="tienen petg negro?", esperar=True)
    await asyncio.sleep(0.1)
    ofrecidas = [t["function"]["name"] for t in ctx.llm.calls[0]["tools"]]
    assert "buscar_producto" in ofrecidas
    assert "$92.800" in ctx.llm.calls[1]["messages"][-1]["content"]
    enviado = routes["messages"].calls[0].request.content.decode()
    assert "$92.800" in enviado and not set("¿¡") & set(json.loads(enviado)["text"])
    await ctx.tienda.aclose()


@respx.mock
async def test_lo_que_fallaba_con_el_catalogo_real(tienda):
    respx.get(API).respond(
        json=[
            prod("Kit CR Touch Creality", "120000", cats=("Sensores",)),
            prod("Cartucho Calefactor Ender 3", "19900", cats=("Sensores",)),
            prod("Impresora 3D Creality Ender-3 V3 Plus", "2495300", cats=("Impresoras 3D",)),
            prod("Impresora 3D Creality Ender-3 V3 SE", "1057100", cats=("Impresoras 3D",)),
            prod("Bomba Manual para Impresora 3D", "15900", cats=("Repuestos",)),
        ]
    )
    assert nombres(await tienda.buscar("sensor crtouch")) == ["Kit CR Touch Creality"]
    assert nombres(await tienda.buscar("ender 3 v3 se"))[0].endswith("V3 SE")
    assert nombres(await tienda.buscar("impresora", 1200000))[0].endswith("V3 SE")
    assert nombres(await tienda.buscar("la impresora más barata", mas_baratos=True))[0].endswith("V3 SE")


def test_se_presenta_aunque_el_modelo_lo_olvide():
    saludo = "Hola! Soy Robin, el asistente virtual de la tienda. Cómo le puedo ayudar?"
    corto = "Hola! Soy Robin, el asistente virtual de la tienda."
    assert con_presentacion("Buenas tardes! sí hay PETG.", saludo, "Robin") == f"{corto}\n\nSí hay PETG."
    ya = "Hola, soy Robin. Sí hay."
    assert con_presentacion(ya, saludo, "Robin") == ya
    assert con_presentacion("Sí hay.", None, "Robin") == "Sí hay."


async def test_la_presentacion_va_solo_en_el_primer_mensaje(client, ctx, respx_mock):
    routes = mock_crm_basics(respx_mock)

    class Perfil:
        async def get(self):
            return BusinessProfile(agent_name="Robin", greeting="Hola! Soy Robin, asistente virtual.")

    ctx.profile = Perfil()
    ctx.settings.presentarse_siempre = True
    ctx.llm.replies = [LlmReply(content="Sí hay PETG negro."), LlmReply(content="Vale $92.800.")]
    await despachar(client, ctx, text="hay petg?", wamid="w1", esperar=True)
    await despachar(client, ctx, text="precio?", wamid="w2", esperar=True)
    await asyncio.sleep(0.1)
    textos = [json.loads(c.request.content)["text"] for c in routes["messages"].calls]
    assert textos == ["Hola! Soy Robin, asistente virtual.\n\nSí hay PETG negro.", "Vale $92.800."]
