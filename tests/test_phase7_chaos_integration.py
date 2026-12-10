"""Pruebas de caos, trazabilidad y observabilidad de Fase 7 contra PostgreSQL."""

import json
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from nova.channel import repository as channel_repo
from nova.channel.dispatcher import process_conversation_inbox
from nova.config import get_settings
from nova.execution.payments_service import PaymentsService
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse, ModelUnavailableError
from nova.main import app
from nova.ops.degradation import DegradationMode
from nova.ops.observability import (
    TurnTraceInput,
    emit_operational_alert,
    record_turn_trace,
)
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from nova.security.webhook_auth import compute_kapso_signature


class DeadOllamaGateway:
    """Simula caída total de Ollama para pruebas de caos."""

    async def chat(
        self,
        messages: list[ChatMessage],
        *,
        model: str | None = None,
        temperature: float = 0.2,
        json_mode: bool = False,
        allow_fallback: bool = True,
    ) -> ChatResponse:
        raise ModelUnavailableError("Connection refused: Ollama down")

    async def embed(self, text: str) -> list[float]:
        raise ModelUnavailableError("Connection refused: Ollama down")

    async def health(self) -> bool:
        return False


@pytest.mark.integration
async def test_phase7_chaos_duplicates_outage_traces_and_emergency_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterios Fase 7: caos sin pérdidas ni duplicados, turno reconstruible y kill switch."""
    secret = "chaos_webhook_secret"
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", secret)
    get_settings.cache_clear()

    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id
    run_tag = uuid.uuid4().hex[:8]
    conv_ext_id = f"conv_chaos_{run_tag}"
    bsuid = f"bsuid_chaos_{run_tag}"
    idem_key = f"idem_chaos_{run_tag}"
    supervisor_token = f"tok_sup_{run_tag}"
    viewer_token = f"tok_view_{run_tag}"

    payload = {
        "conversation": {"id": conv_ext_id},
        "contact": {"business_scoped_user_id": bsuid, "name": "Cliente Caos"},
        "message": {
            "id": f"wamid.chaos.{run_tag}",
            "type": "text",
            "timestamp": str(int(datetime.now(UTC).timestamp())),
            "text": {"body": "¿Cuál es el horario? Mi correo es caos@test.com"},
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = compute_kapso_signature(raw_body, secret)

    client = TestClient(app)
    trace_id: str | None = None

    try:
        # 1. Caos: 5 entregas duplicadas del mismo webhook -> solo 1 aceptada, 4 duplicadas
        statuses: list[str] = []
        for _ in range(5):
            r = client.post(
                "/webhooks/kapso",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Signature": sig,
                    "X-Idempotency-Key": idem_key,
                },
            )
            assert r.status_code == 200
            statuses.append(r.json()["status"])

        assert statuses.count("accepted") == 1
        assert statuses.count("duplicate") == 4

        # 2. Caos: Ollama caído -> turno degrada a no_llm sin perderse y se registra traza
        dead_graph = build_nova_graph(gateway=DeadOllamaGateway())
        turn_res = await run_agent_turn(
            dead_graph,
            tenant_id=tenant_id,
            conversation_id=conv_ext_id,
            customer_id=bsuid,
            user_input="¿Cuál es el horario? Mi correo es caos@test.com",
        )
        assert turn_res["model_used"] == "degraded:no_llm"

        async with get_db_connection(settings, register_pgvector=False) as conn:
            # Procesar bandeja de entrada -> exactamente 1 respuesta en outbox
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT id FROM conversations
                    WHERE tenant_id = %s AND external_conversation_id = %s
                    """,
                    (tenant_id, conv_ext_id),
                )
                conv_row = await cur.fetchone()
                assert conv_row is not None
                conv_db_id = int(conv_row["id"])

            outbox_id = await process_conversation_inbox(
                conn, tenant_id=tenant_id, conversation_db_id=conv_db_id
            )
            assert outbox_id is not None

            # Registrar traza reconstruible + alerta operativa
            trace_id = await record_turn_trace(
                conn,
                TurnTraceInput(
                    tenant_id=tenant_id,
                    conversation_id=conv_ext_id,
                    customer_id=bsuid,
                    turn_number=1,
                    route=str(turn_res["route"]),
                    route_source=str(turn_res["route_source"]),
                    route_reason=str(turn_res["route_reason"]),
                    model_tier=str(turn_res["model_tier"]),
                    model_used=str(turn_res["model_used"]),
                    used_fallback=bool(turn_res["used_fallback"]),
                    prompt_fingerprint=str(turn_res.get("prompt_fingerprint", "")),
                    degradation_mode="normal",
                    handoff_requested=bool(turn_res["handoff_requested"]),
                    prompt_tokens=0,
                    completion_tokens=0,
                    whatsapp_billable_messages=1,
                    latency_ms=42,
                    raw_input="¿Cuál es el horario? Mi correo es caos@test.com",
                    raw_output=str(turn_res["reply_text"]),
                ),
            )
            await emit_operational_alert(
                conn,
                tenant_id=tenant_id,
                severity="critical",
                alert_type="ollama_outage",
                message="Ollama no responde; degradado a no_llm",
                details={"trace_id": trace_id},
            )

            # Crear usuarios del panel para probar /ops/*
            payments_svc = PaymentsService()
            await payments_svc.create_panel_user(
                conn,
                tenant_id=tenant_id,
                username=f"sup_{run_tag}",
                role="supervisor",
                raw_token=supervisor_token,
            )
            await payments_svc.create_panel_user(
                conn,
                tenant_id=tenant_id,
                username=f"view_{run_tag}",
                role="viewer",
                raw_token=viewer_token,
            )
            await conn.commit()

        # 3. Reconstrucción de turno vía API (RF-09) con PII enmascarada
        trace_resp = client.get(
            f"/ops/traces/{trace_id}",
            headers={"X-Panel-Token": supervisor_token},
        )
        assert trace_resp.status_code == 200
        tr = trace_resp.json()["trace"]
        assert tr["model_used"] == "degraded:no_llm"
        assert "caos@test.com" not in tr["input_masked"]
        assert "c***@test.com" in tr["input_masked"]

        # 4. Tablero de métricas y costo
        metrics_resp = client.get(
            "/ops/metrics",
            headers={"X-Panel-Token": supervisor_token},
        )
        assert metrics_resp.status_code == 200
        m = metrics_resp.json()["metrics"]
        assert m["total_turns"] >= 1
        assert m["open_alerts"] >= 1

        # 5. Interruptor de emergencia: viewer -> 403; supervisor -> 200
        viewer_sw = client.post(
            "/ops/emergency-switch",
            headers={"X-Panel-Token": viewer_token},
            json={"mode": DegradationMode.HUMAN_ONLY.value, "reason": "test"},
        )
        assert viewer_sw.status_code == 403

        sup_sw = client.post(
            "/ops/emergency-switch",
            headers={"X-Panel-Token": supervisor_token},
            json={"mode": DegradationMode.HUMAN_ONLY.value, "reason": "Incidente simulado"},
        )
        assert sup_sw.status_code == 200
        assert sup_sw.json()["degradation_mode"] == "human_only"

        # Restaurar a normal
        restore_sw = client.post(
            "/ops/emergency-switch",
            headers={"X-Panel-Token": supervisor_token},
            json={"mode": DegradationMode.NORMAL.value, "reason": "Fin de prueba"},
        )
        assert restore_sw.status_code == 200
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            if trace_id:
                await cur.execute("DELETE FROM turn_traces WHERE trace_id = %s", (trace_id,))
                await cur.execute(
                    "DELETE FROM operational_alerts WHERE details_json->>'trace_id' = %s",
                    (trace_id,),
                )
            await cur.execute(
                "DELETE FROM panel_users WHERE username = ANY(%s)",
                ([f"sup_{run_tag}", f"view_{run_tag}"],),
            )
            await cur.execute(
                "DELETE FROM audit_logs WHERE actor_username = %s",
                (f"sup_{run_tag}",),
            )
            await cur.execute(
                """
                DELETE FROM outbox_messages
                WHERE conversation_id IN (
                    SELECT id FROM conversations WHERE external_conversation_id = %s
                )
                """,
                (conv_ext_id,),
            )
            await cur.execute(
                """
                DELETE FROM inbox_messages
                WHERE conversation_id IN (
                    SELECT id FROM conversations WHERE external_conversation_id = %s
                )
                """,
                (conv_ext_id,),
            )
            await cur.execute(
                "DELETE FROM conversations WHERE external_conversation_id = %s",
                (conv_ext_id,),
            )
            await cur.execute(
                "DELETE FROM customers WHERE business_scoped_user_id = %s",
                (bsuid,),
            )
            await cur.execute(
                "DELETE FROM webhook_idempotency WHERE tenant_id = %s AND idempotency_key = %s",
                (tenant_id, idem_key),
            )
            await conn.commit()
        get_settings.cache_clear()
        _ = channel_repo
