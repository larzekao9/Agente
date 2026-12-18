"""Pruebas de concurrencia y tiempo del handoff humano (Agente #10).

Corren solo contra la base del agente de un sandbox aislado (`scripts/chaos_inbox.py`), igual
que las de caos del inbox: transiciones reales en Postgres, con dos conexiones peleando por la
misma fila. El turno del agente es falso: aquí importa quién gana, no lo que responde.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nova.arm.client import ArmUnavailableError
from nova.channel import arm_events_router
from nova.channel.arm_events_router import ArmEvent
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.main import app
from nova.ops.auth import PanelAuthorizationError
from nova.orchestration import turn_service
from nova.security.arm_events_auth import compute_arm_event_signature
from nova.security.handoff import (
    escalate_conversation_to_human,
    maybe_release_stale_handoff,
    resume_conversation_from_handoff,
    take_handoff,
)
from tests import test_inbox_chaos as base
from tests.test_inbox_chaos import TENANT, FakeTurn, conv_id, inbox, new_chat, q, turn, webhook

pytestmark = base.pytestmark

EVENTS_SECRET = "chaos_handoff_events_secret_0123456789"


@pytest.fixture
async def cfg(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", base.SECRET)
    monkeypatch.setenv("ARM_EVENTS_SECRET", EVENTS_SECRET)
    monkeypatch.setenv("NOVA_ENV", "development")
    monkeypatch.setenv("ARM_API_KEY", "")
    monkeypatch.setenv("KAPSO_API_KEY", "")
    monkeypatch.setenv("MESSAGE_WAIT_SECONDS", "0")
    get_settings.cache_clear()
    settings = get_settings().model_copy(update={"inbox_max_attempts": 3})
    await q(
        settings,
        "INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Caos') ON CONFLICT DO NOTHING",
        TENANT,
    )
    return settings


@pytest.fixture
def fake_turn(monkeypatch: pytest.MonkeyPatch) -> FakeTurn:
    fake = FakeTurn()
    monkeypatch.setattr(turn_service, "run_agent_turn", fake)
    return fake


async def chat_in_handoff(cfg: Settings) -> tuple[str, int]:
    """Conversación real (entró por el webhook) puesta en handoff."""
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        await escalate_conversation_to_human(
            conn,
            tenant_id=TENANT,
            conversation_id=conv,
            customer_id=int((await _conv(cfg, conv))["customer_id"]),
            reason="pide_persona",
        )
        await conn.commit()
    return chat, conv


async def _conv(cfg: Settings, conv: int) -> dict[str, Any]:
    rows = await q(
        cfg,
        "SELECT status, customer_id, updated_at, handoff_requested_at, handoff_taken_at, "
        "handoff_taken_by, handoff_resumed_at, handoff_resumed_by, handoff_delivery "
        "FROM conversations WHERE id = %s",
        conv,
    )
    return rows[0]


async def age_request(cfg: Settings, conv: int, minutes: int) -> None:
    await q(
        cfg,
        "UPDATE conversations SET handoff_requested_at = now() - make_interval(mins => %s) "
        "WHERE id = %s",
        minutes,
        conv,
    )


async def audit(cfg: Settings, conv: int) -> list[str]:
    rows = await q(
        cfg,
        "SELECT action FROM audit_logs WHERE resource_type = 'conversation' "
        "AND resource_id = %s ORDER BY id",
        str(conv),
    )
    return [str(r["action"]) for r in rows]


def post_event(event: ArmEvent) -> Any:
    raw = json.dumps(event.model_dump(mode="json")).encode("utf-8")
    ts = str(int(time.time()))
    return TestClient(app, raise_server_exceptions=False).post(
        "/arm/events",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Arm-Signature": compute_arm_event_signature(raw, ts, EVENTS_SECRET),
            "X-Arm-Timestamp": ts,
            "X-Arm-Delivery-Id": event.id,
        },
    )


def event(chat: str, tipo: str, **datos: Any) -> ArmEvent:
    return ArmEvent(
        id=f"evt_{uuid.uuid4().hex[:12]}",
        tipo=tipo,  # type: ignore[arg-type]
        tenantId=TENANT,
        resourceId=f"bsuid:bsuid_{chat}",
        datos=datos,
    )


# 1. Los mensajes del cliente durante el handoff no mueven el reloj del plazo.
async def test_inbound_messages_do_not_restart_the_clock(
    cfg: Settings, fake_turn: FakeTurn
) -> None:
    chat, conv = await chat_in_handoff(cfg)
    before = await _conv(cfg, conv)
    for text in ("¿hola?", "¿alguien?", "sigo esperando"):
        await asyncio.sleep(0.05)
        webhook(chat, text)
        await turn(cfg, conv)
    after = await _conv(cfg, conv)
    assert after["handoff_requested_at"] == before["handoff_requested_at"]
    assert after["updated_at"] > before["updated_at"]  # el reloj viejo sí se movía
    assert after["status"] == "handoff"
    assert fake_turn.calls == []  # Nova calla
    assert {r["status"] for r in await inbox(cfg, conv)} == {"processed"}


# 2. Tomada antes de vencer: aunque pase el plazo, Nova sigue en silencio.
async def test_taken_handoff_keeps_nova_silent_after_the_deadline(
    cfg: Settings, fake_turn: FakeTurn
) -> None:
    chat, conv = await chat_in_handoff(cfg)
    assert post_event(event(chat, "atencion_tomada", tomadoPor="ana")).json()["status"] == "taken"
    await age_request(cfg, conv, 30)
    webhook(chat, "¿me siguen atendiendo?")
    await turn(cfg, conv)
    row = await _conv(cfg, conv)
    assert row["status"] == "handoff" and row["handoff_taken_by"] == "ana"
    assert fake_turn.calls == []


# 3. Dos operadores a la vez: gana uno.
async def test_two_operators_taking_at_once_only_one_wins(cfg: Settings) -> None:
    _, conv = await chat_in_handoff(cfg)
    async with (
        get_db_connection(cfg, register_pgvector=False) as first,
        get_db_connection(cfg, register_pgvector=False) as second,
    ):
        won = await take_handoff(
            first, tenant_id=TENANT, conversation_id=conv, actor_username="ana"
        )
        racing = asyncio.create_task(
            take_handoff(second, tenant_id=TENANT, conversation_id=conv, actor_username="beto")
        )
        await asyncio.sleep(0.3)
        assert not racing.done()  # espera el bloqueo de la fila
        await first.commit()
        lost = await racing
        await second.commit()
    assert (won, lost) == ("taken", "already_taken")
    assert (await _conv(cfg, conv))["handoff_taken_by"] == "ana"
    assert (await audit(cfg, conv)).count("handoff_taken") == 1


# 4a. Toma y vencimiento a la vez, la toma primero: el vencimiento no ocurre.
async def test_take_then_expiry_race_keeps_the_take(cfg: Settings) -> None:
    _, conv = await chat_in_handoff(cfg)
    await age_request(cfg, conv, 20)
    async with (
        get_db_connection(cfg, register_pgvector=False) as first,
        get_db_connection(cfg, register_pgvector=False) as second,
    ):
        await take_handoff(first, tenant_id=TENANT, conversation_id=conv, actor_username="ana")
        racing = asyncio.create_task(
            maybe_release_stale_handoff(second, tenant_id=TENANT, conversation_id=conv)
        )
        await asyncio.sleep(0.3)
        await first.commit()
        released = await racing
        await second.commit()
    assert released is False
    row = await _conv(cfg, conv)
    assert row["status"] == "handoff" and row["handoff_resumed_at"] is None
    assert "handoff_timeout_resume" not in await audit(cfg, conv)


# 4b. El vencimiento primero: la toma llega tarde y abre una atención nueva (decisión 2).
async def test_expiry_then_take_race_is_one_transition_each(cfg: Settings) -> None:
    _, conv = await chat_in_handoff(cfg)
    await age_request(cfg, conv, 20)
    async with (
        get_db_connection(cfg, register_pgvector=False) as first,
        get_db_connection(cfg, register_pgvector=False) as second,
    ):
        assert await maybe_release_stale_handoff(first, tenant_id=TENANT, conversation_id=conv)
        racing = asyncio.create_task(
            take_handoff(second, tenant_id=TENANT, conversation_id=conv, actor_username="ana")
        )
        await asyncio.sleep(0.3)
        await first.commit()
        outcome = await racing
        await second.commit()
    assert outcome == "late_taken"
    row = await _conv(cfg, conv)
    assert row["status"] == "handoff" and row["handoff_taken_by"] == "ana"
    actions = await audit(cfg, conv)
    assert actions.count("handoff_timeout_resume") == 1 and actions.count("handoff_taken") == 1


# 5. Sin operador: a los 15 min Nova vuelve con el siguiente mensaje.
async def test_untaken_handoff_reopens_after_fifteen_minutes(
    cfg: Settings, fake_turn: FakeTurn
) -> None:
    chat, conv = await chat_in_handoff(cfg)
    await age_request(cfg, conv, 14)
    webhook(chat, "¿hola?")
    await turn(cfg, conv)
    assert (await _conv(cfg, conv))["status"] == "handoff" and fake_turn.calls == []
    await age_request(cfg, conv, 16)
    webhook(chat, "¿sigue ahí?")
    await turn(cfg, conv)
    row = await _conv(cfg, conv)
    assert row["status"] == "open" and row["handoff_resumed_by"] == "nova_timeout"
    assert [c["user_input"] for c in fake_turn.calls] == ["¿sigue ahí?"]
    assert "handoff_timeout_resume" in await audit(cfg, conv)


# 6. El operador devuelve la conversación: autorizado y auditado.
async def test_operator_returns_the_conversation_with_audit(cfg: Settings) -> None:
    chat, conv = await chat_in_handoff(cfg)
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        with pytest.raises(PanelAuthorizationError):
            await resume_conversation_from_handoff(
                conn, tenant_id=TENANT, conversation_id=conv, actor_username="x", actor_role="bot"
            )
        await conn.rollback()
    assert (await _conv(cfg, conv))["status"] == "handoff"
    resp = post_event(event(chat, "atencion_finalizada"))
    assert resp.json()["status"] == "resumed"
    row = await _conv(cfg, conv)
    assert row["status"] == "open" and row["handoff_resumed_by"] == "arm_panel"
    assert "resume_from_handoff" in await audit(cfg, conv)
    # Repetirla no hace nada: ya no está en handoff.
    assert post_event(event(chat, "atencion_finalizada")).json()["status"] == "not_in_handoff"


# 7. Falla entre el cambio de estado y el registro del evento: ni estado ni evento a medias.
async def test_failure_between_state_and_event_leaves_nothing_half_done(
    cfg: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat, conv = await chat_in_handoff(cfg)
    taken = event(chat, "atencion_tomada", tomadoPor="ana")
    real_set_outcome = arm_events_router._set_outcome

    async def crash(*args: Any) -> None:
        raise RuntimeError("caída entre la toma y el registro del evento")

    monkeypatch.setattr(arm_events_router, "_set_outcome", crash)
    assert post_event(taken).status_code == 500
    row = await _conv(cfg, conv)
    assert row["handoff_taken_at"] is None
    assert not await q(cfg, "SELECT 1 FROM arm_event_deliveries WHERE delivery_id = %s", taken.id)

    monkeypatch.setattr(arm_events_router, "_set_outcome", real_set_outcome)
    assert post_event(taken).json()["status"] == "taken"  # el ARM reintenta: ahora entra
    assert post_event(taken).json()["status"] == "duplicate"
    assert (await audit(cfg, conv)).count("handoff_taken") == 1


# 8. Fallo permanente de un mensaje con destino humano: handoff y aviso real (decisión 3).
async def test_permanent_failure_with_destination_hands_off_and_notifies(
    cfg: Settings, fake_turn: FakeTurn, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    class Arm:
        async def request_human(self, **kwargs: Any) -> None:
            calls.append(kwargs)

    monkeypatch.setattr(turn_service, "_has_human_destination", lambda s, t: True)
    monkeypatch.setattr(turn_service, "build_default_arm", lambda s, t: Arm())
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    fake_turn.plan = [ArmUnavailableError("caído")] * 3
    for _ in range(3):
        await turn(cfg, conv)
        await base.retry_now(cfg, conv)
    row = await _conv(cfg, conv)
    assert row["status"] == "handoff" and row["handoff_delivery"] == "delivered"
    assert len(calls) == 1 and calls[0]["resource_id"] == f"bsuid:bsuid_{chat}"
