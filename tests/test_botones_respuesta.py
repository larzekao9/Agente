"""Todo lo que el cliente tiene que contestar va con botones para tocar."""

import json
from typing import Any

import httpx
from pydantic import SecretStr

from nova.agente.cerebro import sacar_opciones
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.models import InteractiveButton
from nova.channel.splitting import split_payload
from nova.config import Settings
from nova.orchestration.turn_service import reply_payload
from tests.test_agente_herramientas import Arm, Claude, _arm_con_tienda, herramienta, texto, turno

# --- Las opciones que propone el modelo -----------------------------------------------------


def test_las_opciones_salen_del_texto_y_quedan_listas_para_botones() -> None:
    limpio, opciones = sacar_opciones("¿Le gustaría llevarlo?\n[[Sí, lo quiero|Ver otros]]")
    assert limpio == "¿Le gustaría llevarlo?"
    assert opciones == ["Sí, lo quiero", "Ver otros"]


def test_las_opciones_respetan_los_limites_de_whatsapp() -> None:
    _, opciones = sacar_opciones("¿Y?\n[[Uno|Dos|Tres|Cuatro|Uno]]")
    assert opciones == ["Uno", "Dos", "Tres"]
    _, largas = sacar_opciones("¿Y?\n[[Quiero hablar con una persona del equipo|*No*]]")
    assert all(len(o) <= 20 for o in largas) and largas[1] == "No"


async def test_el_turno_devuelve_los_botones_y_el_texto_sin_corchetes() -> None:
    claude = Claude(
        herramienta("mostrar_productos", ids=["PL-001"]),
        texto("Esta tenemos. ¿Le gustaría llevarla?\n[[Sí, la quiero|Ver otras]]"),
    )
    out = await turno(claude, _arm_con_tienda(foto=True), "tienen llave?")
    assert out["reply_buttons"] == ["Sí, la quiero", "Ver otras"]
    assert "[[" not in out["reply_text"]


async def test_si_el_modelo_no_las_pone_una_pregunta_de_si_o_no_lleva_si_y_no() -> None:
    claude = Claude(texto("Tenemos esa licuadora. ¿Le gustaría llevarla? 😊"))
    out = await turno(claude, Arm(), "tienen licuadora?")
    assert out["reply_buttons"] == ["Sí", "No"]
    abierta = await turno(Claude(texto("¿Qué producto busca?")), Arm(), "hola")
    assert abierta["reply_buttons"] == []


# --- Cómo sale por el canal -------------------------------------------------------------------


def test_con_botones_y_foto_sale_un_mensaje_con_foto_arriba() -> None:
    out = {
        "reply_buttons": ["Sí, lo quiero", "Ver otros"],
        "outbound_image": {"image_url": "http://localhost:3000/foto/a.png"},
    }
    salida = reply_payload("*Calefactor* Bs 280,00\n\n¿Le gustaría llevarlo?", out)
    assert salida["delivery_mode"] == "buttons"
    assert salida["payload"]["header_image"]["image_url"] == "http://localhost:3000/foto/a.png"
    assert [b["title"] for b in salida["payload"]["buttons"]] == ["Sí, lo quiero", "Ver otros"]
    assert salida["payload"]["buttons"][0]["id"] == "say:Sí, lo quiero"


def test_una_lista_numerada_gana_a_los_botones() -> None:
    lista = "Tenemos:\n\n1. *A*: Bs 10,00\n2. *B*: Bs 20,00\n\n¿Cuál le interesa?"
    salida = reply_payload(lista, {"reply_buttons": ["Sí", "No"]})
    assert salida["delivery_mode"] == "list"


def test_un_mensaje_largo_con_botones_manda_antes_el_texto() -> None:
    largo = ("x" * 1100) + "\n\n¿Le gustaría llevarlo?"
    partes = split_payload("buttons", {"text": largo, "body_text": largo, "buttons": []})
    assert [modo for modo, _ in partes] == ["text", "buttons"]
    assert partes[-1][1]["body_text"] == "¿Le gustaría llevarlo?"


async def test_kapso_recibe_los_botones_con_la_foto_de_encabezado() -> None:
    vistas: list[dict[str, Any]] = []

    def responder(req: httpx.Request) -> httpx.Response:
        vistas.append(json.loads(req.content))
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

    ajustes = Settings(
        kapso_api_base_url="https://api.kapso.test",
        kapso_phone_number_id="PN1",
        kapso_api_key=SecretStr("clave"),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        kapso = KapsoAdapter(ajustes, client=http)
        await kapso.send_buttons(
            "591700",
            "¿Le gustaría llevarlo?",
            [InteractiveButton(id="say:Sí", title="Sí")],
            header_image={"image_url": "https://tienda.ejemplo.com/foto/a.png"},
        )
    interactivo = vistas[0]["interactive"]
    assert interactivo["header"] == {
        "type": "image",
        "image": {"link": "https://tienda.ejemplo.com/foto/a.png"},
    }
    assert interactivo["action"]["buttons"][0]["reply"]["title"] == "Sí"


def test_un_boton_cortado_no_termina_en_palabra_suelta() -> None:
    _, opciones = sacar_opciones("¿Cómo lo recibe?\n[[Sí, a mi casa|Mejor recojo en tienda]]")
    assert opciones == ["Sí, a mi casa", "Mejor recojo"]
    _, largas = sacar_opciones("¿Y?\n[[Quiero hablar con una persona del equipo]]")
    assert largas == ["Quiero hablar"]
