"""Pruebas de la sesión del simulador: negocio del ARM + teléfono al entrar al chat."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from nova.config import Settings
from nova.main import create_app
from nova.sim import arm_dev
from nova.sim import repository as sim_repo
from nova.sim import session as sim_session


@pytest.fixture(autouse=True)
def _clean_session() -> Iterator[None]:
    sim_session.reset_all()
    yield
    sim_session.reset_all()


def _settings(**kw: Any) -> Settings:
    return Settings(
        nova_env="development",
        nova_default_tenant_id="ferreteria-prueba",
        arm_api_key=SecretStr("clave-global"),
        arm_dev_token=SecretStr("token-dev"),
        **kw,
    )


# ---------- sesión en memoria ----------


def test_normalize_phone_accepts_formats_and_rejects_garbage() -> None:
    assert sim_session.normalize_phone("+591 7000-0000") == "+59170000000"
    assert sim_session.normalize_phone("(591) 70000000") == "+59170000000"
    for bad in ("", "abc", "123", "+1234567890123456", "591-70x00000"):
        with pytest.raises(ValueError):
            sim_session.normalize_phone(bad)


def test_active_tenant_and_api_key_follow_the_session() -> None:
    cfg = _settings()
    assert sim_session.active_tenant(cfg) == "ferreteria-prueba"
    assert sim_session.api_key_for("ferreteria-prueba", cfg) == "clave-global"
    assert sim_session.api_key_for("otro-negocio", cfg) == ""

    sess = sim_session.SimSession("otro-negocio", "Otro", "+59170000000")
    sim_session.set_session(sess, "clave-otro")
    assert sim_session.active_tenant(cfg) == "otro-negocio"
    assert sim_session.api_key_for("otro-negocio", cfg) == "clave-otro"
    assert sess.chat_id == "sim_59170000000"

    sim_session.clear_session()
    assert sim_session.active_tenant(cfg) == "ferreteria-prueba"


# ---------- cliente de las rutas de desarrollo del ARM ----------


async def test_arm_dev_sends_token_and_parses_negocios() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["token"] = req.headers.get("x-dev-token")
        seen["path"] = req.url.path
        return httpx.Response(
            200, json={"negocios": [{"tenantId": "a", "nombre": "A", "estado": "publicado"}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        negocios = await arm_dev.list_negocios(_settings(), client=http)
    assert negocios == [{"tenantId": "a", "nombre": "A", "estado": "publicado"}]
    assert seen == {"token": "token-dev", "path": "/api/dev/negocios"}


async def test_arm_dev_requires_token_and_explains_a_disabled_arm() -> None:
    no_token = Settings(nova_env="development", arm_dev_token=SecretStr(""))
    with pytest.raises(arm_dev.ArmDevError, match="ARM_DEV_TOKEN"):
        await arm_dev.list_negocios(no_token)

    def disabled(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(disabled)) as http:
        with pytest.raises(arm_dev.ArmDevError, match="reinícialo"):
            await arm_dev.list_negocios(_settings(), client=http)


async def test_arm_dev_issue_credential_posts_the_tenant() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(req.content)
        return httpx.Response(
            200,
            json={"tenantId": "a", "nombre": "A", "clave": "arm_live_x", "prefijo": "arm_live_x"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        cred = await arm_dev.issue_credential(_settings(), "a", client=http)
    assert seen["body"] == {"tenantId": "a"}
    assert cred["clave"] == "arm_live_x"


# ---------- endpoints /sim/negocios y /sim/session ----------


def test_session_endpoints_flow_and_never_leak_the_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_list(_s: Settings) -> list[dict[str, str]]:
        return [{"tenantId": "ferreteria-b", "nombre": "Ferretería B", "estado": "publicado"}]

    async def fake_issue(_s: Settings, tenant_id: str) -> dict[str, str]:
        return {
            "tenantId": tenant_id,
            "nombre": "Ferretería B",
            "clave": "arm_live_secreta",
            "prefijo": "arm_live_secret",
        }

    async def fake_ensure(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(sim_repo, "ensure_tenant", fake_ensure)
    monkeypatch.setattr(arm_dev, "list_negocios", fake_list)
    monkeypatch.setattr(arm_dev, "issue_credential", fake_issue)

    client = TestClient(create_app(_settings()))
    assert client.get("/sim/session").json() == {"session": None}
    assert client.get("/sim/negocios").json()["negocios"][0]["tenantId"] == "ferreteria-b"

    resp = client.post(
        "/sim/session", json={"tenant_id": "ferreteria-b", "phone_number": "591 7000 0000"}
    )
    assert resp.status_code == 200
    session = resp.json()["session"]
    assert session == {
        "tenant_id": "ferreteria-b",
        "tenant_name": "Ferretería B",
        "phone_number": "+59170000000",
        "chat_id": "sim_59170000000",
    }
    assert "arm_live_secreta" not in resp.text
    assert client.get("/sim/session").json()["session"]["tenant_id"] == "ferreteria-b"

    assert client.delete("/sim/session").json() == {"session": None}
    assert client.get("/sim/session").json() == {"session": None}


def test_session_rejects_bad_phone_and_reports_arm_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(_settings()))
    bad = client.post("/sim/session", json={"tenant_id": "ferreteria-b", "phone_number": "abc"})
    assert bad.status_code == 422

    async def failing(_s: Settings, _t: str) -> dict[str, str]:
        raise arm_dev.ArmDevError("El negocio no existe")

    monkeypatch.setattr(arm_dev, "issue_credential", failing)
    resp = client.post("/sim/session", json={"tenant_id": "no-existe", "phone_number": "70000000"})
    assert resp.status_code == 502
    assert "no existe" in resp.json()["detail"]
    assert sim_session.get_session() is None


def test_entry_screen_is_served() -> None:
    html = TestClient(create_app(_settings())).get("/sim").text
    assert "Entrar al chat" in html
    assert "/sim/negocios" in html


# ---------- el negocio elegido llega hasta Nova (integración) ----------


@pytest.mark.integration
async def test_message_runs_under_the_negocio_chosen_at_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entro con un negocio y un teléfono: chat, conversación y respuesta son de ese negocio."""
    import uuid

    from nova.config import get_settings
    from nova.infra.db import get_db_connection
    from tests.test_agente_herramientas import Arm
    from tests.test_sim_phase1 import SimStubGateway

    monkeypatch.setenv("NOVA_ENV", "development")
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", "sim_session_test_secret")
    monkeypatch.setenv("KAPSO_API_KEY", "sim_session_api_key")
    monkeypatch.setenv("KAPSO_PHONE_NUMBER_ID", "sim_phone_test")
    get_settings.cache_clear()
    settings = get_settings()

    tag = uuid.uuid4().hex[:8]
    tenant_id = f"sim-negocio-{tag}"
    phone_digits = f"59177{int(tag[:6], 16) % 1_000_000:06d}"

    async def fake_issue(_s: Settings, tid: str) -> dict[str, str]:
        return {"tenantId": tid, "nombre": "Negocio Sim", "clave": "arm_live_fake", "prefijo": "x"}

    monkeypatch.setattr(arm_dev, "issue_credential", fake_issue)

    app = create_app(settings)
    app.state.sim_model_gateway = SimStubGateway()
    app.state.sim_arm_client = Arm()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://sim.test") as client:
            started = await client.post(
                "/sim/session", json={"tenant_id": tenant_id, "phone_number": f"+{phone_digits}"}
            )
            assert started.status_code == 200
            session = started.json()["session"]
            assert session["chat_id"] == f"sim_{phone_digits}"

            sent = await client.post(
                "/sim/send",
                json={
                    "chat_id": session["chat_id"],
                    "phone_number": session["phone_number"],
                    "text": "hola",
                },
            )
            assert sent.status_code == 200, sent.text
            assert sent.json()["status"] == "processed"

            msgs = (
                await client.get("/sim/messages", params={"chat_id": session["chat_id"]})
            ).json()
            assert [m["direction"] for m in msgs["messages"]] == ["inbound", "outbound"]
            chats = (await client.get("/sim/chats")).json()["chats"]
            assert [c["chat_id"] for c in chats] == [session["chat_id"]]

        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT tenant_id FROM conversations WHERE external_conversation_id = %s",
                (session["chat_id"],),
            )
            rows = await cur.fetchall()
            assert [r["tenant_id"] for r in rows] == [tenant_id]
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            for table in ("sim_messages", "webhook_idempotency", "turn_traces"):
                await cur.execute(f"DELETE FROM {table} WHERE tenant_id = %s", (tenant_id,))  # noqa: S608
            await cur.execute(
                "DELETE FROM outbox_messages WHERE conversation_id IN "
                "(SELECT id FROM conversations WHERE tenant_id = %s)",
                (tenant_id,),
            )
            await cur.execute(
                "DELETE FROM inbox_messages WHERE conversation_id IN "
                "(SELECT id FROM conversations WHERE tenant_id = %s)",
                (tenant_id,),
            )
            await cur.execute("DELETE FROM conversations WHERE tenant_id = %s", (tenant_id,))
            await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (tenant_id,))
            await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()
        get_settings.cache_clear()
