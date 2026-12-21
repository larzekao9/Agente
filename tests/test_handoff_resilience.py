"""Pruebas de Fase 3 (PLAN_ATENCION_ROBUSTA.md): aviso humano fallido, atencion_tomada y 15 min."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver

from nova.arm.client import ArmUnavailableError
from nova.arm.schemas import SalidaInformacionNegocio, SalidaPedirPersona
from nova.channel import repository
from nova.channel.arm_events_router import ArmEvent
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.main import app
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from nova.security.arm_events_auth import compute_arm_event_signature
from nova.security.handoff import (
    escalate_conversation_to_human,
    is_conversation_in_handoff,
    maybe_release_stale_handoff,
)

SECRET = "secreto-fase3-atencion-0123456789"


class _FlakyHumanArm:
    def __init__(self) -> None:
        self.fail_human = True
        self.human_calls: list[dict[str, Any]] = []

    async def request_human(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        resumen: str,
        kapso_message_id: str,
        detalle: str | None = None,
        pedido_codigo: str | None = None,
        step: str = "pedir_persona",
    ) -> SalidaPedirPersona:
        self.human_calls.append({"resumen": resumen, "message_id": kapso_message_id})
        if self.fail_human:
            raise ArmUnavailableError("ARM no respondió pedirPersona")
        return SalidaPedirPersona(ok=True, tareaId=99, motivo="atencion_cliente")

    async def get_business_info(self, tenant_id: str) -> SalidaInformacionNegocio:
        return SalidaInformacionNegocio(
            nombre="Ferretería Fase 3",
            rubro="Ferretería",
            delivery=True,
            direccion="Av. Central 100",
            ubicacionLink="",
            horarioTexto="08:00 a 18:00",
            recojoDireccion="",
            recojoHorario="",
            metodosPago=[],
            qr=None,
        )

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 3) -> list[Any]:
        return []

    async def search_catalog(
        self, *, tenant_id: str, query: str | None = None, limit: int = 10
    ) -> list[Any]:
        return []


class _StubGw:
    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        return ChatResponse(content="{", model_used=model or "stub", used_fallback=False)


async def test_failed_pedir_persona_does_not_silence_and_retries_next_turn() -> None:
    """§3.1: Si pedirPersona falla, no silencia, avisa al cliente, guarda el pedido y reintenta."""
    arm = _FlakyHumanArm()
    graph = build_nova_graph(
        gateway=_StubGw(),  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        arm=arm,  # type: ignore[arg-type]
    )

    # 1. Pide una persona con el ARM caído -> NO silencia, avisa y guarda pending_human_request
    r1 = await run_agent_turn(
        graph,
        tenant_id="ferreteria-f3",
        conversation_id="f3-retry",
        customer_id="u1",
        resource_id="wa:+59170000010",
        message_id="msg-human-1",
        user_input="quiero hablar con una persona",
    )
    assert r1["handoff_requested"] is False
    assert r1["pending_human_request"] is not None
    assert r1["pending_human_request"]["message_id"] == "msg-human-1"
    assert "no respondió" in r1["reply_text"].lower()
    assert len(arm.human_calls) == 1

    # 2. El ARM vuelve -> en el siguiente turno se reintenta con el MISMO message_id y se limpia
    arm.fail_human = False
    r2 = await run_agent_turn(
        graph,
        tenant_id="ferreteria-f3",
        conversation_id="f3-retry",
        customer_id="u1",
        resource_id="wa:+59170000010",
        message_id="msg-human-2",
        user_input="¿cuál es el horario?",
    )
    assert len(arm.human_calls) == 2
    assert arm.human_calls[1]["message_id"] == "msg-human-1"
    assert r2["pending_human_request"] is None
    assert "08:00 a 18:00" in r2["reply_text"]


def _post_arm_event(client: TestClient, event: ArmEvent):  # type: ignore[no-untyped-def]
    raw = json.dumps(event.model_dump(mode="json")).encode("utf-8")
    ts = str(int(time.time()))
    sig = compute_arm_event_signature(raw, ts, SECRET)
    return client.post(
        "/arm/events",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Arm-Signature": sig,
            "X-Arm-Timestamp": ts,
            "X-Arm-Delivery-Id": event.id,
        },
    )


@pytest.mark.integration
async def test_handoff_timeout_releases_untaken_but_respects_atencion_tomada(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§3.2 (Opción A): sin atencion_tomada a los 15 min se reactiva; con ella sigue callada."""
    monkeypatch.setenv("ARM_EVENTS_SECRET", SECRET)
    monkeypatch.setenv("KAPSO_API_KEY", "")
    get_settings.cache_clear()
    settings = get_settings()

    tag = str(uuid.uuid4().int)[:8]
    phone = f"5917{tag}"

    async with get_db_connection(settings, register_pgvector=False) as conn:
        customer_id = await repository.upsert_customer(
            conn, tenant_id="default", identity=CustomerIdentity(phone_number=phone)
        )
        conversation_id = await repository.upsert_conversation(
            conn,
            tenant_id="default",
            customer_id=customer_id,
            channel="whatsapp",
            external_conversation_id=f"conv_f3_{tag}",
            last_inbound_at=None,
        )
        await escalate_conversation_to_human(
            conn,
            tenant_id="default",
            conversation_id=conversation_id,
            customer_id=customer_id,
            reason="Cliente pidió una persona",
        )
        await conn.commit()

    ev_taken = ArmEvent(
        id=f"evt_taken_{uuid.uuid4()}",
        tipo="atencion_tomada",
        tenantId="default",
        resourceId=f"wa:+{phone}",
        datos={"tareaId": 77, "tomadoPor": "dueno"},
    )

    try:
        # A) Antes de 15 min: sigue en handoff
        async with get_db_connection(settings, register_pgvector=False) as conn:
            assert not await maybe_release_stale_handoff(
                conn, tenant_id="default", conversation_id=conversation_id, timeout_minutes=15
            )
            assert await is_conversation_in_handoff(
                conn, tenant_id="default", conversation_id=conversation_id
            )

            # B) Pasados 16 min desde que se pidió la persona SIN atencion_tomada: Nova se reactiva.
            # El tiempo cuenta desde el pedido (auditoría), no desde el último mensaje.
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE audit_logs SET created_at = NOW() - INTERVAL '16 minutes' "
                    "WHERE resource_type = 'conversation' AND resource_id = %s "
                    "AND action = 'handoff_to_human'",
                    (str(conversation_id),),
                )
            released = await maybe_release_stale_handoff(
                conn, tenant_id="default", conversation_id=conversation_id, timeout_minutes=15
            )
            await conn.commit()
            assert released is True
            assert not await is_conversation_in_handoff(
                conn, tenant_id="default", conversation_id=conversation_id
            )

            # C) Nuevo escalamiento + llega `atencion_tomada` -> aunque pasen 20 min, NO interrumpe
            await escalate_conversation_to_human(
                conn,
                tenant_id="default",
                conversation_id=conversation_id,
                customer_id=customer_id,
                reason="Segundo pedido humano",
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE audit_logs SET created_at = NOW() - INTERVAL '20 minutes' "
                    "WHERE resource_type = 'conversation' AND resource_id = %s "
                    "AND action IN ('handoff_to_human', 'handoff_timeout_resume')",
                    (str(conversation_id),),
                )
            await conn.commit()

        client = TestClient(app)
        resp = _post_arm_event(client, ev_taken)
        assert resp.status_code == 200
        assert resp.json()["status"] == "taken"

        async with get_db_connection(settings, register_pgvector=False) as conn:
            released_taken = await maybe_release_stale_handoff(
                conn, tenant_id="default", conversation_id=conversation_id, timeout_minutes=15
            )
            assert released_taken is False
            assert await is_conversation_in_handoff(
                conn, tenant_id="default", conversation_id=conversation_id
            )
    finally:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM arm_event_deliveries WHERE delivery_id = %s", (ev_taken.id,)
                )
                await cur.execute(
                    "DELETE FROM audit_logs WHERE resource_id = %s", (str(conversation_id),)
                )
                await cur.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))
                await cur.execute("DELETE FROM customers WHERE id = %s", (customer_id,))
            await conn.commit()
        get_settings.cache_clear()
