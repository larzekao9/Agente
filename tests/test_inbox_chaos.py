"""Pruebas de caos del inbox durable (Agente #9).

Solo corren contra la base del agente de un sandbox aislado (`scripts/chaos_inbox.py`):
nunca contra la base de desarrollo. El turno del agente se reemplaza por uno falso para
provocar fallos, cuelgues y caídas en momentos exactos; inbox, outbox, memoria, checkpoint,
bloqueos y worker son los reales.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.base import empty_checkpoint

from nova.arm.client import ArmApiError, ArmUnavailableError
from nova.channel.delivery import mark_stale_sending
from nova.channel.dispatcher import dispatch_outbox_batch
from nova.channel.inbox_state import register_attempt
from nova.channel.models import ChannelSendError
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import ChatMessage, ChatResponse, ModelUnavailableError
from nova.main import app
from nova.orchestration import turn_service
from nova.orchestration.graph import make_thread_id
from nova.security.webhook_auth import compute_kapso_signature

_SANDBOX_DB = re.compile(r"/nova_eval_agent_([a-f0-9]{12})(\?|$)")
_sandbox = os.environ.get("NOVA_CHAOS_SANDBOX", "")
_match = _SANDBOX_DB.search(os.environ.get("DATABASE_URL", ""))
pytestmark = [
    pytest.mark.chaos,
    pytest.mark.skipif(
        not (_sandbox and _match and _match.group(1) == _sandbox),
        reason="Solo contra un sandbox aislado: usar scripts/chaos_inbox.py",
    ),
]

SECRET = "chaos_inbox_secret"
TENANT = "chaos-inbox"


class FakeGateway:
    async def chat(self, messages: list[ChatMessage], **_: Any) -> ChatResponse:
        raise ModelUnavailableError("sin modelo en las pruebas de caos")

    async def embed(self, text: str) -> list[float]:
        raise ModelUnavailableError("sin modelo en las pruebas de caos")

    async def health(self) -> bool:
        return False


class FakeAdapter:
    """Kapso falso. `fail` = textos que fallan con un 500 (reintentable)."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.fail: set[str] = set()

    async def send_text(self, recipient: str, text: str) -> str:
        if any(f in text for f in self.fail):
            raise ChannelSendError("Kapso caído", status_code=500)
        self.sent.append(text)
        return f"wamid.out.{uuid.uuid4().hex[:10]}"

    async def send_buttons(self, recipient: str, body_text: str, buttons: Any) -> str:
        return await self.send_text(recipient, body_text)

    async def send_template(
        self,
        recipient: str,
        template_name: str,
        language_code: str = "es",
        body_params: list[str] | None = None,
    ) -> str:
        return await self.send_text(recipient, template_name)


class FakeTurn:
    """Reemplaza al grafo: guarda cada llamada y hace lo que la prueba pida."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.plan: list[Any] = []  # por llamada: None (responde), excepción, o corrutina
        self.delay = 0.0

    async def __call__(self, graph: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        step = self.plan.pop(0) if self.plan else None
        if self.delay:
            await asyncio.sleep(self.delay)
        if callable(step):
            await step(graph, kwargs)
        elif isinstance(step, BaseException):
            raise step
        # Successful graph turns persist a checkpoint before staged publication.
        # Fault injection above must still abort before this success path.
        await graph.checkpointer.aput(
            {"configurable": {"thread_id": kwargs["thread_id"], "checkpoint_ns": ""}},
            empty_checkpoint(),
            {"source": "chaos_fake_turn"},
            {},
        )
        return {"reply_text": f"eco: {kwargs['user_input']}", "route": "atencion"}


@pytest.fixture
async def cfg(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("KAPSO_WEBHOOK_SECRET", SECRET)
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


def _payload(chat: str, text: str, msg_id: str) -> bytes:
    return json.dumps(
        {
            "conversation": {"id": chat},
            "contact": {"business_scoped_user_id": f"bsuid_{chat}", "name": "Cliente Caos"},
            "message": {
                "id": msg_id,
                "type": "text",
                "timestamp": str(int(datetime.now(UTC).timestamp())),
                "text": {"body": text},
            },
        }
    ).encode("utf-8")


def webhook(chat: str, text: str, msg_id: str | None = None) -> dict[str, Any]:
    """POST real al webhook. Sin procesar: simula que el proceso cae después del 200."""
    msg_id = msg_id or f"wamid.in.{uuid.uuid4().hex[:12]}"
    body = _payload(chat, text, msg_id)
    resp = TestClient(app).post(
        "/webhooks/kapso",
        content=body,
        headers={
            "X-Webhook-Signature": compute_kapso_signature(body, SECRET),
            "X-Idempotency-Key": msg_id,
            "X-Sim-Tenant-Id": TENANT,
            "X-Sim-Defer-Processing": "1",
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200
    data: dict[str, Any] = resp.json()
    return data


def new_chat() -> str:
    return f"chaos_{uuid.uuid4().hex[:10]}"


async def q(cfg: Settings, sql: str, *args: Any) -> list[dict[str, Any]]:
    async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute(sql, args)
        rows = list(await cur.fetchall()) if cur.description else []
        await conn.commit()
    return rows


async def conv_id(cfg: Settings, chat: str) -> int:
    rows = await q(
        cfg,
        "SELECT id FROM conversations WHERE tenant_id = %s AND external_conversation_id = %s",
        TENANT,
        chat,
    )
    return int(rows[0]["id"])


async def inbox(cfg: Settings, conv: int) -> list[dict[str, Any]]:
    return await q(
        cfg,
        "SELECT id, status, attempts, next_attempt_at, last_error_code, lease_expires_at "
        "FROM inbox_messages WHERE conversation_id = %s ORDER BY id",
        conv,
    )


async def outbox(cfg: Settings, conv: int) -> list[dict[str, Any]]:
    return await q(
        cfg,
        "SELECT id, status, payload_json->>'text' AS text FROM outbox_messages "
        "WHERE conversation_id = %s ORDER BY id",
        conv,
    )


async def turn(
    cfg: Settings, conv: int, adapter: FakeAdapter | None = None, **kw: Any
) -> dict[str, Any] | None:
    return await turn_service.process_webhook_turn(
        tenant_id=TENANT,
        conversation_db_id=conv,
        gateway=FakeGateway(),
        adapter=adapter,
        settings=cfg,
        **kw,
    )


async def sweep(cfg: Settings, adapter: FakeAdapter | None = None) -> int:
    return await turn_service.sweep_inbox(
        cfg,
        gateway=FakeGateway(),
        adapter=adapter,
    )


async def retry_now(cfg: Settings, conv: int) -> None:
    await q(
        cfg,
        "UPDATE inbox_messages SET next_attempt_at = now() WHERE conversation_id = %s",
        conv,
    )


# 1. Webhook duplicado ×5 → una sola fila.
async def test_duplicate_webhook_five_times_stores_one_message(cfg: Settings) -> None:
    chat, msg = new_chat(), f"wamid.dup.{uuid.uuid4().hex[:8]}"
    results = [webhook(chat, "hola", msg) for _ in range(5)]
    assert [r["status"] for r in results].count("duplicate") == 4
    assert len(await inbox(cfg, await conv_id(cfg, chat))) == 1


# 2. Caída después del 200: el worker lo procesa sin intervención.
async def test_crash_after_200_is_recovered_by_worker(cfg: Settings, fake_turn: FakeTurn) -> None:
    chat = new_chat()
    webhook(chat, "¿tienen martillos?")
    conv = await conv_id(cfg, chat)
    assert (await inbox(cfg, conv))[0]["status"] == "pending"
    adapter = FakeAdapter()
    assert await sweep(cfg, adapter) >= 1
    rows = await inbox(cfg, conv)
    assert rows[0]["status"] == "processed" and rows[0]["attempts"] == 1
    # El barrido atiende también lo que otras pruebas dejaron pendiente: solo cuenta lo nuestro.
    assert adapter.sent.count("eco: ¿tienen martillos?") == 1
    assert [o["status"] for o in await outbox(cfg, conv)] == ["sent"]


# 3a. El proceso cae tras tomar el mensaje: el lease vence y otro worker lo termina.
async def test_worker_dies_after_claim_lease_expires(cfg: Settings, fake_turn: FakeTurn) -> None:
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        claim = await register_attempt(
            conn, tenant_id=TENANT, conversation_id=conv, lease_seconds=60, max_attempts=3
        )
        await conn.commit()
    assert claim.status == "claimed"
    # Lease vigente: nadie más lo toma.
    assert await sweep(cfg) == 0 and fake_turn.calls == []
    await q(
        cfg,
        "UPDATE inbox_messages SET lease_expires_at = now() - interval '1 second' "
        "WHERE conversation_id = %s",
        conv,
    )
    assert await sweep(cfg) == 1
    rows = await inbox(cfg, conv)
    assert rows[0]["status"] == "processed" and rows[0]["attempts"] == 2


# 3b. Turno colgado: se corta al vencer el lease y queda para reintento.
async def test_hung_turn_is_cut_and_scheduled_for_retry(cfg: Settings, fake_turn: FakeTurn) -> None:
    short = cfg.model_copy(update={"turn_timeout_seconds": 0.5, "inbox_lease_margin_seconds": 5})
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    fake_turn.delay = 60
    assert await turn(short, conv) is None
    row = (await inbox(cfg, conv))[0]
    assert row["status"] == "pending" and row["attempts"] == 1
    assert row["last_error_code"] == "TimeoutError" and row["next_attempt_at"] is not None
    assert await outbox(cfg, conv) == []
    # Ningún bloqueo quedó tomado: el reintento corre enseguida.
    fake_turn.delay = 0
    await retry_now(cfg, conv)
    assert (await turn(cfg, conv) or {}).get("status") == "processed"


# 4. Dos workers a la vez sobre la misma conversación: un turno y una respuesta.
async def test_two_workers_same_conversation_single_turn(
    cfg: Settings, fake_turn: FakeTurn
) -> None:
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    fake_turn.delay = 0.5
    adapter = FakeAdapter()
    await asyncio.gather(sweep(cfg, adapter), sweep(cfg, adapter), turn(cfg, conv, adapter))
    assert len(fake_turn.calls) == 1
    assert adapter.sent == ["eco: hola"]
    assert len(await outbox(cfg, conv)) == 1


# 5. Error transitorio del ARM o del modelo: reintento con espera y sin duplicados.
@pytest.mark.parametrize(
    "error",
    [ArmUnavailableError("ARM caído"), ModelUnavailableError("modelo caído")],
    ids=["arm", "modelo"],
)
async def test_transient_error_retries_with_backoff(
    cfg: Settings, fake_turn: FakeTurn, error: Exception
) -> None:
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    fake_turn.plan = [error]
    assert await turn(cfg, conv) is None
    row = (await inbox(cfg, conv))[0]
    assert row["status"] == "pending" and row["last_error_code"] == type(error).__name__
    # Todavía no toca: ni el worker ni el webhook lo adelantan.
    assert await sweep(cfg) == 0
    assert (await turn(cfg, conv) or {}).get("status") == "retry_scheduled"
    await retry_now(cfg, conv)
    adapter = FakeAdapter()
    assert await sweep(cfg, adapter) == 1
    assert adapter.sent == ["eco: hola"] and len(await outbox(cfg, conv)) == 1
    assert (await inbox(cfg, conv))[0]["attempts"] == 2


# 5b. Error permanente o intentos agotados: fallido, pasa a una persona y alerta.
async def test_permanent_failure_alerts_and_hands_off_only_with_destination(
    cfg: Settings, fake_turn: FakeTurn
) -> None:
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    fake_turn.plan = [ArmUnavailableError("caído")] * 3
    for _ in range(3):
        await turn(cfg, conv)
        await retry_now(cfg, conv)
    row = (await inbox(cfg, conv))[0]
    assert row["status"] == "failed" and row["attempts"] == 3
    # Sin destino humano (Agente #10, decisión 3): solo la alerta; Nova no queda en silencio.
    status = await q(cfg, "SELECT status FROM conversations WHERE id = %s", conv)
    assert status[0]["status"] == "open"
    alerts = await q(
        cfg,
        "SELECT details_json FROM operational_alerts WHERE alert_type = 'inbox_failed' "
        "AND tenant_id = %s ORDER BY id DESC LIMIT 1",
        TENANT,
    )
    assert alerts and alerts[0]["details_json"]["conversation_id"] == conv
    assert alerts[0]["details_json"]["handoff"] is False
    # Un error de contrato no se reintenta.
    chat2 = new_chat()
    webhook(chat2, "hola")
    conv2 = await conv_id(cfg, chat2)
    fake_turn.plan = [ArmApiError(status_code=422, codigo="datos_invalidos", message="inválido")]
    await turn(cfg, conv2)
    assert (await inbox(cfg, conv2))[0]["status"] == "failed"


# 6. Mensajes que llegan durante un turno: orden conservado, un turno a la vez.
async def test_messages_during_turn_keep_order(cfg: Settings, fake_turn: FakeTurn) -> None:
    chat = new_chat()
    webhook(chat, "uno")
    conv = await conv_id(cfg, chat)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def pause_first_turn(graph: Any, kwargs: dict[str, Any]) -> None:
        entered.set()
        await release.wait()

    fake_turn.plan = [pause_first_turn]
    adapter = FakeAdapter()
    first = asyncio.create_task(turn(cfg, conv, adapter))
    second: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        webhook(chat, "dos")
        assert [r["status"] for r in await inbox(cfg, conv)] == ["processing", "pending"]
        second = asyncio.create_task(turn(cfg, conv, adapter))
        # A live lease may defer the second webhook to the durable worker.
        await asyncio.wait_for(asyncio.shield(second), timeout=5)
        assert [c["user_input"] for c in fake_turn.calls] == ["uno"]
        assert [r["status"] for r in await inbox(cfg, conv)] == ["processing", "pending"]
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second is not None else []))
    assert [r["status"] for r in await inbox(cfg, conv)] == ["processed", "pending"]
    assert adapter.sent == ["eco: uno"]
    await sweep(cfg, adapter)
    assert [c["user_input"] for c in fake_turn.calls] == ["uno", "dos"]
    assert adapter.sent == ["eco: uno", "eco: dos"]
    rows = await inbox(cfg, conv)
    assert [r["status"] for r in rows] == ["processed", "processed"]
    assert [r["attempts"] for r in rows] == [1, 1]
    assert [o["status"] for o in await outbox(cfg, conv)] == ["sent", "sent"]


# 7. Conversación con una persona: no se invoca al agente.
async def test_handoff_conversation_does_not_call_agent(cfg: Settings, fake_turn: FakeTurn) -> None:
    chat = new_chat()
    webhook(chat, "hola")
    conv = await conv_id(cfg, chat)
    await q(cfg, "UPDATE conversations SET status = 'handoff' WHERE id = %s", conv)
    await sweep(cfg)
    assert [c for c in fake_turn.calls if int(c["conversation_id"]) == conv] == []
    assert (await inbox(cfg, conv))[0]["status"] == "processed"
    assert await outbox(cfg, conv) == []


# 8a. Fallo de envío: lo siguiente de esa conversación espera; nada sale desordenado.
async def test_send_failure_blocks_later_messages(cfg: Settings, fake_turn: FakeTurn) -> None:
    chat = new_chat()
    webhook(chat, "uno")
    conv = await conv_id(cfg, chat)
    adapter = FakeAdapter()
    adapter.fail = {"eco: uno"}
    await turn(cfg, conv, adapter)
    webhook(chat, "dos")
    await turn(cfg, conv, adapter)
    assert adapter.sent == []
    assert [o["status"] for o in await outbox(cfg, conv)] == ["pending", "pending"]
    adapter.fail = set()
    await q(
        cfg, "UPDATE outbox_messages SET next_attempt_at = now() WHERE conversation_id = %s", conv
    )
    mine = [int(o["id"]) for o in await outbox(cfg, conv)]
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        await dispatch_outbox_batch(
            conn, tenant_id=TENANT, adapter=adapter, only_ids=mine, commit_each=True
        )
    assert adapter.sent == ["eco: uno", "eco: dos"]


# 8b. Caída a mitad del envío: queda dudoso, no se reenvía y no frena lo siguiente.
async def test_crash_mid_send_marks_unknown_without_resend(
    cfg: Settings, fake_turn: FakeTurn
) -> None:
    chat = new_chat()
    webhook(chat, "uno")
    conv = await conv_id(cfg, chat)
    await turn(cfg, conv)  # sin adaptador: queda pendiente
    first = (await outbox(cfg, conv))[0]["id"]
    await q(
        cfg,
        "UPDATE outbox_messages SET status = 'sending', "
        "sending_started_at = now() - interval '1 hour' WHERE id = %s",
        first,
    )
    webhook(chat, "dos")
    await turn(cfg, conv)
    adapter = FakeAdapter()
    mine = [int(o["id"]) for o in await outbox(cfg, conv)]
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        await dispatch_outbox_batch(
            conn, tenant_id=TENANT, adapter=adapter, only_ids=mine, commit_each=True
        )
    assert adapter.sent == []  # el envío en curso frena lo que sigue
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        assert await mark_stale_sending(conn, older_than_seconds=60) >= 1
        await conn.commit()
        await dispatch_outbox_batch(
            conn, tenant_id=TENANT, adapter=adapter, only_ids=mine, commit_each=True
        )
    assert adapter.sent == ["eco: dos"]
    assert [o["status"] for o in await outbox(cfg, conv)] == ["unknown", "sent"]


# 9. Reinicio completo: el worker continuo atiende lo pendiente sin intervención.
async def test_restart_worker_processes_pending(cfg: Settings, fake_turn: FakeTurn) -> None:
    chats = [new_chat() for _ in range(3)]
    for chat in chats:
        webhook(chat, "hola")
    worker = asyncio.create_task(
        turn_service.run_inbox_worker(cfg.model_copy(update={"inbox_worker_seconds": 1}))
    )
    try:
        convs = [await conv_id(cfg, c) for c in chats]
        for _ in range(50):
            rows = [(await inbox(cfg, c))[0]["status"] for c in convs]
            if all(s == "processed" for s in rows):
                break
            await asyncio.sleep(0.2)
        assert all(s == "processed" for s in rows)
    finally:
        worker.cancel()


# 10. El checkpoint del grafo se deshace con el turno: el reintento parte del mismo estado.
async def test_checkpoint_rolls_back_with_failed_turn(cfg: Settings, fake_turn: FakeTurn) -> None:
    chat = new_chat()
    webhook(chat, "sí, confirmo")
    conv = await conv_id(cfg, chat)
    thread = make_thread_id(TENANT, conv)

    async def write_checkpoint_then_crash(graph: Any, kwargs: dict[str, Any]) -> None:
        target = str(kwargs.get("thread_id") or thread)
        config = {"configurable": {"thread_id": target, "checkpoint_ns": ""}}
        await graph.checkpointer.aput(config, empty_checkpoint(), {"source": "chaos"}, {})
        raise ArmUnavailableError("se cae después de avanzar el estado")

    fake_turn.plan = [write_checkpoint_then_crash]
    await turn(cfg, conv)
    rows = await q(cfg, "SELECT count(*)::int AS n FROM checkpoints WHERE thread_id = %s", thread)
    assert rows[0]["n"] == 0
    stages = await q(
        cfg,
        "SELECT count(*)::int AS n FROM turn_checkpoint_stages "
        "WHERE tenant_id = %s AND conversation_id = %s",
        TENANT,
        conv,
    )
    assert stages[0]["n"] == 0


# 11. ARM: caída después de confirmar la cotización y antes del commit → mismo pedido.
async def test_arm_write_then_crash_retry_reuses_idempotency_key(
    cfg: Settings, fake_turn: FakeTurn
) -> None:
    orders: dict[str, str] = {}  # clave de idempotencia → código de pedido (ARM falso)

    async def confirm_then_crash(graph: Any, kwargs: dict[str, Any]) -> None:
        key = f"{kwargs['message_id']}:confirmar_cotizacion"
        orders.setdefault(key, f"P-{len(orders) + 1:04d}")
        raise ArmUnavailableError("se cae antes del commit")

    async def confirm(graph: Any, kwargs: dict[str, Any]) -> None:
        key = f"{kwargs['message_id']}:confirmar_cotizacion"
        orders.setdefault(key, f"P-{len(orders) + 1:04d}")

    chat = new_chat()
    webhook(chat, "sí", f"wamid.si.{uuid.uuid4().hex[:8]}")
    conv = await conv_id(cfg, chat)
    fake_turn.plan = [confirm_then_crash, confirm]
    await turn(cfg, conv)
    await retry_now(cfg, conv)
    await turn(cfg, conv)
    ids = [c["message_id"] for c in fake_turn.calls]
    assert len(ids) == 2 and ids[0] == ids[1]
    assert list(orders.values()) == ["P-0001"]
    assert (await inbox(cfg, conv))[0]["status"] == "processed"
