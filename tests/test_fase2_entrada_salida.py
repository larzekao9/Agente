"""Pruebas de Fase 2: entrada deduplicada, filtro de fugas en salida, corte por 503 y botones."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from nova.channel import dispatcher, entrada, recuperar, repository
from nova.channel.models import (
    ChannelSendError,
    CustomerIdentity,
    NormalizedMessage,
)
from nova.config import Settings
from nova.security.fugas import mensaje_para_enviar


def _msg(ext_id: str, conv_id: str = "conv-1", text: str = "Hola") -> NormalizedMessage:
    return NormalizedMessage(
        tenant_id="default",
        idempotency_key=f"k:{ext_id}",
        external_message_id=ext_id,
        conversation_id=conv_id,
        channel="whatsapp",
        message_type="text",
        text_body=text,
        identity=CustomerIdentity(phone_number="+59170000001"),
        received_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_mismo_mensaje_webhook_e_historial_se_guarda_una_vez(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un mensaje ya recibido por webhook no se vuelve a insertar al llegar por historial."""
    guardados_ids: set[str] = set()
    insertados: list[str] = []

    async def fake_known(_conn: Any, *, tenant_id: str, external_ids: list[str]) -> set[str]:
        return {eid for eid in external_ids if eid in guardados_ids}

    async def fake_upsert_customer(_conn: Any, **_kw: Any) -> int:
        return 10

    async def fake_upsert_conv(_conn: Any, **_kw: Any) -> int:
        return 20

    async def fake_insert_inbox(_conn: Any, *, message: NormalizedMessage, **_kw: Any) -> int:
        guardados_ids.add(message.external_message_id)
        insertados.append(message.external_message_id)
        return len(insertados)

    monkeypatch.setattr(repository, "known_inbound_ids", fake_known)
    monkeypatch.setattr(repository, "upsert_customer", fake_upsert_customer)
    monkeypatch.setattr(repository, "upsert_conversation", fake_upsert_conv)
    monkeypatch.setattr(repository, "insert_inbox_message", fake_insert_inbox)

    m = _msg("wamid.dup.1")
    ids1, convs1 = await entrada.guardar_entrantes(
        MagicMock(), [m], tenant_id="default", payload={}
    )
    assert ids1 == [1]
    assert convs1 == [20]

    # El mismo mensaje llega después por historial de Kapso
    ahora = datetime.now(UTC)
    hace_5_min = ahora - timedelta(minutes=5)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "wamid.dup.1",
                        "timestamp": str(int(hace_5_min.timestamp())),
                        "type": "text",
                        "text": {"body": "Hola"},
                        "kapso": {
                            "direction": "inbound",
                            "whatsapp_conversation_id": "conv-1",
                            "phone_number": "+59170000001",
                        },
                    }
                ],
                "paging": {},
            },
        )

    fake_conn = AsyncMock()
    fake_cm = AsyncMock()
    fake_cm.__aenter__.return_value = fake_conn
    monkeypatch.setattr(recuperar, "get_db_connection", lambda *_a, **_kw: fake_cm)

    settings = Settings(
        kapso_api_base_url="https://api.kapso.ai",
        kapso_api_key="test-key",
        kapso_phone_number_id="pn-1",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        nuevos = await recuperar.recuperar_entrantes(
            settings,
            desde=ahora - timedelta(minutes=10),
            http=http,
            ahora=ahora,
        )

    assert nuevos == 0
    assert insertados == ["wamid.dup.1"]


@pytest.mark.asyncio
async def test_etiqueta_interna_no_llega_a_outbox_ni_al_adaptador(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Una etiqueta interna como <invoke ...> se limpia antes de encolar y antes de enviar."""
    ejecutado: dict[str, Any] = {}

    class FakeCursor:
        async def __aenter__(self) -> FakeCursor:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, _sql: str, params: tuple[Any, ...]) -> None:
            ejecutado["payload_json"] = params[5]
            ejecutado["fallback_params"] = params[7]

        async def fetchone(self) -> dict[str, int]:
            return {"id": 99}

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

    out_id = await repository.enqueue_outbox_message(
        FakeConn(),  # type: ignore[arg-type]
        tenant_id="default",
        conversation_db_id=1,
        idempotency_key="k:fuga",
        delivery_mode="text",
        payload={"text": 'Hola <invoke name="buscar">x</invoke> cliente'},
        fallback_template_params=['<invoke name="x">secret</invoke> ok'],
    )
    assert out_id == 99
    assert "<invoke" not in ejecutado["payload_json"]
    assert "<invoke" not in (ejecutado["fallback_params"] or "")

    # Y también si ya existía sucio en outbox_messages, el dispatcher lo filtra antes del adaptador.
    enviados: list[str] = []

    class FakeAdapter:
        async def send_text(self, *, recipient: str, text: str) -> str:
            enviados.append(text)
            return "wamid.out.1"

    async def fake_fetch(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [
            {
                "id": 99,
                "conversation_id": 1,
                "phone_number": "+59170000001",
                "business_scoped_user_id": None,
                "external_conversation_id": "conv-1",
                "delivery_mode": "text",
                "payload_json": {"text": 'Texto <invoke name="armar">bad</invoke> limpio'},
                "fallback_template_name": None,
                "fallback_template_params": None,
                "last_inbound_at": datetime.now(UTC),
                "attempts": 0,
            }
        ]

    monkeypatch.setattr(repository, "fetch_pending_outbox", fake_fetch)
    monkeypatch.setattr(repository, "reservar_envio", AsyncMock(return_value=True))
    monkeypatch.setattr(repository, "mark_outbox_sent", AsyncMock())

    fake_conn = MagicMock()
    fake_conn.commit = AsyncMock()
    fake_conn.rollback = AsyncMock()

    res = await dispatcher.dispatch_outbox_batch(
        fake_conn,
        tenant_id="default",
        adapter=FakeAdapter(),  # type: ignore[arg-type]
    )
    assert res == [{"outbox_id": 99, "status": "sent", "external_id": "wamid.out.1"}]
    assert len(enviados) == 1
    assert "<invoke" not in enviados[0]


@pytest.mark.asyncio
async def test_kapso_503_corta_lote_en_segunda_conversacion_y_nada_queda_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Con Kapso en 503, corta el lote en la 2da conversación y todo queda para reintento."""
    intentos_envio: list[str] = []

    class Kapso503:
        async def send_text(self, *, recipient: str, text: str) -> str:
            intentos_envio.append(recipient)
            raise ChannelSendError("Service Unavailable", status_code=503)

    rows = [
        {
            "id": i,
            "conversation_id": i,
            "phone_number": f"+5917000000{i}",
            "business_scoped_user_id": None,
            "external_conversation_id": f"conv-{i}",
            "delivery_mode": "text",
            "payload_json": {"text": f"Hola {i}"},
            "fallback_template_name": None,
            "fallback_template_params": None,
            "last_inbound_at": datetime.now(UTC),
            "attempts": 0,
        }
        for i in (1, 2, 3, 4)
    ]

    monkeypatch.setattr(repository, "fetch_pending_outbox", AsyncMock(return_value=rows))
    monkeypatch.setattr(repository, "reservar_envio", AsyncMock(return_value=True))
    monkeypatch.setattr(dispatcher, "record_failure", AsyncMock(return_value="retry"))

    fake_conn = MagicMock()
    fake_conn.commit = AsyncMock()
    fake_conn.rollback = AsyncMock()

    res = await dispatcher.dispatch_outbox_batch(
        fake_conn,
        tenant_id="default",
        adapter=Kapso503(),  # type: ignore[arg-type]
    )

    assert len(intentos_envio) == 2
    assert len(res) == 2
    assert all(r["status"] == "retry" for r in res)


def test_botones_delivery_conservan_su_id() -> None:
    """Los botones envio:directo|tienda|recoger:<CODIGO> mantienen su id intacto tras el filtro."""
    payload = {
        "text": "El envío cuesta Bs 15. ¿Cómo prefiere pagarlo?",
        "buttons": [
            {"id": "envio:directo:PED-001", "title": "Al repartidor"},
            {"id": "envio:tienda:PED-001", "title": "A la tienda"},
            {"id": "envio:recoger:PED-001", "title": "Prefiero recoger"},
        ],
    }
    limpio = mensaje_para_enviar(payload)
    ids = [b["id"] for b in limpio["buttons"]]
    assert ids == [
        "envio:directo:PED-001",
        "envio:tienda:PED-001",
        "envio:recoger:PED-001",
    ]
