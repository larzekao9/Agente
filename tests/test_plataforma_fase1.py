"""Pruebas de Fase 1: registro multi-negocio, BSUID, eco del dueño, modos e identidad estable."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection


def _sign(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_vector_credencial_arm() -> None:
    from nova.channel.negocios import calcular_clave_arm

    clave = calcular_clave_arm("secreto-de-prueba-de-32-caracteres!!", "demo-1", 1)
    assert clave == "arm_plt_1e32f3fc7d20631b55cf0a1b5e402805285fbc912b0727bdc326042871596834"


async def test_kapso_adapter_envia_bsuid_con_recipient_y_telefono_con_to() -> None:
    from nova.channel.kapso_adapter import KapsoAdapter
    from nova.channel.models import InteractiveButton, InteractiveListRow, InteractiveListSection

    enviados: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        enviados.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

    cfg = get_settings().model_copy(
        update={
            "kapso_api_base_url": "https://api.kapso.ai",
            "kapso_phone_number_id": "12345",
            "kapso_api_key": SecretStr("k-test"),
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = KapsoAdapter(cfg, client=client)
        await adapter.send_text("+59170012345", "hola")
        await adapter.send_text("BSUID_ABC_123", "hola sin tel")
        await adapter.send_image("BSUID_ABC_123", image_url="https://example.com/a.png")
        await adapter.send_buttons(
            "BSUID_ABC_123", "elige", [InteractiveButton(id="1", title="Si")]
        )
        await adapter.send_list(
            "BSUID_ABC_123",
            "elige",
            "Ver",
            [InteractiveListSection(title="S", rows=[InteractiveListRow(id="1", title="A")])],
        )
        await adapter.send_template("BSUID_ABC_123", "tpl")

    assert enviados[0]["to"] == "+59170012345"
    assert "recipient" not in enviados[0]
    for payload in enviados[1:]:
        assert payload["recipient"] == "BSUID_ABC_123"
        assert "to" not in payload


async def test_kapso_adapter_simulador_siempre_usa_to() -> None:
    from nova.channel.kapso_adapter import KapsoAdapter

    enviados: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        enviados.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

    cfg = get_settings().model_copy(
        update={
            "kapso_api_base_url": "http://localhost:8000/sim/kapso",
            "kapso_phone_number_id": "12345",
            "kapso_api_key": SecretStr("k-test"),
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = KapsoAdapter(cfg, client=client)
        await adapter.send_text("BSUID_ABC_123", "hola sim")
    assert enviados[0]["to"] == "BSUID_ABC_123"


def test_numero_desconocido_con_canales_no_cae_en_default() -> None:
    from nova.channel import tenants
    from nova.channel.negocios import (
        AjustesAgente,
        AjustesNegocio,
        CanalNegocio,
        Registro,
        fijar_registro,
    )

    cfg = get_settings().model_copy(
        update={
            "nova_default_tenant_id": "default",
            "kapso_phone_number_id": "",
            "nova_whatsapp_numbers": SecretStr(""),
            "arm_events_secret": SecretStr("secreto-de-prueba-de-32-caracteres!!"),
        }
    )
    try:
        # Sin canales registrados -> default
        fijar_registro(Registro())
        assert tenants.tenant_for_payload(cfg, {"phone_number_id": "999"}) == "default"

        # Con canales registrados -> número desconocido devuelve None
        aj_a = AjustesNegocio(
            version=1,
            nombre="Tienda A",
            credencial_version=1,
            agente=AjustesAgente(nombre="Sofía", trato="tu", indicaciones="Sin delivery lunes"),
        )
        aj_b = AjustesNegocio(
            version=1,
            nombre="Tienda B",
            credencial_version=1,
            agente=AjustesAgente(nombre="Mateo", trato="usted", indicaciones="Solo recojo"),
        )
        canal_a = CanalNegocio(tenant_id="demo-1", external_id="PN_A", estado="conectado")
        canal_b = CanalNegocio(tenant_id="demo-2", external_id="PN_B", estado="conectado")
        fijar_registro(
            Registro(
                canales={"PN_A": "demo-1", "PN_B": "demo-2"},
                por_tenant={"demo-1": (aj_a, canal_a), "demo-2": (aj_b, canal_b)},
            )
        )
        assert tenants.tenant_for_payload(cfg, {"phone_number_id": "PN_A"}) == "demo-1"
        assert tenants.tenant_for_payload(cfg, {"phone_number_id": "PN_B"}) == "demo-2"
        assert tenants.tenant_for_payload(cfg, {"phone_number_id": "DESCONOCIDO"}) is None

        # Dos negocios con distinto trato, nombre e indicaciones a la vez
        sa = tenants.settings_for_tenant(cfg, "demo-1")
        sb = tenants.settings_for_tenant(cfg, "demo-2")
        assert sa.agent_trato == "tu"
        assert sa.agente_nombre == "Sofía"
        assert sa.agente_indicaciones == "Sin delivery lunes"
        assert sa.kapso_phone_number_id == "PN_A"
        assert sb.agent_trato == "usted"
        assert sb.agente_nombre == "Mateo"
        assert sb.agente_indicaciones == "Solo recojo"
        assert sb.kapso_phone_number_id == "PN_B"

        # Clave calculada del ARM
        assert (
            tenants.arm_key_for_tenant(cfg, "demo-1")
            == "arm_plt_1e32f3fc7d20631b55cf0a1b5e402805285fbc912b0727bdc326042871596834"
        )
    finally:
        fijar_registro(Registro())


def test_modo_del_negocio_todas_las_reglas() -> None:
    from nova.channel.negocios import AjustesAgente, AjustesNegocio, modo_del_negocio

    # Lunes 2026-12-28 10:00 America/La_Paz (UTC-4 => 14:00 UTC)
    lunes_abierto = datetime(2026, 12, 28, 14, 0, tzinfo=UTC)
    lunes_cerrado = datetime(2026, 12, 28, 22, 30, tzinfo=UTC)  # 18:30 exacto = cerrado
    domingo = datetime(2026, 12, 27, 14, 0, tzinfo=UTC)

    base = AjustesNegocio(
        version=1,
        nombre="Casa",
        servicio="activo",
        zona_horaria="America/La_Paz",
        horario={"lunes": [{"desde": "08:00", "hasta": "18:30"}], "domingo": []},
        limite_conversaciones=100,
        agente=AjustesAgente(encendido=True, atiende="siempre"),
    )

    # 1. Sin ajustes -> normal
    assert modo_del_negocio(None, False, lunes_abierto, 0) == "normal"
    # 2. Pausa general o suspendido -> personas
    assert modo_del_negocio(base, True, lunes_abierto, 0) == "personas"
    susp = base.model_copy(update={"servicio": "suspendido"})
    assert modo_del_negocio(susp, False, lunes_abierto, 0) == "personas"
    # 3. Apagado -> silencio
    apagado = base.model_copy(
        update={"agente": base.agente.model_copy(update={"encendido": False})}
    )
    assert modo_del_negocio(apagado, False, lunes_abierto, 0) == "silencio"
    # 4. Fuera de horario
    fuera = base.model_copy(
        update={"agente": base.agente.model_copy(update={"atiende": "fuera_de_horario"})}
    )
    assert modo_del_negocio(fuera, False, lunes_abierto, 0) == "silencio"
    assert modo_del_negocio(fuera, False, lunes_cerrado, 0) == "normal"
    assert modo_del_negocio(fuera, False, domingo, 0) == "normal"
    # 5. Consumo >= límite * 1.10 en conversación nueva del día
    assert modo_del_negocio(base, False, lunes_abierto, 110, es_nueva_hoy=True) == "personas"
    assert modo_del_negocio(base, False, lunes_abierto, 110, es_nueva_hoy=False) == "normal"
    assert modo_del_negocio(base, False, lunes_abierto, 109, es_nueva_hoy=True) == "normal"
    # 6. Otro caso -> normal
    assert modo_del_negocio(base, False, lunes_abierto, 50) == "normal"


async def test_identidad_arm_estable_y_fusion() -> None:
    from nova.arm.identidad import resolver_resource_id
    from nova.channel import repository
    from nova.channel.models import CustomerIdentity

    cfg = get_settings()
    tenant = "t_identidad_test"
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tenant, "Test Identidad"),
            )
        # 1. Empieza sin teléfono (solo BSUID)
        cid = await repository.upsert_customer(
            conn,
            tenant_id=tenant,
            identity=CustomerIdentity(business_scoped_user_id="BSUID_100"),
        )
        rid1 = await resolver_resource_id(
            conn,
            tenant_id=tenant,
            customer_id=cid,
            phone_number=None,
            business_scoped_user_id="BSUID_100",
        )
        assert rid1 == "bsuid:BSUID_100"

        # 2. Luego aparece su teléfono -> conserva bsuid:BSUID_100
        await repository.upsert_customer(
            conn,
            tenant_id=tenant,
            identity=CustomerIdentity(
                business_scoped_user_id="BSUID_100", phone_number="+59171112222"
            ),
        )
        rid2 = await resolver_resource_id(
            conn,
            tenant_id=tenant,
            customer_id=cid,
            phone_number="+59171112222",
            business_scoped_user_id="BSUID_100",
        )
        assert rid2 == "bsuid:BSUID_100"

        # 3. Fusión: solo `se_va` tiene identidad_arm -> pasa a `queda`
        c_tel = await repository.upsert_customer(
            conn, tenant_id=tenant, identity=CustomerIdentity(phone_number="+59172223333")
        )
        c_bsuid = await repository.upsert_customer(
            conn, tenant_id=tenant, identity=CustomerIdentity(business_scoped_user_id="BSUID_200")
        )
        await resolver_resource_id(
            conn,
            tenant_id=tenant,
            customer_id=c_bsuid,
            phone_number=None,
            business_scoped_user_id="BSUID_200",
        )
        ok = await repository.fusionar_clientes(conn, tenant_id=tenant, queda=c_tel, se_va=c_bsuid)
        assert ok is True
        rid_post = await resolver_resource_id(
            conn,
            tenant_id=tenant,
            customer_id=c_tel,
            phone_number="+59172223333",
            business_scoped_user_id="BSUID_200",
        )
        assert rid_post == "bsuid:BSUID_200"
        await conn.rollback()


async def test_eco_dueno_y_history_sync_en_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    from nova.channel import dispatcher
    from nova.main import create_app
    from nova.security.handoff import (
        estado_handoff,
        pausada_por_dueno,
        resume_conversation_from_handoff,
    )

    secret = "whsec_eco_dueno_test"
    cfg: Settings = get_settings().model_copy(
        update={
            "kapso_webhook_secret": SecretStr(secret),
            "nova_default_tenant_id": "t_eco_test",
            "kapso_api_key": SecretStr(""),
        }
    )
    monkeypatch.setattr("nova.channel.webhook_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                ("t_eco_test", "Tienda Eco"),
            )
        await conn.commit()

    app = create_app(cfg)
    client = TestClient(app)

    # 1. history_sync se ignora sin guardar nada
    hist_payload = {
        "message": {
            "id": "wamid.hist1",
            "from": "59170000001",
            "type": "text",
            "text": {"body": "mensaje viejo"},
            "kapso": {"direction": "inbound", "origin": "history_sync"},
        },
        "conversation": {"id": "conv_hist_1", "phone_number": "59170000001"},
    }
    raw_h = json.dumps(hist_payload).encode()
    r_h = client.post(
        "/webhooks/kapso",
        content=raw_h,
        headers={
            "X-Webhook-Signature": _sign(raw_h, secret),
            "X-Webhook-Event": "whatsapp.message.received",
            "X-Idempotency-Key": "hist-1",
        },
    )
    assert r_h.status_code == 200
    assert r_h.json()["status"] == "history_ignored"

    # 2. Eco del dueño desde celular (business_app): identidad sale de conversation, no message.from
    ahora_ts = int(datetime.now(UTC).timestamp())
    eco_payload = {
        "message": {
            "id": "wamid.eco1",
            "from": "59199999999",  # número del NEGOCIO, NO del cliente
            "type": "text",
            "timestamp": str(ahora_ts),
            "text": {"body": "Hola, yo te atiendo"},
            "kapso": {"direction": "outbound", "origin": "business_app"},
        },
        "conversation": {"id": "conv_eco_1", "phone_number": "+59170001111"},
    }
    raw_e = json.dumps(eco_payload).encode()
    r_e = client.post(
        "/webhooks/kapso",
        content=raw_e,
        headers={
            "X-Webhook-Signature": _sign(raw_e, secret),
            "X-Webhook-Event": "whatsapp.message.sent",
            "X-Idempotency-Key": "eco-1",
        },
    )
    assert r_e.status_code == 200
    assert r_e.json()["status"] == "owner_reply"

    # Repetido -> idempotente
    r_e2 = client.post(
        "/webhooks/kapso",
        content=raw_e,
        headers={
            "X-Webhook-Signature": _sign(raw_e, secret),
            "X-Webhook-Event": "whatsapp.message.sent",
            "X-Idempotency-Key": "eco-1",
        },
    )
    assert r_e2.status_code == 200

    # Fuera de orden (timestamp anterior) no acorta `hasta`
    viejo_payload = {
        **eco_payload,
        "message": {
            **eco_payload["message"],
            "id": "wamid.eco0",
            "timestamp": str(ahora_ts - 7200),
            "text": {"body": "antes"},
        },
    }
    raw_v = json.dumps(viejo_payload).encode()
    client.post(
        "/webhooks/kapso",
        content=raw_v,
        headers={
            "X-Webhook-Signature": _sign(raw_v, secret),
            "X-Webhook-Event": "whatsapp.message.sent",
            "X-Idempotency-Key": "eco-0",
        },
    )

    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, last_inbound_at, customer_id FROM conversations "
                "WHERE tenant_id = %s AND external_conversation_id = %s",
                ("t_eco_test", "conv_eco_1"),
            )
            conv = await cur.fetchone()
            assert conv is not None
            # No adelantó last_inbound_at
            assert conv["last_inbound_at"] is None
            conv_id = int(conv["id"])

            await cur.execute(
                "SELECT phone_number FROM customers WHERE id = %s", (conv["customer_id"],)
            )
            cust = await cur.fetchone()
            assert cust is not None
            assert cust["phone_number"] == "+59170001111"

            await cur.execute(
                "SELECT count(*) AS n FROM outbox_messages WHERE tenant_id = %s "
                "AND conversation_id = %s AND external_message_id = 'wamid.eco1'",
                ("t_eco_test", conv_id),
            )
            assert int((await cur.fetchone() or {})["n"]) == 1

        hasta = await pausada_por_dueno(conn, tenant_id="t_eco_test", conversation_id=conv_id)
        assert hasta is not None
        assert hasta > datetime.now(UTC) + timedelta(hours=3, minutes=50)

        est = await estado_handoff(conn, tenant_id="t_eco_test", conversation_id=conv_id)
        assert est.estado == "tomada"
        assert est.tomada_por == "Celular del negocio"

        # Devolver al agente borra la pausa
        await resume_conversation_from_handoff(
            conn,
            tenant_id="t_eco_test",
            conversation_id=conv_id,
            actor_username="dueno",
            actor_role="supervisor",
        )
        assert (
            await pausada_por_dueno(conn, tenant_id="t_eco_test", conversation_id=conv_id) is None
        )
        await conn.commit()

    # Durante un turno: si el dueño contesta mientras piensa, no encola salvo que escribió en ARM
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO inbox_messages (tenant_id, conversation_id, customer_id, channel, "
                "external_message_id, idempotency_key, message_type, text_body, raw_payload, "
                "received_at, status) "
                "VALUES (%s, %s, %s, 'whatsapp', 'm_in_1', 'ik_in_1', 'text', 'hola', "
                "'{}'::jsonb, now(), 'pending')",
                ("t_eco_test", conv_id, conv["customer_id"]),
            )
        await conn.commit()

        async def handler_sin_escritura(_cid: int, _batch: list[dict[str, Any]]) -> dict[str, Any]:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO pausas_dueno (conversation_id, tenant_id, hasta) "
                    "VALUES (%s, %s, now() + interval '4 hours') "
                    "ON CONFLICT (conversation_id) DO UPDATE SET hasta = EXCLUDED.hasta",
                    (conv_id, "t_eco_test"),
                )
            return {"delivery_mode": "text", "payload": {"text": "respuesta IA"}}

        out_id = await dispatcher.process_conversation_inbox(
            conn, tenant_id="t_eco_test", conversation_db_id=conv_id, handler=handler_sin_escritura
        )
        assert out_id is None
        await conn.commit()

        # Ahora con escritura en ARM -> sí encola para que el cliente sepa
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM pausas_dueno WHERE conversation_id = %s", (conv_id,))
            await cur.execute(
                "INSERT INTO inbox_messages (tenant_id, conversation_id, customer_id, channel, "
                "external_message_id, idempotency_key, message_type, text_body, raw_payload, "
                "received_at, status) "
                "VALUES (%s, %s, %s, 'whatsapp', 'm_in_2', 'ik_in_2', 'text', 'si', "
                "'{}'::jsonb, now(), 'pending')",
                ("t_eco_test", conv_id, conv["customer_id"]),
            )
        await conn.commit()

        async def handler_con_escritura(_cid: int, _batch: list[dict[str, Any]]) -> dict[str, Any]:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO pausas_dueno (conversation_id, tenant_id, hasta) "
                    "VALUES (%s, %s, now() + interval '4 hours') "
                    "ON CONFLICT (conversation_id) DO UPDATE SET hasta = EXCLUDED.hasta",
                    (conv_id, "t_eco_test"),
                )
            return {
                "delivery_mode": "text",
                "payload": {"text": "Pedido P-1 creado"},
                "escribio_arm": True,
            }

        out_id2 = await dispatcher.process_conversation_inbox(
            conn, tenant_id="t_eco_test", conversation_db_id=conv_id, handler=handler_con_escritura
        )
        assert out_id2 is not None
        await conn.commit()
