"""Pruebas completas de Fases 2 a 5 del Simulador WhatsApp (UI, adjuntos, 24 h, handoff y JSON)."""

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from nova.channel.kapso_adapter import KapsoAdapter
from nova.channel.kapso_parser import parse_kapso_webhook
from nova.channel.models import InteractiveListRow, InteractiveListSection
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.main import create_app
from nova.orchestration import turn_service
from nova.sim.media import (
    SIM_MAX_IMAGE_BYTES,
    SimMediaStore,
    SimMediaValidationError,
    get_builtin_sticker_bytes,
)
from nova.sim.scenarios import SAMPLE_PNG_BYTES, load_scenarios
from tests.test_agente_herramientas import Arm, texto


class SimFastGateway:
    """Gateway determinista para probar flujos completos del simulador sin latencia LLM."""

    def __init__(self) -> None:
        self.vueltas = 0

    async def tool_turn(self, **_: Any) -> Any:
        self.vueltas += 1
        return texto(f"Con gusto le ayudo con su consulta número {self.vueltas}.")

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


class SinLectura:
    """Lector de fotos que no sale a la red: el comprobante se registra sin datos leídos."""

    def __init__(self, _settings: Settings) -> None: ...

    async def clasificar_foto(self, _foto: bytes) -> tuple[str, str]:
        return "comprobante", ""

    async def extract(self, _foto: bytes) -> Any:
        raise RuntimeError("sin lector en pruebas")


async def _cleanup_sim_chat(tenant_id: str, chat_id: str) -> None:
    """Limpia filas creadas por un chat de prueba del simulador."""
    settings = get_settings()
    async with (
        get_db_connection(settings, register_pgvector=False) as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(
            """
            SELECT id, customer_id FROM conversations
            WHERE tenant_id = %s AND external_conversation_id = %s
            """,
            (tenant_id, chat_id),
        )
        conv = await cur.fetchone()
        await cur.execute(
            "DELETE FROM sim_messages WHERE tenant_id = %s AND chat_id = %s",
            (tenant_id, chat_id),
        )
        if conv is not None:
            cid = int(str(conv["id"]))
            cust_id = int(str(conv["customer_id"]))
            await cur.execute(
                "DELETE FROM turn_traces WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, str(cid)),
            )
            await cur.execute(
                "DELETE FROM audit_logs WHERE tenant_id = %s AND resource_id = %s",
                (tenant_id, str(cid)),
            )
            await cur.execute(
                """
                DELETE FROM media_files
                WHERE tenant_id = %s AND inbox_message_id IN (
                    SELECT id FROM inbox_messages WHERE conversation_id = %s
                )
                """,
                (tenant_id, cid),
            )
            await cur.execute(
                "DELETE FROM outbox_messages WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, cid),
            )
            await cur.execute(
                "DELETE FROM inbox_messages WHERE tenant_id = %s AND conversation_id = %s",
                (tenant_id, cid),
            )
            await cur.execute("DELETE FROM conversations WHERE id = %s", (cid,))
            await cur.execute("DELETE FROM customers WHERE id = %s", (cust_id,))
        await conn.commit()


# ---------------------------------------------------------------------------
# Pruebas unitarias (CI-safe, sin base de datos)
# ---------------------------------------------------------------------------
def test_sim_media_store_limits_and_types(tmp_path: Path) -> None:
    store = SimMediaStore(tmp_path / "sim_media")

    img = store.save(content=SAMPLE_PNG_BYTES, mime_type="image/png", filename="voucher.png")
    assert img.kind == "image"
    loaded_meta, loaded_bytes = store.load(img.media_id)
    assert loaded_meta.mime_type == "image/png"
    assert loaded_bytes == SAMPLE_PNG_BYTES

    pdf = store.save(content=b"%PDF-1.4 sample", mime_type="application/pdf", filename="doc.pdf")
    assert pdf.kind == "document"

    sticker_bytes = get_builtin_sticker_bytes("pago")
    st = store.save(content=sticker_bytes, mime_type="image/webp", as_sticker=True)
    assert st.kind == "sticker"

    # Límite de imagen: 5 MB (§3.2)
    with pytest.raises(SimMediaValidationError):
        store.save(
            content=b"x" * (SIM_MAX_IMAGE_BYTES + 1),
            mime_type="image/jpeg",
            filename="huge.jpg",
        )

    # Tipo no soportado -> avisa y no acepta
    with pytest.raises(SimMediaValidationError):
        store.save(content=b"MZ...", mime_type="application/x-msdownload", filename="app.exe")


async def test_kapso_adapter_send_list_payload() -> None:
    captured: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": "wamid.list.1"}]})

    settings = Settings(
        kapso_api_key=SecretStr("k"),
        kapso_phone_number_id="12345",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = KapsoAdapter(settings, client=http)
        ext_id = await adapter.send_list(
            "+51999111222",
            "Selecciona entrega:",
            "Ver opciones",
            [
                InteractiveListSection(
                    title="Entregas",
                    rows=[
                        InteractiveListRow(id="r1", title="Recojo", description="Gratis"),
                        InteractiveListRow(id="r2", title="Delivery", description="Por zona"),
                    ],
                )
            ],
        )
    assert ext_id == "wamid.list.1"
    assert captured[0]["type"] == "interactive"


def test_parser_supports_quote_reaction_location_and_contacts() -> None:
    # 1. Cita (context.id)
    quoted = parse_kapso_webhook(
        {
            "contact": {"phone_number": "+51999111222"},
            "message": {
                "id": "m_q",
                "type": "text",
                "context": {"id": "wamid.original.99"},
                "text": {"body": "Me refiero a este"},
            },
        },
        tenant_id="default",
        idempotency_key="iq",
    )
    assert quoted[0].reply_to_message_id == "wamid.original.99"

    # 2. Reacción con emoji
    react = parse_kapso_webhook(
        {
            "contact": {"phone_number": "+51999111222"},
            "message": {
                "id": "m_r",
                "type": "reaction",
                "reaction": {"message_id": "wamid.original.99", "emoji": "👍"},
            },
        },
        tenant_id="default",
        idempotency_key="ir",
    )
    assert react[0].message_type == "reaction"
    assert react[0].reaction_emoji == "👍"
    assert react[0].reaction_target_id == "wamid.original.99"

    # 3. Ubicación y Contacto
    loc = parse_kapso_webhook(
        {
            "contact": {"phone_number": "+51999111222"},
            "message": {
                "id": "m_l",
                "type": "location",
                "location": {"latitude": -12.12, "longitude": -77.03, "name": "Tienda"},
            },
        },
        tenant_id="default",
        idempotency_key="il",
    )
    assert loc[0].message_type == "location"
    assert loc[0].location_data is not None
    assert loc[0].location_data["name"] == "Tienda"

    cnt = parse_kapso_webhook(
        {
            "contact": {"phone_number": "+51999111222"},
            "message": {
                "id": "m_c",
                "type": "contacts",
                "contacts": [{"name": {"formatted_name": "María"}}],
            },
        },
        tenant_id="default",
        idempotency_key="ic",
    )
    assert cnt[0].message_type == "contacts"
    assert "María" in (cnt[0].text or "")


def test_sim_full_ui_and_json_scenarios_loaded() -> None:
    app = create_app(Settings(nova_env="development"))
    client = TestClient(app)
    html = client.get("/sim").text
    assert 'maxlength="4096"' in html
    assert "stageAndUploadFile" in html
    assert "runSelectedScenario" in html
    assert "sendHumanReply" in html

    scenarios = load_scenarios()
    ids = {s["id"] for s in scenarios}
    assert "compra_completa_comprobante_duplicado" in ids
    assert "ventana_24h_y_error_131047" in ids
    assert "handoff_silencio_y_agente_humano" in ids


# ---------------------------------------------------------------------------
# Pruebas de integración extremo a extremo (Fases 2, 3, 4 y 5 con PostgreSQL)
# ---------------------------------------------------------------------------
@pytest.mark.integration
async def test_sim_phases_2_3_4_features_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verifica multi-chat BSUID, borrar, ráfagas, firma 401, citas, reacciones, audio y listas."""
    monkeypatch.setenv("NOVA_ENV", "development")
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", "sim_full_secret")
    monkeypatch.setenv("KAPSO_API_KEY", "sim_full_api_key")
    monkeypatch.setenv("KAPSO_PHONE_NUMBER_ID", "sim_phone_full")
    get_settings.cache_clear()

    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id
    run_tag = uuid.uuid4().hex[:8]
    chat_id = f"sim_bsuid_chat_{run_tag}"
    bsuid = f"bsuid_only_{run_tag}"

    sim_app = create_app(settings)
    sim_app.state.sim_model_gateway = SimFastGateway()
    arm = Arm()
    sim_app.state.sim_arm_client = arm
    monkeypatch.setattr(turn_service, "ClaudeVisionReceiptExtractor", SinLectura)
    sim_app.state.sim_media_store = SimMediaStore(tmp_path / "media")

    try:
        transport = httpx.ASGITransport(app=sim_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://sim.test") as client:
            # 1. Firma inválida simulada -> 401
            bad_sig = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": None,
                    "business_scoped_user_id": bsuid,
                    "text": "intento corrupto",
                    "simulate_invalid_signature": True,
                },
            )
            assert bad_sig.status_code == 401

            # 2. Ráfaga de 3 mensajes de un cliente solo con BSUID -> 1 solo turno agrupado
            burst_resp = await client.post(
                "/sim/burst",
                json={
                    "chat_id": chat_id,
                    "phone_number": None,
                    "business_scoped_user_id": bsuid,
                    "display_name": "Cliente BSUID",
                    "texts": ["Hola", "quiero cotizar", "dos mochilas"],
                },
            )
            assert burst_resp.status_code == 200
            assert burst_resp.json()["burst_count"] == 3
            assert burst_resp.json()["route"] == "herramientas"

            msgs_after_burst = (
                await client.get("/sim/messages", params={"chat_id": chat_id})
            ).json()["messages"]
            # 3 entrantes + 1 sola respuesta agrupada de Nova = 4 burbujas
            assert len(msgs_after_burst) == 4
            first_msg_id = int(msgs_after_burst[0]["id"])
            nova_ext_id = str(msgs_after_burst[-1]["external_message_id"])

            # 3. Cita (reply_to_id) + Reacción con emoji + Eliminar mensaje
            quote_resp = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": None,
                    "business_scoped_user_id": bsuid,
                    "text": "¿Tienen en color negro?",
                    "reply_to_id": nova_ext_id,
                },
            )
            assert quote_resp.status_code == 200

            react_resp = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": None,
                    "business_scoped_user_id": bsuid,
                    "message_type": "reaction",
                    "reaction_target_id": nova_ext_id,
                    "reaction_emoji": "❤️",
                },
            )
            assert react_resp.status_code == 200
            assert react_resp.json()["status"] == "reaction_applied"

            del_resp = await client.delete(f"/sim/messages/{first_msg_id}")
            assert del_resp.status_code == 200
            assert del_resp.json()["deleted"]["delivery_status"] == "deleted"
            assert del_resp.json()["deleted"]["text_body"] == "Se eliminó este mensaje"

            # 4. Inyectar lista interactiva y responder con list_reply
            list_inj = await client.post(
                "/sim/inject-outbound",
                json={
                    "chat_id": chat_id,
                    "recipient": bsuid,
                    "delivery_mode": "list",
                    "body_text": "Elige modalidad:",
                    "button_text": "Modalidades",
                    "sections": [
                        {
                            "title": "Entrega",
                            "rows": [{"id": "recojo_1", "title": "Recojo en tienda"}],
                        }
                    ],
                },
            )
            assert list_inj.status_code == 200

            list_click = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": None,
                    "business_scoped_user_id": bsuid,
                    "message_type": "interactive",
                    "list_reply_id": "recojo_1",
                    "text": "Recojo en tienda",
                },
            )
            assert list_click.status_code == 200

            # 5. Nota de voz con transcripción + Sticker + Ubicación + Contacto
            aud_up = await client.post(
                "/sim/media",
                content=b"OggS\x00\x02fake-audio-bytes",
                headers={"Content-Type": "audio/ogg", "X-Filename": "voz.ogg"},
            )
            assert aud_up.status_code == 200
            aud_send = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": None,
                    "business_scoped_user_id": bsuid,
                    "message_type": "audio",
                    "media_id": aud_up.json()["media_id"],
                    "transcription": "Ya hice la transferencia por Yape",
                },
            )
            assert aud_send.status_code == 200
            assert aud_send.json()["route"] == "herramientas"

            st_send = await client.post(
                "/sim/send",
                json={
                    "chat_id": chat_id,
                    "phone_number": None,
                    "business_scoped_user_id": bsuid,
                    "message_type": "sticker",
                    "sticker_id": "pago",
                },
            )
            assert st_send.status_code == 200

            # 6. Verificar panel de depuración (/sim/debug) y lista de chats (/sim/chats)
            dbg = (await client.get("/sim/debug", params={"chat_id": chat_id})).json()
            assert dbg["exists"] is True
            assert dbg["customer_bsuid"] == bsuid
            assert dbg["latest_trace"] is not None
            assert dbg["counts"]["media"] >= 1

            chats = (await client.get("/sim/chats")).json()["chats"]
            assert any(c["chat_id"] == chat_id for c in chats)
    finally:
        await _cleanup_sim_chat(tenant_id, chat_id)
        get_settings.cache_clear()


@pytest.mark.integration
@pytest.mark.parametrize(
    "scenario_id",
    [
        "compra_completa_comprobante_duplicado",
        "ventana_24h_y_error_131047",
        "handoff_silencio_y_agente_humano",
    ],
)
async def test_sim_phase5_saved_json_scenarios_run_automatically(
    scenario_id: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Criterio Fase 5 y Cierre (§8): los escenarios JSON corren por API y pasan completos."""
    monkeypatch.setenv("NOVA_ENV", "development")
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", "sim_scenario_secret")
    monkeypatch.setenv("KAPSO_API_KEY", "sim_scenario_api_key")
    monkeypatch.setenv("KAPSO_PHONE_NUMBER_ID", "sim_phone_sc")
    monkeypatch.setenv("ARM_API_KEY", "")
    get_settings.cache_clear()

    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id
    chat_id = f"sim_ci_{scenario_id[:10]}_{uuid.uuid4().hex[:6]}"

    sim_app = create_app(settings)
    sim_app.state.sim_model_gateway = SimFastGateway()
    arm = Arm()
    sim_app.state.sim_arm_client = arm
    monkeypatch.setattr(turn_service, "ClaudeVisionReceiptExtractor", SinLectura)
    sim_app.state.sim_media_store = SimMediaStore(tmp_path / "sc_media")

    try:
        transport = httpx.ASGITransport(app=sim_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://sim.test") as client:
            resp = await client.post(
                f"/sim/scenarios/{scenario_id}/run",
                params={"chat_id": chat_id},
            )
            assert resp.status_code == 200
            report = resp.json()
            failed_steps = [s for s in report["steps"] if not s["passed"]]
            assert report["passed"] is True, f"Pasos fallidos en {scenario_id}: {failed_steps}"
        if scenario_id == "compra_completa_comprobante_duplicado":
            assert len(arm.comprobantes) == 1  # el reenvío no lo registra otra vez
        if scenario_id == "handoff_silencio_y_agente_humano":
            assert len(arm.personas) == 1
    finally:
        await _cleanup_sim_chat(tenant_id, chat_id)
        get_settings.cache_clear()
