"""CORRECCIONES-2, punto 5: si la base falla al arrancar, no se mezclan negocios."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from nova.channel import negocios, webhook_router
from nova.channel.negocios import Registro, RegistroNoCargadoError
from nova.channel.outbox_worker import flush_outbox
from nova.channel.seguimiento import dar_seguimiento
from nova.config import Settings, get_settings
from nova.main import create_app
from nova.orchestration.turn_service import rescatar_pendientes

SECRETO = "secreto-webhook-c2"
CAIDA = "postgresql://nadie@127.0.0.1:1/no_existe"


@pytest.fixture
def sin_cargar(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Estado de un Nova recién arrancado que todavía no leyó la base."""
    previo = negocios.registro()
    negocios.fijar_registro(Registro(cargado=False))
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", SECRETO)
    monkeypatch.setenv("KAPSO_API_KEY", "")
    monkeypatch.setenv("NOVA_WHATSAPP_NUMBERS", "")
    get_settings.cache_clear()
    yield
    negocios.fijar_registro(previo)
    get_settings.cache_clear()


def _enviar(client: TestClient, numero: str, clave: str) -> Any:
    cuerpo = json.dumps(
        {
            "phone_number_id": numero,
            "conversation": {"id": clave, "phone_number": "+59170000123"},
            "message": {
                "id": clave,
                "from": "+59170000123",
                "type": "text",
                "timestamp": "1798800000",
                "text": {"body": "Hola"},
                "kapso": {"direction": "inbound"},
            },
        }
    ).encode()
    firma = hmac.new(SECRETO.encode(), cuerpo, hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/kapso",
        content=cuerpo,
        headers={
            "X-Webhook-Signature": firma,
            "X-Webhook-Event": "whatsapp.message.received",
            "X-Idempotency-Key": clave,
        },
    )


def _de_quien(url: str, clave: str) -> list[str]:
    with psycopg.connect(url) as conn:
        filas = conn.execute(
            "SELECT tenant_id FROM webhook_idempotency WHERE idempotency_key = %s", (clave,)
        ).fetchall()
    return [str(f[0]) for f in filas]


def test_base_caida_al_arrancar_no_asigna_y_luego_atiende_su_negocio(
    sin_cargar: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = get_settings().database_url
    marca = uuid.uuid4().hex[:8]
    tenant, numero, clave = f"c2-{marca}", f"PN_{marca}", f"wamid_{marca}"
    atendidos: list[str] = []

    async def _turno(tenant_id: str, *_a: Any, **_k: Any) -> None:
        atendidos.append(tenant_id)

    monkeypatch.setattr(webhook_router, "process_webhook_turn", _turno)
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant, tenant))
        conn.execute(
            "INSERT INTO canales_negocio (tenant_id, tipo, proveedor, external_id, estado) "
            "VALUES (%s, 'whatsapp', 'kapso', %s, 'conectado')",
            (tenant, numero),
        )
    try:
        client = TestClient(create_app())
        monkeypatch.setenv("DATABASE_URL", CAIDA)
        get_settings.cache_clear()
        assert _enviar(client, numero, clave).status_code == 503
        assert negocios.registro().cargado is False
        assert _de_quien(url, clave) == []

        monkeypatch.setenv("DATABASE_URL", url)
        get_settings.cache_clear()
        assert _enviar(client, numero, clave).json()["status"] == "accepted"
        assert _de_quien(url, clave) == [tenant]
    finally:
        with psycopg.connect(url) as conn:
            conn.execute("DELETE FROM canales_negocio WHERE tenant_id = %s", (tenant,))


async def test_sin_leer_negocios_no_sale_ningun_envio(sin_cargar: None) -> None:
    caida = Settings(database_url=CAIDA)
    with pytest.raises(RegistroNoCargadoError):
        await flush_outbox(caida)
    with pytest.raises(RegistroNoCargadoError):
        await rescatar_pendientes(caida, {})


async def test_recordatorios_esperan_a_leer_los_negocios(
    sin_cargar: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    monkeypatch.setattr("nova.channel.seguimiento.ia_caida", lambda: False)
    with pytest.raises(RegistroNoCargadoError):
        await dar_seguimiento(
            Settings(database_url=CAIDA),
            http=None,  # type: ignore[arg-type]
            ahora=datetime(2027, 1, 4, 16, 0, tzinfo=UTC),
        )


async def test_base_sin_migrar_cuenta_como_leida(
    sin_cargar: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """En 016 faltan las tablas: sigue siendo una instalación de un solo negocio."""

    class _SinTablas:
        async def __aenter__(self) -> Any:
            raise psycopg.errors.UndefinedTable("negocio_ajustes")

        async def __aexit__(self, *_a: Any) -> None: ...

    monkeypatch.setattr(negocios, "get_db_connection", lambda *_a, **_k: _SinTablas())
    assert (await negocios.asegurar_cargado(get_settings())).cargado is True


def test_pausa_general_funciona_sin_el_negocio_por_defecto(
    sin_cargar: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Instalación nueva: la pausa de emergencia no depende de que ese negocio exista."""
    import time

    from nova.security.arm_events_auth import compute_arm_inbox_signature

    secreto, ruta = "secreto-eventos-c2-123456", "/arm/plataforma/pausa-general"
    monkeypatch.setenv("ARM_EVENTS_SECRET", secreto)
    monkeypatch.setenv("NOVA_DEFAULT_TENANT_ID", f"c2-nuevo-{uuid.uuid4().hex[:8]}")
    get_settings.cache_clear()
    client = TestClient(create_app())
    for pausada in (True, False):
        cuerpo = json.dumps({"pausada": pausada, "motivo": "prueba", "quien": "a"}).encode()
        ts = str(int(time.time()))
        firma = compute_arm_inbox_signature(
            "POST", ruta, cuerpo, tenant_id="_plataforma", timestamp=ts, secret=secreto
        )
        r = client.post(
            ruta,
            content=cuerpo,
            headers={"X-Tenant-Id": "_plataforma", "X-Arm-Timestamp": ts, "X-Arm-Signature": firma},
        )
        assert r.status_code == 200, r.text
        assert r.json()["pausada"] is pausada
