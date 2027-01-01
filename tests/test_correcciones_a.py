"""Pruebas de regresión para el bloque A de CORRECCIONES.md (A1–A5)."""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from pydantic import SecretStr

from nova.channel import negocios, repository, seguimiento, tenants
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.models import CustomerIdentity
from nova.channel.negocios import AjustesAgente, AjustesNegocio, CanalNegocio, Registro
from nova.channel.outbox_worker import flush_outbox
from nova.channel.webhook_router import _mostrar_escribiendo
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.main import create_app
from nova.orchestration.turn_service import process_conversation_turn
from nova.security.arm_events_auth import compute_arm_inbox_signature
from nova.security.handoff import resume_conversation_from_handoff

NOVA_ROOT = Path(__file__).resolve().parents[1]


def _base_pg_url() -> str:
    return os.environ.get(
        "DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/nova_agente_test"
    )


def _url_con_db(url: str, db_name: str) -> str:
    base = url.rsplit("/", 1)[0]
    return f"{base}/{db_name}"


def _admin_url(url: str) -> str:
    return _url_con_db(url, "postgres")


class _FakeGatewaySimple:
    async def chat(self, *_args: Any, **_kwargs: Any) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            content=json.dumps({"nivel": "tibio", "despues": False, "motivo": "Preguntó precio"}),
            prompt_tokens=10,
            completion_tokens=10,
            model_used="fake",
        )

    async def tool_turn(self, *_args: Any, **_kwargs: Any) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="Hola, ¿en qué le ayudo?")],
            stop_reason="end_turn",
            prompt_tokens=10,
            completion_tokens=10,
            model_used="fake",
        )


class _FakeArmSimple:
    async def get_business_info(self, **_kwargs: Any) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(nombre="Tienda Test", rubro="ferretería", qr=None, metodosPago=[])

    async def get_customer_order(self, **_kwargs: Any) -> list[Any]:
        return []

    async def search_catalog(self, **_kwargs: Any) -> list[Any]:
        return []


class _FakeAdapter:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_text(self, recipient: str, text: str) -> str:
        self.sent.append({"recipient": recipient, "text": text})
        return f"wamid.fake.{len(self.sent)}"

    async def send_buttons(self, recipient: str, body_text: str, buttons: Any, **_kw: Any) -> str:
        self.sent.append({"recipient": recipient, "text": body_text})
        return f"wamid.fake.{len(self.sent)}"

    async def send_image(self, recipient: str, **_kw: Any) -> str:
        self.sent.append({"recipient": recipient, "text": "image"})
        return f"wamid.fake.{len(self.sent)}"

    async def send_template(self, recipient: str, template_name: str, **_kw: Any) -> str:
        self.sent.append({"recipient": recipient, "template": template_name})
        return f"wamid.fake.{len(self.sent)}"


# ---------------------------------------------------------------------------
# A1. Base migrada solo hasta 016_human_inbox (sin tablas de plataforma)
# ---------------------------------------------------------------------------


async def test_a1_base_en_016_sin_tablas_plataforma_funciona_completo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Con la base solo en 016_human_inbox, turno, bandeja, devolver y fusión no fallan."""
    base_url = _base_pg_url()
    temp_db = f"nova_a1_{uuid.uuid4().hex[:8]}"
    temp_url = _url_con_db(base_url, temp_db)

    with psycopg.connect(_admin_url(base_url), autocommit=True) as admin_conn:
        admin_conn.execute(f'CREATE DATABASE "{temp_db}"')

    try:
        env = {**os.environ, "DATABASE_URL": temp_url}
        proc = subprocess.run(
            ["uv", "run", "alembic", "upgrade", "016_human_inbox"],
            cwd=str(NOVA_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"alembic 016 falló: {proc.stderr}"

        secret = "secreto-de-prueba-a1-32-caracteres!!"
        cfg: Settings = get_settings().model_copy(
            update={
                "database_url": temp_url,
                "arm_events_secret": SecretStr(secret),
                "nova_default_tenant_id": "t_016",
                "kapso_phone_number_id": "PN_016",
                "kapso_api_key": SecretStr(""),
                "memoria_vectorial": False,
            }
        )
        negocios.fijar_registro(Registro())
        monkeypatch.setattr("nova.channel.arm_inbox_router.get_settings", lambda: cfg)
        monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
        monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

        # Sembrar tenant, cliente y mensaje entrante
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    ("t_016", "Tienda 016"),
                )
            cust_id = await repository.upsert_customer(
                conn,
                tenant_id="t_016",
                identity=CustomerIdentity(phone_number="+59170000111", display_name="Ana"),
            )
            conv_id = await repository.upsert_conversation(
                conn,
                tenant_id="t_016",
                customer_id=cust_id,
                channel="whatsapp",
                external_conversation_id="conv-016-1",
                last_inbound_at=datetime.now(UTC),
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO inbox_messages (
                        tenant_id, conversation_id, customer_id, channel,
                        external_message_id, idempotency_key, message_type,
                        text_body, raw_payload, received_at, status
                    )
                    VALUES (%s, %s, %s, 'whatsapp', 'wamid.016.1', 'idem-016-1',
                            'text', 'Hola, ¿tienen taladro?', '{}'::jsonb, NOW(), 'pending')
                    """,
                    ("t_016", conv_id, cust_id),
                )
            await conn.commit()

        # 1) Turno completo sin InFailedSqlTransaction
        adapter = _FakeAdapter()
        res = await process_conversation_turn(
            settings=cfg,
            tenant_id="t_016",
            conversation_db_id=conv_id,
            gateway=_FakeGatewaySimple(),  # type: ignore[arg-type]
            arm=_FakeArmSimple(),  # type: ignore[arg-type]
            adapter=adapter,  # type: ignore[arg-type]
        )
        assert res["status"] == "processed"
        assert len(adapter.sent) == 1

        # 2) Lista de chats y detalle por HTTP
        app = create_app(cfg)
        client = TestClient(app)

        ts = str(int(time.time()))
        sig_list = compute_arm_inbox_signature(
            "GET", "/arm/bandeja/conversaciones", b"", ts, secret, "t_016"
        )
        r_list = client.get(
            "/arm/bandeja/conversaciones",
            headers={"X-Tenant-Id": "t_016", "X-Arm-Timestamp": ts, "X-Arm-Signature": sig_list},
        )
        assert r_list.status_code == 200, r_list.text
        assert len(r_list.json()["conversaciones"]) == 1

        path_msgs = f"/arm/bandeja/conversaciones/{conv_id}/mensajes"
        sig_msgs = compute_arm_inbox_signature("GET", path_msgs, b"", ts, secret, "t_016")
        r_msgs = client.get(
            path_msgs,
            headers={"X-Tenant-Id": "t_016", "X-Arm-Timestamp": ts, "X-Arm-Signature": sig_msgs},
        )
        assert r_msgs.status_code == 200, r_msgs.text
        assert r_msgs.json()["conversacion"]["resourceId"] == "wa:+59170000111"

        # 3) Devolver al agente + fusión de clientes sin InFailedSqlTransaction
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            await resume_conversation_from_handoff(
                conn,
                tenant_id="t_016",
                conversation_id=conv_id,
                actor_username="dueno",
                actor_role="supervisor",
            )
            c_bsuid = await repository.upsert_customer(
                conn,
                tenant_id="t_016",
                identity=CustomerIdentity(business_scoped_user_id="bsuid-016", display_name="Ana"),
            )
            fusionado = await repository.fusionar_clientes(
                conn, tenant_id="t_016", queda=cust_id, se_va=c_bsuid
            )
            assert fusionado is True
            await conn.commit()
    finally:
        with psycopg.connect(_admin_url(base_url), autocommit=True) as admin_conn:
            admin_conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                (temp_db,),
            )
            admin_conn.execute(f'DROP DATABASE IF EXISTS "{temp_db}"')


# ---------------------------------------------------------------------------
# A2. Canal desconectado / con_falla no hace caer número ajeno en default
# ---------------------------------------------------------------------------


def test_a2_canal_desconectado_no_cae_en_default() -> None:
    cfg = get_settings().model_copy(
        update={
            "nova_default_tenant_id": "default",
            "kapso_phone_number_id": "PN_DEFAULT",
            "nova_whatsapp_numbers": SecretStr(""),
        }
    )
    prev = negocios.registro()
    try:
        # Un único canal en estado desconectado (reg.canales vacío, pero hay_canales=True)
        canal_desc = CanalNegocio(tenant_id="neg-b", external_id=None, estado="desconectado")
        negocios.fijar_registro(
            Registro(
                canales={},
                por_tenant={"neg-b": (None, canal_desc)},
                hay_canales=True,
            )
        )
        assert tenants.tenant_for_payload(cfg, {"phone_number_id": "PN_DESCONOCIDO"}) is None
        # El número global sigue yendo al negocio por defecto
        assert tenants.tenant_for_payload(cfg, {"phone_number_id": "PN_DEFAULT"}) == "default"

        # También si está en con_falla
        canal_falla = CanalNegocio(tenant_id="neg-b", external_id="PN_B", estado="con_falla")
        negocios.fijar_registro(
            Registro(
                canales={},
                por_tenant={"neg-b": (None, canal_falla)},
                hay_canales=True,
            )
        )
        assert tenants.tenant_for_payload(cfg, {"phone_number_id": "PN_B"}) is None
    finally:
        negocios.fijar_registro(prev)


# ---------------------------------------------------------------------------
# A3. Negocio sin número nunca escribe por el número global de otro
# ---------------------------------------------------------------------------


async def test_a3_negocio_sin_numero_no_usa_global_y_falla_sin_reintentos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "secreto-de-prueba-a3-32-caracteres!!"
    cfg: Settings = get_settings().model_copy(
        update={
            "nova_default_tenant_id": "dueno",
            "kapso_phone_number_id": "PN_DUENO",
            "kapso_api_key": SecretStr("kapso-key-test"),
            "kapso_api_base_url": "https://kapso.fake.test",
            "arm_events_secret": SecretStr(secret),
            "nova_whatsapp_numbers": SecretStr(""),
        }
    )
    prev = negocios.registro()
    try:
        canal_desc = CanalNegocio(tenant_id="neg-sin-num", external_id=None, estado="desconectado")
        negocios.fijar_registro(
            Registro(
                canales={},
                por_tenant={"neg-sin-num": (None, canal_desc)},
                hay_canales=True,
            )
        )
        # 1) settings_for_tenant borra el global para neg-sin-num, lo conserva para dueno
        assert tenants.settings_for_tenant(cfg, "neg-sin-num").kapso_phone_number_id == ""
        assert tenants.settings_for_tenant(cfg, "dueno").kapso_phone_number_id == "PN_DUENO"

        # 2) KapsoAdapter nunca hace HTTP y dispatch_outbox_batch marca failed sin reintentos
        llamadas_http: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            llamadas_http.append(str(request.url))
            return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

        async with get_db_connection(cfg, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    ("neg-sin-num", "Sin Numero"),
                )
            cust_id = await repository.upsert_customer(
                conn,
                tenant_id="neg-sin-num",
                identity=CustomerIdentity(phone_number="+59171111222", display_name="Luis"),
            )
            conv_id = await repository.upsert_conversation(
                conn,
                tenant_id="neg-sin-num",
                customer_id=cust_id,
                channel="whatsapp",
                external_conversation_id=f"conv-a3-{uuid.uuid4().hex[:6]}",
                last_inbound_at=datetime.now(UTC),
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO inbox_messages (
                        tenant_id, conversation_id, customer_id, channel,
                        external_message_id, idempotency_key, message_type,
                        text_body, raw_payload, received_at, status
                    )
                    VALUES (
                        %s, %s, %s, 'whatsapp', %s, %s, 'text', 'Hola', '{}'::jsonb,
                        NOW(), 'processed'
                    )
                    """,
                    (
                        "neg-sin-num",
                        conv_id,
                        cust_id,
                        f"wamid.a3.{uuid.uuid4().hex[:6]}",
                        f"idem-a3-{uuid.uuid4().hex[:6]}",
                    ),
                )
            out_id = await repository.enqueue_outbox_message(
                conn,
                tenant_id="neg-sin-num",
                conversation_db_id=conv_id,
                idempotency_key=f"out-a3-{uuid.uuid4().hex[:6]}",
                delivery_mode="text",
                payload={"text": "Hola desde negocio sin número"},
            )
            assert out_id is not None
            await conn.commit()

            async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
                adapter = KapsoAdapter(tenants.settings_for_tenant(cfg, "neg-sin-num"), client=http)
                res = await dispatch_outbox_batch(
                    conn, tenant_id="neg-sin-num", adapter=adapter, only_ids=[out_id]
                )
                assert res[0]["status"] == "failed"

            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT status, last_error, next_attempt_at FROM outbox_messages WHERE id = %s",
                    (out_id,),
                )
                fila = await cur.fetchone()
                assert fila is not None
                assert fila["status"] == "failed"
                assert fila["last_error"] == "sin_numero"
                assert fila["next_attempt_at"] is None

        assert llamadas_http == []

        # 3) _mostrar_escribiendo no llama a Kapso
        monkeypatch.setattr("nova.channel.webhook_router.get_settings", lambda: cfg)
        await _mostrar_escribiendo("neg-sin-num", "wamid.xyz")
        assert llamadas_http == []

        # 4) Panel /arm/bandeja/conversaciones/{id}/responder avisa que conecte WhatsApp
        monkeypatch.setattr("nova.channel.arm_inbox_router.get_settings", lambda: cfg)
        monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
        monkeypatch.setattr("nova.main.get_settings", lambda: cfg)
        app = create_app(cfg)
        client = TestClient(app)
        body = json.dumps(
            {"texto": "Hola", "usuario": "admin", "idempotencia": f"resp-{uuid.uuid4().hex[:6]}"}
        ).encode()
        ts = str(int(time.time()))
        path = f"/arm/bandeja/conversaciones/{conv_id}/responder"
        sig = compute_arm_inbox_signature("POST", path, body, ts, secret, "neg-sin-num")
        r = client.post(
            path,
            content=body,
            headers={
                "X-Tenant-Id": "neg-sin-num",
                "X-Arm-Timestamp": ts,
                "X-Arm-Signature": sig,
                "Content-Type": "application/json",
            },
        )
        assert r.status_code == 409
        assert "Conecte su WhatsApp" in r.json()["detail"]

        # 5) outbox_worker tampoco llama a Kapso
        sent = await flush_outbox(cfg)
        assert sent == 0
    finally:
        negocios.fijar_registro(prev)


# ---------------------------------------------------------------------------
# A4. Negocio sin ajustes no hereda ARM_API_KEY global y /probar devuelve 409
# ---------------------------------------------------------------------------


def test_a4_negocio_sin_ajustes_no_hereda_clave_global_y_probar_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "secreto-de-prueba-a4-32-caracteres!!"
    cfg: Settings = get_settings().model_copy(
        update={
            "nova_default_tenant_id": "dueno",
            "arm_api_key": SecretStr("clave-global-dueno"),
            "arm_events_secret": SecretStr(secret),
            "nova_whatsapp_numbers": SecretStr(""),
        }
    )
    prev = negocios.registro()
    try:
        # Aunque no haya canales aún, ya existe un negocio en negocio_ajustes
        negocios.fijar_registro(
            Registro(
                canales={},
                por_tenant={"dueno": (AjustesNegocio(version=1, nombre="Dueño"), None)},
                hay_canales=False,
                hay_ajustes=True,
            )
        )
        assert tenants.arm_key_for_tenant(cfg, "negocio-nuevo") == ""
        assert tenants.arm_key_for_tenant(cfg, "dueno") != ""

        # En /arm/plataforma/probar sin ajustes -> 409
        monkeypatch.setattr("nova.channel.arm_plataforma_router.get_settings", lambda: cfg)
        monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
        monkeypatch.setattr("nova.main.get_settings", lambda: cfg)
        app = create_app(cfg)
        client = TestClient(app)
        body = json.dumps({"texto": "Hola"}).encode()
        ts = str(int(time.time()))
        sig = compute_arm_inbox_signature(
            "POST", "/arm/plataforma/probar", body, ts, secret, "negocio-nuevo"
        )
        r = client.post(
            "/arm/plataforma/probar",
            content=body,
            headers={
                "X-Tenant-Id": "negocio-nuevo",
                "X-Arm-Timestamp": ts,
                "X-Arm-Signature": sig,
                "Content-Type": "application/json",
            },
        )
        assert r.status_code == 409
        assert "Guarde los ajustes" in r.json()["detail"]
    finally:
        negocios.fijar_registro(prev)


# ---------------------------------------------------------------------------
# A5. Seguimiento respeta modo_del_negocio, pausas_dueno y cupos POR_VUELTA
# ---------------------------------------------------------------------------


async def test_a5_seguimiento_respeta_modo_pausa_y_manual() -> None:
    cfg: Settings = get_settings().model_copy(
        update={
            "seguimiento_horas": 2,
            "kapso_api_key": SecretStr("kapso-test"),
            "kapso_phone_number_id": "PN_TEST",
        }
    )
    ahora = datetime(2026, 6, 10, 15, 0, tzinfo=UTC)  # 11:00 La Paz (dentro de 8-21)
    hace_4h = ahora - timedelta(hours=4)
    tid_off = f"t_a5_off_{uuid.uuid4().hex[:6]}"
    tid_susp = f"t_a5_susp_{uuid.uuid4().hex[:6]}"
    tid_ok = f"t_a5_ok_{uuid.uuid4().hex[:6]}"

    async def _sembrar_chat(conn: Any, tid: str, suffix: str) -> int:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tid, tid),
            )
        cid = await repository.upsert_customer(
            conn,
            tenant_id=tid,
            identity=CustomerIdentity(phone_number=f"+5917{suffix}", display_name="Cliente"),
        )
        conv_id = await repository.upsert_conversation(
            conn,
            tenant_id=tid,
            customer_id=cid,
            channel="whatsapp",
            external_conversation_id=f"ext-{tid}-{suffix}",
            last_inbound_at=hace_4h,
        )
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO inbox_messages
                    (tenant_id, conversation_id, customer_id, channel, external_message_id,
                     idempotency_key, message_type, text_body, status, raw_payload,
                     received_at, created_at)
                VALUES (%s, %s, %s, 'whatsapp', %s, %s, 'text', 'Cuánto cuesta?', 'processed',
                        '{}'::jsonb, %s, %s)
                """,
                (tid, conv_id, cid, f"in-{tid}-{suffix}", f"id-{tid}-{suffix}", hace_4h, hace_4h),
            )
            await cur.execute(
                "UPDATE conversations SET last_inbound_at = %s WHERE id = %s",
                (hace_4h, conv_id),
            )
            await cur.execute(
                """
                INSERT INTO outbox_messages
                    (tenant_id, conversation_id, idempotency_key, delivery_mode,
                     payload_json, status, created_at, sent_at)
                VALUES (%s, %s, %s, 'text', '{"text":"Bs 50"}'::jsonb, 'sent', %s, %s)
                """,
                (
                    tid,
                    conv_id,
                    f"out-{tid}-{suffix}",
                    hace_4h + timedelta(minutes=1),
                    hace_4h + timedelta(minutes=1),
                ),
            )
        return conv_id

    async with get_db_connection(cfg, register_pgvector=False) as conn:
        conv_off = await _sembrar_chat(conn, tid_off, "1000001")
        conv_susp = await _sembrar_chat(conn, tid_susp, "1000002")
        conv_ok = await _sembrar_chat(conn, tid_ok, "1000003")
        conv_pausa = await _sembrar_chat(conn, tid_ok, "1000004")
        # Pausa por dueño en conv_pausa
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO pausas_dueno (tenant_id, conversation_id, hasta)
                VALUES (%s, %s, %s)
                """,
                (tid_ok, conv_pausa, ahora + timedelta(hours=2)),
            )
        await conn.commit()

    def _mock_kapso(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    prev = negocios.registro()
    try:
        aj_off = AjustesNegocio(version=1, servicio="activo", agente=AjustesAgente(encendido=False))
        aj_susp = AjustesNegocio(
            version=1, servicio="suspendido", agente=AjustesAgente(encendido=True)
        )
        aj_ok = AjustesNegocio(version=1, servicio="activo", agente=AjustesAgente(encendido=True))
        negocios.fijar_registro(
            Registro(
                canales={"PN_OK": tid_ok},
                por_tenant={
                    tid_off: (
                        aj_off,
                        CanalNegocio(tenant_id=tid_off, external_id="PN_OFF", estado="conectado"),
                    ),
                    tid_susp: (
                        aj_susp,
                        CanalNegocio(tenant_id=tid_susp, external_id="PN_SUSP", estado="conectado"),
                    ),
                    tid_ok: (
                        aj_ok,
                        CanalNegocio(tenant_id=tid_ok, external_id="PN_OK", estado="conectado"),
                    ),
                },
                plataforma_pausada=False,
                hay_canales=True,
                hay_ajustes=True,
            )
        )

        adapter = _FakeAdapter()
        async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_kapso)) as http:
            # 1) dar_seguimiento solo envía a conv_ok (NO a off, susp ni pausada por dueño)
            conteo = await seguimiento.dar_seguimiento(
                cfg,
                http=http,
                gateway=_FakeGatewaySimple(),
                arm=_FakeArmSimple(),
                adapter=adapter,
                ahora=ahora,
            )
            assert conteo.get("enviado", 0) == 1
            assert len(adapter.sent) == 1
            assert adapter.sent[0]["recipient"] == "+59171000003"

            # 2) Botón manual «Enviar ahora»: funciona con agente apagado...
            r_off = await seguimiento.recordar_ahora(
                cfg,
                tenant_id=tid_off,
                conversation_id=conv_off,
                idempotencia="m1",
                http=http,
                gateway=_FakeGatewaySimple(),
                arm=_FakeArmSimple(),
                adapter=adapter,
                ahora=ahora,
            )
            assert r_off == "enviado"

            # ...pero NO con servicio suspendido
            r_susp = await seguimiento.recordar_ahora(
                cfg,
                tenant_id=tid_susp,
                conversation_id=conv_susp,
                idempotencia="m2",
                http=http,
                gateway=_FakeGatewaySimple(),
                arm=_FakeArmSimple(),
                adapter=adapter,
                ahora=ahora,
            )
            assert r_susp == "apagado"

            # ...ni con plataforma pausada
            negocios.fijar_registro(
                Registro(
                    canales={"PN_OK": tid_ok},
                    por_tenant={tid_off: (aj_off, None), tid_ok: (aj_ok, None)},
                    plataforma_pausada=True,
                    hay_canales=True,
                    hay_ajustes=True,
                )
            )
            r_pausa_plat = await seguimiento.recordar_ahora(
                cfg,
                tenant_id=tid_off,
                conversation_id=conv_off,
                idempotencia="m3",
                http=http,
                gateway=_FakeGatewaySimple(),
                arm=_FakeArmSimple(),
                adapter=adapter,
                ahora=ahora,
            )
            assert r_pausa_plat == "apagado"
            assert conv_ok > 0
    finally:
        negocios.fijar_registro(prev)
