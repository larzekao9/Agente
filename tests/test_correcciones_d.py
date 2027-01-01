"""Pruebas de regresión para el bloque D de CORRECCIONES.md (D1, D3, D4, D5, D7 Nova)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from nova.channel import kapso_plataforma, negocios, repository
from nova.channel.models import CustomerIdentity
from nova.channel.negocios import Registro
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.main import create_app
from nova.security.arm_events_auth import compute_arm_inbox_signature


def _headers_arm(
    method: str, path: str, body: bytes, tenant_id: str, secret: str
) -> dict[str, str]:
    ts = str(int(time.time()))
    sig = compute_arm_inbox_signature(method, path, body, ts, secret, tenant_id)
    return {
        "X-Tenant-Id": tenant_id,
        "X-Arm-Timestamp": ts,
        "X-Arm-Signature": sig,
        "Content-Type": "application/json",
    }


def _sign_kapso(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# D1. Chats muestra «tomada» con «Celular del negocio» cuando hay pausa_dueno
# ---------------------------------------------------------------------------


async def test_d1_chats_muestra_pausa_dueno_filtro_y_devolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "secreto-d1-prueba-32-caracteres!!"
    tid = f"t_d1_{uuid.uuid4().hex[:6]}"
    cfg: Settings = get_settings().model_copy(
        update={
            "arm_events_secret": SecretStr(secret),
            "nova_default_tenant_id": tid,
        }
    )
    monkeypatch.setattr("nova.channel.arm_inbox_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

    hasta = datetime.now(UTC) + timedelta(hours=3)
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tid, "Tienda D1"),
            )
        cust_id = await repository.upsert_customer(
            conn,
            tenant_id=tid,
            identity=CustomerIdentity(phone_number="+59172222333", display_name="Carlos"),
        )
        conv_id = await repository.upsert_conversation(
            conn,
            tenant_id=tid,
            customer_id=cust_id,
            channel="whatsapp",
            external_conversation_id=f"conv-d1-{uuid.uuid4().hex[:6]}",
            last_inbound_at=datetime.now(UTC),
        )
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO pausas_dueno (tenant_id, conversation_id, hasta)
                VALUES (%s, %s, %s)
                """,
                (tid, conv_id, hasta),
            )
        await conn.commit()

    app = create_app(cfg)
    client = TestClient(app)

    # 1) Lista de chats muestra tomada por "Celular del negocio" y pausaHasta
    r_list = client.get(
        "/arm/bandeja/conversaciones",
        headers=_headers_arm("GET", "/arm/bandeja/conversaciones", b"", tid, secret),
    )
    assert r_list.status_code == 200
    convs = r_list.json()["conversaciones"]
    assert len(convs) == 1
    assert convs[0]["estado"] == "tomada"
    assert convs[0]["tomadaPor"] == "Celular del negocio"
    assert convs[0].get("pausaHasta")

    # 2) Filtro estado=tomada la incluye; estado=agente la excluye
    r_tom = client.get(
        "/arm/bandeja/conversaciones?estado=tomada",
        headers=_headers_arm("GET", "/arm/bandeja/conversaciones?estado=tomada", b"", tid, secret),
    )
    assert len(r_tom.json()["conversaciones"]) == 1
    r_ag = client.get(
        "/arm/bandeja/conversaciones?estado=agente",
        headers=_headers_arm("GET", "/arm/bandeja/conversaciones?estado=agente", b"", tid, secret),
    )
    assert len(r_ag.json()["conversaciones"]) == 0

    # 3) Detalle también muestra tomada por "Celular del negocio" y pausaHasta
    path_msg = f"/arm/bandeja/conversaciones/{conv_id}/mensajes"
    r_msg = client.get(path_msg, headers=_headers_arm("GET", path_msg, b"", tid, secret))
    assert r_msg.status_code == 200
    c_det = r_msg.json()["conversacion"]
    assert c_det["estado"] == "tomada"
    assert c_det["tomadaPor"] == "Celular del negocio"
    assert c_det.get("pausaHasta")

    # 4) «Devolver al agente» borra la pausa y vuelve a estado=agente
    path_dev = f"/arm/bandeja/conversaciones/{conv_id}/devolver"
    b_dev = json.dumps({"usuario": "dueno"}).encode()
    r_dev = client.post(
        path_dev, content=b_dev, headers=_headers_arm("POST", path_dev, b_dev, tid, secret)
    )
    assert r_dev.status_code == 200
    r_msg2 = client.get(path_msg, headers=_headers_arm("GET", path_msg, b"", tid, secret))
    assert r_msg2.json()["conversacion"]["estado"] == "agente"


# ---------------------------------------------------------------------------
# D3 + D4 + D5. Kapso proyecto: borrar viejo no desconecta nuevo, offboarded/
# reconnected, borrar enlace usado, actualizar webhook existente y query param
# ---------------------------------------------------------------------------


async def test_d3_d4_d5_kapso_plataforma_eventos_enlace_y_webhook() -> None:
    wh_secret = "wh-secret-d345-32-caracteres!!"
    tid = f"t_d345_{uuid.uuid4().hex[:6]}"
    cust_kapso = f"cust_{uuid.uuid4().hex[:8]}"
    cfg: Settings = get_settings().model_copy(
        update={
            "kapso_api_key": SecretStr("kapso-key-d345"),
            "kapso_api_base_url": "https://kapso.fake.test",
            "kapso_webhook_secret": SecretStr(wh_secret),
            "nova_url_publica": "https://nova.test",
        }
    )

    llamadas: list[tuple[str, str, dict[str, Any] | None]] = []

    def _kapso_handler(request: httpx.Request) -> httpx.Response:
        body_json = json.loads(request.content.decode()) if request.content else None
        llamadas.append((request.method, str(request.url), body_json))
        path = request.url.path
        if request.method == "GET" and path.endswith("/whatsapp/phone_numbers"):
            # D5: debe pedir con ?phone_number_id=...
            pn = request.url.params.get("phone_number_id")
            if pn == "PN_NUEVO":
                return httpx.Response(
                    200,
                    json={"data": [{"id": "PN_NUEVO", "display_phone_number": "+591 700-99999"}]},
                )
            return httpx.Response(200, json={"data": []})
        if request.method == "GET" and "/webhooks" in path:
            # D5: webhook existente sin whatsapp.message.sent y active=False
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "wh_existente_1",
                            "url": "https://nova.test/webhooks/kapso",
                            "events": ["whatsapp.message.received"],
                            "active": False,
                        }
                    ]
                },
            )
        if request.method == "PATCH" and "/webhooks/wh_existente_1" in path:
            return httpx.Response(200, json={"data": {"id": "wh_existente_1"}})
        return httpx.Response(200, json={"data": {}})

    prev = negocios.registro()
    try:
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (tid, "Negocio D345"),
                )
                await cur.execute(
                    """
                    INSERT INTO canales_negocio (
                        tenant_id, tipo, proveedor, customer_id, external_id, estado,
                        enlace_url, enlace_expira_en
                    )
                    VALUES (%s, 'whatsapp', 'kapso', %s, 'PN_NUEVO', 'conectando',
                            'https://kapso.link/usado', NOW() + interval '12 hours')
                    """,
                    (tid, cust_kapso),
                )
            await conn.commit()

        async with httpx.AsyncClient(transport=httpx.MockTransport(_kapso_handler)) as http:
            # 1) D5 + D4: conectar PN_NUEVO debe pedir ?phone_number_id=PN_NUEVO,
            # actualizar (PATCH) el webhook existente con whatsapp.message.sent + active=True,
            # y borrar enlace_url / enlace_expira_en.
            res_cre = await kapso_plataforma.procesar_evento_proyecto(
                cfg,
                event="whatsapp.phone_number.created",
                payload={"data": {"phone_number_id": "PN_NUEVO", "customer": {"id": cust_kapso}}},
                http_client=http,
            )
            assert res_cre["estado"] == "conectado"

            get_nums = [u for m, u, _ in llamadas if m == "GET" and "/whatsapp/phone_numbers" in u]
            assert any("phone_number_id=PN_NUEVO" in u for u in get_nums), (
                f"Debe consultar con ?phone_number_id=PN_NUEVO, llamadas: {get_nums}"
            )
            patches = [(u, b) for m, u, b in llamadas if m == "PATCH" and "wh_existente_1" in u]
            assert len(patches) >= 1, "Debe actualizar con PATCH el webhook existente incompleto"
            wh_body = (patches[0][1] or {}).get("whatsapp_webhook", {})
            assert "whatsapp.message.sent" in (wh_body.get("events") or [])
            assert wh_body.get("active") is True

            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT estado, external_id, enlace_url, enlace_expira_en "
                    "FROM canales_negocio WHERE tenant_id = %s",
                    (tid,),
                )
                fila = await cur.fetchone()
                assert fila is not None
                assert fila["estado"] == "conectado"
                assert fila["enlace_url"] is None, "D4: enlace_url debe limpiarse al conectar"
                assert fila["enlace_expira_en"] is None

            # 2) D3: deleted de PN_VIEJO con el mismo customer_id NO debe desconectar PN_NUEVO
            res_old = await kapso_plataforma.procesar_evento_proyecto(
                cfg,
                event="whatsapp.phone_number.deleted",
                payload={"data": {"phone_number_id": "PN_VIEJO", "customer": {"id": cust_kapso}}},
                http_client=http,
            )
            assert res_old["status"] == "ignored"
            assert negocios.registro().canales.get("PN_NUEVO") == tid

            # 3) D3: offboarded de PN_NUEVO SÍ lo desconecta
            res_off = await kapso_plataforma.procesar_evento_proyecto(
                cfg,
                event="whatsapp.phone_number.offboarded",
                payload={"data": {"phone_number_id": "PN_NUEVO", "customer": {"id": cust_kapso}}},
                http_client=http,
            )
            assert res_off["status"] == "disconnected"
            assert "PN_NUEVO" not in negocios.registro().canales

            # 4) D3: reconnected de PN_NUEVO busca por customer_id, asegura webhook y reconecta
            res_rec = await kapso_plataforma.procesar_evento_proyecto(
                cfg,
                event="whatsapp.phone_number.reconnected",
                payload={"data": {"phone_number_id": "PN_NUEVO", "customer": {"id": cust_kapso}}},
                http_client=http,
            )
            assert res_rec["estado"] == "conectado"
            assert negocios.registro().canales.get("PN_NUEVO") == tid
    finally:
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM canales_negocio WHERE tenant_id = %s", (tid,))
            await conn.commit()
        negocios.fijar_registro(prev)


# ---------------------------------------------------------------------------
# D7 (Nova). resumen informa conectado para número de entorno y sin costo_whatsapp_usd=0
# ---------------------------------------------------------------------------


async def test_d7_resumen_env_conectado_y_costo_whatsapp_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "secreto-d7-prueba-32-caracteres!!"
    tid = f"t_d7_{uuid.uuid4().hex[:6]}"
    cfg: Settings = get_settings().model_copy(
        update={
            "arm_events_secret": SecretStr(secret),
            "nova_default_tenant_id": tid,
            "kapso_phone_number_id": "PN_ENV_DEFAULT",
        }
    )
    monkeypatch.setattr("nova.channel.arm_plataforma_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

    async with get_db_connection(cfg, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tid, "Dueño Env"),
            )
        await conn.commit()

    prev = negocios.registro()
    try:
        negocios.fijar_registro(Registro())
        app = create_app(cfg)
        client = TestClient(app)
        body = b"{}"
        r = client.post(
            "/arm/plataforma/resumen",
            content=body,
            headers=_headers_arm("POST", "/arm/plataforma/resumen", body, "_plataforma", secret),
        )
        assert r.status_code == 200
        info = r.json()["negocios"][tid]
        assert info["canal_estado"] == "conectado", (
            f"Número de entorno debe reportarse conectado en resumen, fue: {info['canal_estado']}"
        )
        assert info["numero_visible"] == "PN_ENV_DEFAULT"
        assert info.get("costo_whatsapp_usd") is None, (
            f"costo_whatsapp_usd no debe inventar 0.0, fue: {info.get('costo_whatsapp_usd')}"
        )
    finally:
        negocios.fijar_registro(prev)
