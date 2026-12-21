"""Pruebas de Fase A (delivery, botones por código, ubicación y eventos con trato usted/tú)."""

import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nova.agente import turno_con_herramientas
from nova.arm.client import ArmApiError
from nova.arm.schemas import (
    SalidaElegirPagoEnvio,
    SalidaPasarARecojo,
    SalidaRegistrarDatosDelivery,
)
from nova.channel import arm_events_router
from nova.channel.arm_events_router import (
    ArmEvent,
    compose_event_message,
    compose_event_payload,
)
from nova.config import Settings
from tests.test_agente_herramientas import AJUSTES, Arm, Claude, texto


class ArmDelivery(Arm):
    """Doble del ARM con operaciones de delivery para probar botones y ubicación."""

    def __init__(self) -> None:
        super().__init__()
        self.pagos_envio: list[dict[str, Any]] = []
        self.pago_envio_error: Exception | None = None
        self.recojos: list[dict[str, Any]] = []
        self.recojo_error: Exception | None = None
        self.datos_delivery: list[dict[str, Any]] = []
        self.delivery_error: Exception | None = None
        self.delivery_faltan: list[str] = []

    async def choose_shipping_payment(self, **kw: Any) -> SalidaElegirPagoEnvio:
        if self.pago_envio_error is not None:
            raise self.pago_envio_error
        self.pagos_envio.append(kw)
        mod = kw["modalidad"]
        return SalidaElegirPagoEnvio.model_validate(
            {
                "ok": True,
                "pedidoCodigo": kw.get("pedido_codigo") or "P-0012",
                "estado": "aceptada" if mod == "directo" else "por_pagar",
                "modalidad": mod,
                "montoBs": 15.0,
                "transportista": "Moto Express",
            }
        )

    async def switch_to_pickup(self, **kw: Any) -> SalidaPasarARecojo:
        if self.recojo_error is not None:
            raise self.recojo_error
        self.recojos.append(kw)
        return SalidaPasarARecojo(
            ok=True,
            pedidoCodigo=kw.get("pedido_codigo") or "P-0012",
            tipoEntrega="recojo",
        )

    async def register_delivery_data(self, **kw: Any) -> SalidaRegistrarDatosDelivery:
        if self.delivery_error is not None:
            raise self.delivery_error
        self.datos_delivery.append(kw)
        return SalidaRegistrarDatosDelivery(
            ok=True,
            pedidoCodigo=kw.get("pedido_codigo") or "P-0012",
            estado="pendiente_datos" if self.delivery_faltan else "pendiente",
            faltan=list(self.delivery_faltan),
            recibido=["ubicación"],
        )


EVENTOS_CON_MENSAJE = [
    ("pago_aprobado", {"tipoEntrega": "delivery"}),
    ("pago_rechazado", {"motivo": "ilegible"}),
    (
        "envio_cotizado",
        {
            "costoEnvioBs": 15.0,
            "transportista": "Moto Express",
            "tiempoEstimado": "Sale en unos 15 minutos",
            "notaTienda": "Llamar al llegar",
        },
    ),
    ("envio_rechazado", {"origen": "cliente"}),
    ("pago_envio_aprobado", {}),
    ("pago_envio_rechazado", {"motivo": "monto distinto"}),
    ("devolucion_aprobada", {}),
    ("devolucion_rechazada", {"motivo": "fuera de plazo"}),
    ("pedido_cancelado", {"motivo": "sin stock", "hayPago": True}),
    ("pedido_en_camino", {}),
    ("pedido_listo_para_recoger", {}),
    ("pedido_entregado", {}),
]


@pytest.mark.parametrize(("tipo", "datos"), EVENTOS_CON_MENSAJE)
def test_mensajes_de_eventos_en_usted_y_tu(tipo: str, datos: dict[str, Any]) -> None:
    ev = ArmEvent(
        id="evt_1",
        tipo=tipo,  # type: ignore[arg-type]
        tenantId="casa-electro-andina-4215",
        pedidoCodigo="P-0012",
        resourceId="wa:+59170001122",
        datos=datos,
    )
    msg_usted = compose_event_message(ev, trato="usted")
    msg_tu = compose_event_message(ev, trato="tu")
    assert "P-0012" in msg_usted
    assert "P-0012" in msg_tu
    assert msg_usted != msg_tu or tipo in ("pago_rechazado", "pago_envio_rechazado")
    # En versión usted no debe mezclarse «tu » ni «te »
    assert " tu " not in f" {msg_usted.lower()} "
    assert " te " not in f" {msg_usted.lower()} "


def test_envio_cotizado_lleva_tres_botones_con_titulos_cortos() -> None:
    ev = ArmEvent(
        id="evt_cot",
        tipo="envio_cotizado",
        tenantId="casa-electro-andina-4215",
        pedidoCodigo="P-0012",
        resourceId="wa:+59170001122",
        datos={
            "costoEnvioBs": 15.0,
            "transportista": "Moto Express",
            "tiempoEstimado": "Sale en unos 15 minutos",
            "notaTienda": "Pago exacto",
        },
    )
    mode, payload = compose_event_payload(ev, trato="usted")
    assert mode == "buttons"
    assert "Bs 15,00" in payload["text"]
    assert "Moto Express" in payload["text"]
    assert "Sale en unos 15 minutos" in payload["text"]
    assert "Pago exacto" in payload["text"]
    botones = payload["buttons"]
    assert len(botones) == 3
    assert [b["id"] for b in botones] == [
        "envio:directo:P-0012",
        "envio:tienda:P-0012",
        "envio:recoger:P-0012",
    ]
    assert all(len(b["title"]) <= 20 for b in botones)


async def test_botones_delivery_se_ejecutan_sin_llamar_a_claude() -> None:
    arm = ArmDelivery()
    arm.info = {
        "metodosPago": [{"tipo": "qr", "nombre": "QR", "detalle": "Cuenta 000-123"}],
    }
    claude = Claude()  # guion vacío: si intenta llamarlo falla

    r_dir = await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m1",
        user_input="Pago al repartidor",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        button_reply_id="envio:directo:P-0012",
    )
    assert claude.vueltas == 0
    assert arm.pagos_envio[-1]["modalidad"] == "directo"
    assert "P-0012" in r_dir["reply_text"]

    r_tie = await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m2",
        user_input="Pago a la tienda",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        button_reply_id="envio:tienda:P-0012",
    )
    assert claude.vueltas == 0
    assert arm.pagos_envio[-1]["modalidad"] == "tienda"
    assert "Cómo pagar" in r_tie["reply_text"]

    r_rec = await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m3",
        user_input="Prefiero recoger",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        button_reply_id="envio:recoger:P-0012",
    )
    assert claude.vueltas == 0
    assert arm.recojos[-1]["pedido_codigo"] == "P-0012"
    assert "recoger en la tienda" in r_rec["reply_text"]


async def test_boton_delivery_error_arm_da_mensaje_claro() -> None:
    arm = ArmDelivery()
    arm.recojo_error = ArmApiError(
        status_code=409, codigo="ya_pedido", message="El delivery ya fue pedido."
    )
    claude = Claude()
    out = await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m4",
        user_input="Prefiero recoger",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        button_reply_id="envio:recoger:P-0012",
    )
    assert claude.vueltas == 0
    assert "ya fue pedido" in out["reply_text"]
    assert "persona" in out["reply_text"].lower()


async def test_ubicacion_registrada_por_codigo_sin_claude() -> None:
    arm = ArmDelivery()
    claude = Claude()
    out = await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m5",
        user_input="[Ubicación] Casa (-17.7833, -63.1821)",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        has_location=True,
    )
    assert claude.vueltas == 0
    assert len(arm.datos_delivery) == 1
    assert "P-0012" in out["reply_text"]


async def test_ubicacion_sin_delivery_pendiente_sigue_turno_normal() -> None:
    arm = ArmDelivery()
    arm.delivery_error = ArmApiError(
        status_code=404, codigo="sin_pedido_pagado", message="Sin delivery pendiente"
    )
    claude = Claude(texto("¿En qué le puedo ayudar?"))
    out = await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m6",
        user_input="https://maps.app.goo.gl/abc123",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
        has_location=True,
    )
    assert claude.vueltas == 1
    assert "¿En qué le puedo ayudar?" in out["reply_text"]


def test_tienda_actualizada_invalida_cache_y_no_manda_mensaje(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "secreto-eventos-tienda-123456"
    invalidadas: list[tuple[str, str | None]] = []

    async def fake_forget(tenant_id: str, *, operation: str | None = None, **_kw: Any) -> None:
        invalidadas.append((tenant_id, operation))

    class FakeConn:
        async def commit(self) -> None:
            pass

    @asynccontextmanager
    async def fake_db(_s: Any, **_kw: Any):
        yield FakeConn()

    async def fake_record(*_a: Any, **_kw: Any) -> bool:
        return True

    monkeypatch.setattr(
        arm_events_router,
        "get_settings",
        lambda: Settings(arm_events_secret=secret),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(arm_events_router, "forget_tenant_cache", fake_forget)
    monkeypatch.setattr(arm_events_router, "get_db_connection", fake_db)
    monkeypatch.setattr(arm_events_router, "_record", fake_record)

    app = FastAPI()
    app.include_router(arm_events_router.router)
    client = TestClient(app)

    body = json.dumps(
        {
            "id": "evt_tienda_1",
            "tipo": "tienda_actualizada",
            "tenantId": "casa-electro-andina-4215",
            "datos": {"activa": True},
        }
    ).encode("utf-8")
    ts = str(int(time.time()))
    sig = (
        "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    )
    resp = client.post(
        "/arm/events",
        content=body,
        headers={
            "X-Arm-Delivery-Id": "evt_tienda_1",
            "X-Arm-Timestamp": ts,
            "X-Arm-Signature": sig,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "cache_invalidated"
    assert ("casa-electro-andina-4215", "negocio") in invalidadas
    assert ("casa-electro-andina-4215", "catalogo") in invalidadas


class _AdapterQueGuarda:
    """Canal falso que guarda exactamente lo que se mandaría a WhatsApp."""

    def __init__(self) -> None:
        self.enviados: list[dict[str, Any]] = []

    async def send_buttons(self, **kw: Any) -> str:
        self.enviados.append(kw)
        return "wamid.botones"


def _envio_cotizado(datos: dict[str, Any]) -> ArmEvent:
    return ArmEvent(
        id="evt_cot",
        tipo="envio_cotizado",
        tenantId="casa-electro-andina-4215",
        pedidoCodigo="P-0012",
        resourceId="wa:+59170001122",
        datos=datos,
    )


async def test_el_mensaje_con_botones_sale_con_su_texto_por_el_canal() -> None:
    """WhatsApp rechaza un mensaje con botones sin texto: el texto tiene que llegar al canal."""
    from nova.channel import dispatcher

    mode, payload = compose_event_payload(
        _envio_cotizado({"costoEnvioBs": 25.0, "transportista": "Moto Express"}), trato="usted"
    )
    canal = _AdapterQueGuarda()
    await dispatcher._send_in_window(canal, "59170001122", mode, payload)  # type: ignore[arg-type]
    enviado = canal.enviados[0]
    assert "Bs 25,00" in enviado["body_text"]
    assert "¿Le parece bien?" in enviado["body_text"]
    assert [b.title for b in enviado["buttons"]] == [
        "Pago al repartidor",
        "Pago a la tienda",
        "Prefiero recoger",
    ]


async def test_el_canal_usa_text_si_falta_body_text() -> None:
    """Defensa: un mensaje con botones que solo traiga `text` igual sale con texto."""
    from nova.channel import dispatcher

    canal = _AdapterQueGuarda()
    await dispatcher._send_in_window(  # type: ignore[arg-type]
        canal,
        "591",
        "buttons",
        {"text": "¿Confirma?", "buttons": [{"id": "say:Sí", "title": "Sí"}]},
    )
    assert canal.enviados[0]["body_text"] == "¿Confirma?"


@pytest.mark.parametrize(
    ("tiempo", "nota", "esperado"),
    [
        (
            "unos 15 minutos",
            "llega por la puerta lateral",
            "con Moto Express. Tiempo estimado: unos 15 minutos. Llega por la puerta lateral. "
            "¿Le parece bien?",
        ),
        (
            "sale en 20 min",
            "Pago exacto, por favor!",
            "con Moto Express. Sale en 20 min. Pago exacto, por favor! ¿Le parece bien?",
        ),
        ("", "", "con Moto Express. ¿Le parece bien?"),
    ],
)
def test_tiempo_y_nota_de_la_tienda_salen_como_oraciones(
    tiempo: str, nota: str, esperado: str
) -> None:
    datos = {
        "costoEnvioBs": 25.0,
        "transportista": "Moto Express",
        "tiempoEstimado": tiempo,
        "notaTienda": nota,
    }
    _, payload = compose_event_payload(_envio_cotizado(datos), trato="usted")
    assert esperado in payload["body_text"]
    assert payload["body_text"] == payload["text"]


async def _turno_delivery(claude: Claude, arm: Arm, mensaje: str) -> dict[str, Any]:
    return await turno_con_herramientas(
        gateway=claude,
        arm=arm,  # type: ignore[arg-type]
        settings=AJUSTES,
        tenant_id="t",
        resource_id="wa:+591",
        message_id="m1",
        user_input=mensaje,
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state=None,
    )


async def test_recojo_dicho_en_palabras_no_cae_al_respaldo_por_sin_costo_de_envio() -> None:
    """«Sin costo de envío» y «cuando llegue» son correctos en un recojo: no son promesas."""
    from tests.test_agente_herramientas import herramienta

    arm = ArmDelivery()
    claude = Claude(
        herramienta("pasar_a_recojo", codigo="P-0016"),
        texto(
            "Hecho, su pedido quedó para recojo en tienda, sin costo de envío.\n\n"
            "Cuando llegue a la tienda, solo diga su código."
        ),
    )
    out = await _turno_delivery(claude, arm, "uy esta caro el envio, mejor lo recojo yo")
    assert arm.recojos and arm.recojos[0]["pedido_codigo"] == "P-0016"
    assert "no pude revisar eso" not in out["reply_text"]
    assert "queda para recoger en la tienda" in out["reply_text"]


async def test_si_el_texto_no_pasa_la_revision_tras_una_accion_queda_la_confirmacion() -> None:
    """La acción ya se hizo: el cliente recibe la confirmación del código, no «no pude revisar»."""
    from tests.test_agente_herramientas import herramienta

    arm = ArmDelivery()
    claude = Claude(
        herramienta("pasar_a_recojo", codigo="P-0016"),
        texto("Listo, y le hacemos el delivery gratis a domicilio la próxima vez."),
        texto("Listo, y el delivery a domicilio le sale gratis siempre."),
    )
    out = await _turno_delivery(claude, arm, "mejor lo recojo")
    assert "no pude revisar eso" not in out["reply_text"]
    assert "gratis" not in out["reply_text"]
    assert out["reply_text"].startswith("Listo, su pedido P-0016 queda para recoger en la tienda")


def test_si_el_cliente_eligio_recoger_el_aviso_del_arm_no_se_repite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "secreto-eventos-recojo-123456"
    encolados: list[Any] = []

    class FakeConn:
        async def commit(self) -> None:
            pass

    @asynccontextmanager
    async def fake_db(_s: Any, **_kw: Any):
        yield FakeConn()

    async def fake_true(*_a: Any, **_kw: Any) -> bool:
        return True

    async def fake_conv(*_a: Any, **_kw: Any) -> int:
        return 7

    async def fake_none(*_a: Any, **_kw: Any) -> None:
        return None

    async def fake_enqueue(*_a: Any, **kw: Any) -> int:
        encolados.append(kw)
        return 1

    monkeypatch.setattr(
        arm_events_router,
        "get_settings",
        lambda: Settings(arm_events_secret=secret),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(arm_events_router, "forget_tenant_cache", fake_none)
    monkeypatch.setattr(arm_events_router, "get_db_connection", fake_db)
    monkeypatch.setattr(arm_events_router, "_record", fake_true)
    monkeypatch.setattr(arm_events_router, "_find_conversation", fake_conv)
    monkeypatch.setattr(arm_events_router, "_set_outcome", fake_none)
    monkeypatch.setattr(arm_events_router, "record_arm_notice", fake_none)
    monkeypatch.setattr(arm_events_router.repository, "enqueue_outbox_message", fake_enqueue)

    app = FastAPI()
    app.include_router(arm_events_router.router)
    client = TestClient(app)

    def enviar(origen: str, evento: str) -> dict[str, Any]:
        body = json.dumps(
            {
                "id": evento,
                "tipo": "envio_rechazado",
                "tenantId": "casa-electro-andina-4215",
                "pedidoCodigo": "P-0016",
                "resourceId": "wa:+59170001122",
                "datos": {"origen": origen},
            }
        ).encode("utf-8")
        ts = str(int(time.time()))
        firma = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        resp = client.post(
            "/arm/events",
            content=body,
            headers={
                "X-Arm-Delivery-Id": evento,
                "X-Arm-Timestamp": ts,
                "X-Arm-Signature": f"sha256={firma}",
            },
        )
        return resp.json()

    assert enviar("cliente", "evt_rec_1")["status"] == "already_told"
    assert encolados == []
    # Si lo pasó a recojo una persona desde el panel, el cliente sí tiene que enterarse.
    assert enviar("panel", "evt_rec_2")["status"] == "queued"
    assert len(encolados) == 1


async def test_si_el_texto_no_pasa_la_revision_quedan_las_fichas_una_sola_vez() -> None:
    """Claude inventa un precio dos veces: el cliente recibe la ficha correcta y nada más."""
    from tests.test_agente_herramientas import herramienta

    claude = Claude(
        herramienta("mostrar_productos", ids=["PL-001"]),
        texto("La llave de paso está en Bs 999,00."),
        herramienta("mostrar_productos", ids=["PL-001"]),
        texto("La llave de paso está en Bs 999,00, de verdad."),
    )
    out = await _turno_delivery(claude, ArmDelivery(), "cuanto la llave de paso?")
    assert "no pude revisar eso" not in out["reply_text"]
    assert "999" not in out["reply_text"]
    assert out["reply_text"].count('Llave de paso 1/2"') == 1


def test_pago_aprobado_por_whatsapp_no_pide_telefono() -> None:
    def aviso(resource_id: str) -> str:
        evento = ArmEvent(
            id="e",
            tipo="pago_aprobado",
            tenantId="t",
            pedidoCodigo="P-0021",
            resourceId=resource_id,
            datos={"tipoEntrega": "delivery"},
        )
        return compose_event_message(evento, trato="usted")

    assert "teléfono" not in aviso("wa:+59170001122")
    assert "ubicación" in aviso("wa:+59170001122")
    assert "teléfono de contacto" in aviso("bsuid:abc")


def test_ya_pedido_el_delivery_avisa_al_cliente_y_le_recuerda_cuanto_pagar() -> None:
    def aviso(datos: dict[str, Any]) -> str:
        evento = ArmEvent(
            id="e",
            tipo="delivery_pedido",
            tenantId="t",
            pedidoCodigo="P-0001",
            resourceId="wa:+59170001122",
            datos=datos,
        )
        return compose_event_message(evento, trato="usted")

    directo = aviso(
        {
            "transportista": "Moto Express",
            "tiempoEstimado": "unos 15 minutos",
            "modalidad": "directo",
            "costoEnvioBs": 25,
        }
    )
    assert directo == (
        "Ya pedimos el delivery de su pedido P-0001 con Moto Express. Tiempo estimado: unos 15 "
        "minutos. Recuerde pagarle Bs 25,00 al repartidor. Le avisamos cuando vaya en camino."
    )
    assert "ya está pagado" in aviso({"modalidad": "tienda", "costoEnvioBs": 25})
    assert arm_events_router.TEMPLATE_BY_EVENT["delivery_pedido"] == "delivery_pedido"
