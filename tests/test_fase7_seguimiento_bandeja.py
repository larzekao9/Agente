"""Pruebas de Fase 7: recordatorios, guardas de envío y seguridad de la bandeja ARM."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from nova.arm.schemas import Pedido, Producto
from nova.channel import seguimiento
from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.main import create_app
from nova.security.arm_events_auth import compute_arm_inbox_signature
from tests.apoyo_fusion import ArmFisico, Cliente, Kapso

SECRET = "secreto-fase7-bandeja"


def _firmar(
    method: str, path: str, body: bytes, *, tenant_id: str, secret: str = SECRET
) -> dict[str, str]:
    ts = str(int(time.time()))
    sig = compute_arm_inbox_signature(method, path, body, ts, secret, tenant_id)
    return {
        "Content-Type": "application/json",
        "X-Tenant-Id": tenant_id,
        "X-Arm-Timestamp": ts,
        "X-Arm-Signature": sig,
    }


def _pedido(codigo: str = "P-700", pago: str = "pendiente") -> Pedido:
    return Pedido.model_validate(
        {
            "codigo": codigo,
            "estado": "creado",
            "pedidoEstado": "creado",
            "situacion": "Pendiente de pago",
            "pagoEstado": pago,
            "tipoEntrega": "recojo",
            "zona": None,
            "entrega": "por_preparar",
            "total_bs": 180.0,
            "items": [
                {
                    "productoId": "T-1",
                    "nombre": "Taladro inalámbrico 18V",
                    "cantidad": 1,
                    "precio_unitario_bs": 180.0,
                }
            ],
        }
    )


class ClasificadorFalso:
    def __init__(self, nivel: str = "caliente", despues: bool = False) -> None:
        self.nivel = nivel
        self.despues = despues

    async def chat(self, *_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(
            content=json.dumps(
                {"nivel": self.nivel, "despues": self.despues, "motivo": "Quedó pendiente"}
            )
        )


def _kapso_vacio() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": []}))
    )


@pytest.mark.asyncio
async def test_un_pedido_recibe_un_solo_recordatorio_y_respeta_noche_y_23h() -> None:
    """Un pedido recibe 1 solo recordatorio; de noche y pasadas 23 h no se escribe."""
    cfg = Settings(
        agent_mode="herramientas",
        model_provider="anthropic",
        seguimiento_horas=2.0,
        kapso_api_key="k",  # type: ignore[arg-type]
        kapso_phone_number_id="pn1",
    )
    c = Cliente(cfg)
    await c.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Seg7')")
    # 14:00 hora Bolivia (18:00 UTC)
    ahora = datetime(2026, 12, 28, 18, 0, tzinfo=UTC)
    hace_3h = ahora - timedelta(hours=3)
    try:
        await c.escribe("Quiero comprar un taladro")
        # Simular mensaje recibido hace 3 h y contestado por el agente hace 3 h
        await c.sql(
            "UPDATE conversations SET tenant_id = %s, last_inbound_at = %s WHERE id = %s",
            hace_3h,
            c.conv,
        )
        await c.sql(
            "UPDATE inbox_messages SET tenant_id = %s, status = 'processed', received_at = %s "
            "WHERE conversation_id = %s",
            hace_3h,
            c.conv,
        )
        await c.sql(
            "INSERT INTO outbox_messages (tenant_id, conversation_id, channel, idempotency_key, "
            "delivery_mode, payload_json, status, created_at) "
            "VALUES (%s, %s, 'whatsapp', %s, 'text', '{\"text\":\"Claro\"}'::jsonb, 'sent', %s)",
            c.conv,
            f"out:{uuid.uuid4().hex}",
            hace_3h + timedelta(seconds=5),
        )

        arm = ArmFisico()
        arm.pedidos = [_pedido("P-700")]
        kapso = Kapso()

        # De noche (02:00 Bolivia = 06:00 UTC): no escribe.
        noche = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
        async with _kapso_vacio() as http:
            res_noche = await seguimiento.dar_seguimiento(
                cfg, http=http, gateway=ClasificadorFalso(), arm=arm, adapter=kapso, ahora=noche
            )
        assert res_noche == {}
        assert kapso.enviados == []

        # En horario (14:00 Bolivia): envía 1 solo recordatorio.
        async with _kapso_vacio() as http:
            r1 = await seguimiento.dar_seguimiento(
                cfg, http=http, gateway=ClasificadorFalso(), arm=arm, adapter=kapso, ahora=ahora
            )
            r2 = await seguimiento.dar_seguimiento(
                cfg, http=http, gateway=ClasificadorFalso(), arm=arm, adapter=kapso, ahora=ahora
            )
        assert r1["enviado"] == 1
        assert r2 == {}
        assert len(kapso.enviados) == 1

        # Si pasan más de 23 h: fuera de ventana, no es candidato.
        tarde = hace_3h + timedelta(hours=23, minutes=30)
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            cands = await seguimiento.candidatos(conn, cfg, ahora=tarde, conv=c.conv)
        assert cands == []
    finally:
        await c.limpiar()


@pytest.mark.asyncio
async def test_no_escribe_si_silenciado_tomado_en_revision_o_atendido_en_kapso() -> None:
    """No se escribe si está silenciado, tomado por persona, en revisión o atendido desde Kapso."""
    cfg = Settings(
        agent_mode="herramientas",
        model_provider="anthropic",
        seguimiento_horas=2.0,
        kapso_api_key="k",  # type: ignore[arg-type]
        kapso_phone_number_id="pn1",
    )
    # 1) En revisión -> etapa cerrado, sin mensaje
    arm = ArmFisico()
    arm.pedidos = [_pedido("P-701", pago="por_validar")]
    lead, msg = await seguimiento.preparar(
        ClasificadorFalso(),
        arm,
        tenant_id="default",
        resource_id="wa:59170000001",
        transcript=[{"role": "user", "content": "Ya mandé"}],
        trato="usted",
    )
    assert lead.etapa == "cerrado"
    assert msg is None

    # 2) Silenciado y tomado por persona y atendido en Kapso
    c = Cliente(cfg)
    await c.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'SegGuard')")
    ahora = datetime(2026, 12, 28, 18, 0, tzinfo=UTC)
    hace_3h = ahora - timedelta(hours=3)
    try:
        await c.escribe("Hola")
        await c.sql(
            "UPDATE conversations SET tenant_id = %s, last_inbound_at = %s WHERE id = %s",
            hace_3h,
            c.conv,
        )
        await c.sql(
            "UPDATE inbox_messages SET tenant_id = %s, status = 'processed', received_at = %s "
            "WHERE conversation_id = %s",
            hace_3h,
            c.conv,
        )
        await c.sql(
            "INSERT INTO outbox_messages (tenant_id, conversation_id, channel, idempotency_key, "
            "delivery_mode, payload_json, status, created_at) "
            "VALUES (%s, %s, 'whatsapp', %s, 'text', '{\"text\":\"Hola\"}'::jsonb, 'sent', %s)",
            c.conv,
            f"out:{uuid.uuid4().hex}",
            hace_3h + timedelta(seconds=5),
        )

        # Atendido desde Kapso (outbound no registrado en nuestra outbox)
        def kapso_humano(_r: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "wamid.kapso.humano",
                            "timestamp": str(int((hace_3h + timedelta(minutes=10)).timestamp())),
                            "kapso": {"whatsapp_conversation_id": c.chat},
                        }
                    ]
                },
            )

        async with (
            get_db_connection(cfg, register_pgvector=False) as conn,
            httpx.AsyncClient(transport=httpx.MockTransport(kapso_humano)) as http,
        ):
            filas = await seguimiento.candidatos(conn, cfg, ahora=ahora, conv=c.conv)
            filtradas = await seguimiento.sin_los_de_kapso(conn, cfg, filas, http)
            assert filtradas == []

            # Silenciar -> deja de ser candidato
            assert await seguimiento.silenciar(
                conn, tenant_id=c.tenant, conversation_id=c.conv, silenciado=True, usuario="ana"
            )
            await conn.commit()
            assert await seguimiento.candidatos(conn, cfg, ahora=ahora, conv=c.conv) == []

            # Reanudar pero tomada por persona (status='handoff') -> tampoco es candidato
            await seguimiento.silenciar(
                conn, tenant_id=c.tenant, conversation_id=c.conv, silenciado=False, usuario="ana"
            )
            await conn.commit()
        await c.sql(
            "UPDATE conversations SET status = 'handoff' WHERE tenant_id = %s AND id = %s",
            c.conv,
        )
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            assert await seguimiento.candidatos(conn, cfg, ahora=ahora, conv=c.conv) == []
    finally:
        await c.limpiar()


@pytest.mark.asyncio
async def test_producto_agotado_despues_de_armar_carrito_no_se_manda() -> None:
    """Si un producto del pending_cart se agotó, preparar devuelve mensaje None."""
    arm = ArmFisico()
    arm.catalogo = [
        Producto.model_validate(
            {
                "id": "PL-001",
                "nombre": "Plancha a vapor",
                "categoria": "Hogar",
                "precio_bs": 180.0,
                "stock": 0,
                "descripcion": "Vapor",
                "marca": "",
                "precio_mayoreo_desde_unidades": 0,
                "atributos": {},
            }
        )
    ]
    cart = {
        "lineas": [{"id": "PL-001", "nombre": "Plancha a vapor", "cantidad": 1, "precio": 180.0}]
    }
    lead, msg = await seguimiento.preparar(
        ClasificadorFalso("caliente"),
        arm,
        tenant_id="default",
        resource_id="wa:59170000001",
        transcript=[{"role": "user", "content": "Quiero una plancha"}],
        trato="usted",
        pending_cart=cart,
    )
    assert lead.etapa == "a_medias"
    assert msg is None


@pytest.mark.asyncio
async def test_ruta_recordatorio_y_salida_media_rechazan_firma_invalida_y_otro_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /recordatorio rechaza firma inválida y otro tenant; media/salida/<id> ajeno da 404."""
    cfg = Settings(
        nova_env="development",
        arm_events_secret=SECRET,  # type: ignore[arg-type]
    )
    monkeypatch.setattr("nova.channel.arm_inbox_router.get_settings", lambda: cfg)
    client = TestClient(create_app(cfg))

    c = Cliente(cfg)
    await c.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'TenantA')")
    try:
        await c.escribe("Hola")
        # Insertar un QR saliente en TenantA
        rows = await c.sql(
            "INSERT INTO outbox_messages (tenant_id, conversation_id, channel, idempotency_key, "
            "delivery_mode, payload_json, status) "
            "VALUES (%s, %s, 'whatsapp', %s, 'image', "
            '\'{"image_base64":"iVBORw0KGgo=","mime_type":"image/png"}\'::jsonb, \'sent\') '
            "RETURNING id",
            c.conv,
            f"qr:{uuid.uuid4().hex}",
        )
        outbox_id = rows[0]["id"]

        # 1) Firma inválida en /recordatorio -> 401
        path_rec = f"/arm/bandeja/conversaciones/{c.conv}/recordatorio"
        body = json.dumps({"usuario": "ana", "accion": "silenciar"}).encode()
        r_bad = client.post(
            path_rec,
            content=body,
            headers=_firmar("POST", path_rec, body, tenant_id=c.tenant, secret="otro-secreto"),
        )
        assert r_bad.status_code == 401

        # 2) X-Tenant-Id de otro negocio en /recordatorio -> 404
        r_other = client.post(
            path_rec,
            content=body,
            headers=_firmar("POST", path_rec, body, tenant_id="otro-negocio"),
        )
        assert r_other.status_code == 404

        # 3) GET /media/salida/<id> del dueño -> 200; de otro negocio -> 404
        path_media = f"/arm/bandeja/media/salida/{outbox_id}"
        r_ok = client.get(
            path_media,
            headers=_firmar("GET", path_media, b"", tenant_id=c.tenant),
        )
        assert r_ok.status_code == 200
        assert r_ok.headers["content-type"] == "image/png"

        r_ajeno = client.get(
            path_media,
            headers=_firmar("GET", path_media, b"", tenant_id="otro-negocio"),
        )
        assert r_ajeno.status_code == 404
    finally:
        await c.limpiar()
