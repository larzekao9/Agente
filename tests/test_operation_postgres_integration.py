"""Ordinary concurrency and recovery tests, strictly on synthetic CI tenants."""

import asyncio
from dataclasses import replace

import pytest
from pydantic import SecretStr

from nova.channel.inbox_state import record_failure, register_attempt
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.authorization import grant_confirmed_action
from nova.operations.contracts import AdapterCapabilities, OperationIdentity, OperationStatus
from nova.operations.executor import ConfirmedOutcome
from nova.operations.gateway import OperationGateway
from nova.operations.protection import configured_protector
from nova.operations.repository import RecoveryCandidate, prepare, transition
from nova.operations.worker import recover_batch
from nova.orchestration.turn_fence import advance_generation, owns_generation, owns_live_claim
from tests.operation_fixture import operation_source

pytestmark = pytest.mark.integration


async def test_two_postgres_connections_fence_stale_compare_and_swap() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        identity = source.identity("booking", "reserve", "cas")
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            prepared = await prepare(
                conn, identity, external_key=identity.key, request_hash="a" * 64, request_ref="test"
            )
            await conn.commit()
        async with (
            get_db_connection(cfg, register_pgvector=False) as first,
            get_db_connection(cfg, register_pgvector=False) as second,
        ):
            assert first.info.backend_pid != second.info.backend_pid

            async def claim(conn):
                result = await transition(
                    conn, identity, prepared, OperationStatus.EXECUTING, lease_seconds=60
                )
                await conn.commit()
                return result

            results = await asyncio.gather(claim(first), claim(second))
            assert sum(r is not None for r in results) == 1
            winner = next(r for r in results if r is not None)
            assert winner.status == OperationStatus.EXECUTING


async def test_two_gateways_dispatch_once_and_deny_cross_customer() -> None:
    cfg = get_settings().model_copy(
        update={
            "operation_keys": SecretStr('{"v1":"' + "ab" * 32 + '"}'),
            "operation_active_key": SecretStr("v1"),
        }
    )
    protector = configured_protector(cfg.operation_keys, cfg.operation_active_key)
    async with operation_source(cfg) as source, operation_source(cfg) as other:
        payload = b'{"slot":"09:00"}'
        key = source.identity("booking", "reserve", "confirm").key
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            identity = await grant_confirmed_action(
                conn,
                source,
                integration_id="booking",
                operation_type="reserve",
                step="confirm",
                external_key=key,
                payload=payload,
            )
            await conn.commit()

        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        class Adapter:
            async def dispatch(self, identity: OperationIdentity, key: str, payload: bytes):
                calls.append((identity, key, payload))
                entered.set()
                await release.wait()
                return ConfirmedOutcome(OperationStatus.SUCCEEDED, "opaque", b"reservation-1")

        registry = {(source.tenant_id, "booking"): Adapter()}
        first = OperationGateway(registry, protector, source, settings=cfg)
        second = OperationGateway(registry, protector, source, settings=cfg)
        for wrong in (replace(source, customer_id=other.customer_id), other):
            unauth = OperationGateway(registry, protector, wrong, settings=cfg)
            with pytest.raises(PermissionError):
                await unauth.execute_result(identity, payload, external_key=key)
        async with asyncio.TaskGroup() as tasks:
            running = tasks.create_task(first.execute_result(identity, payload, external_key=key))
            try:
                await asyncio.wait_for(entered.wait(), timeout=10)
                with pytest.raises(OperationOutcomeUnknown):
                    await second.execute_result(identity, payload, external_key=key)
                assert len(calls) == 1
            finally:
                release.set()
        assert running.result() == (OperationStatus.SUCCEEDED, b"reservation-1")
        assert await second.execute_result(identity, payload, external_key=key) == running.result()
        assert len(calls) == 1
        wrong_key = configured_protector(SecretStr('{"v1":"' + "cd" * 32 + '"}'), SecretStr("v1"))
        with pytest.raises(OperationOutcomeUnknown):
            await OperationGateway(registry, wrong_key, source, settings=cfg).execute_result(
                identity, payload, external_key=key
            )
        assert len(calls) == 1


async def test_manual_review_alert_and_inbox_failure_are_persistent() -> None:
    cfg = get_settings().model_copy(
        update={
            "operation_keys": SecretStr('{"v1":"' + "ab" * 32 + '"}'),
            "operation_active_key": SecretStr("v1"),
        }
    )
    protector = configured_protector(cfg.operation_keys, cfg.operation_active_key)
    async with operation_source(cfg) as source:
        payload = b'{"slot":"09:00"}'
        key = source.identity("booking", "reserve", "confirm").key
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            identity = await grant_confirmed_action(
                conn,
                source,
                integration_id="booking",
                operation_type="reserve",
                step="confirm",
                external_key=key,
                payload=payload,
            )
            await conn.commit()

        class NoGuarantees:
            capabilities = AdapterCapabilities()

            async def dispatch(self, identity: OperationIdentity, key: str, payload: bytes):
                raise OperationOutcomeUnknown("synthetic sensitive message not for logs")

            async def lookup(self, candidate: RecoveryCandidate):
                raise AssertionError("Unsupported lookup")

        adapter = NoGuarantees()
        gateway = OperationGateway(
            {(source.tenant_id, "booking"): adapter}, protector, source, settings=cfg
        )
        with pytest.raises(OperationOutcomeUnknown) as failure:
            await gateway.execute_result(identity, payload, external_key=key)
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            assert (
                await record_failure(
                    conn,
                    tenant_id=source.tenant_id,
                    conversation_id=source.conversation_id,
                    error=failure.value,
                    max_attempts=5,
                    human_available=False,
                )
                == "failed"
            )
            await conn.commit()
        for expected in (1, 0):
            assert (
                await recover_batch(source.tenant_id, "booking", adapter, settings=cfg) == expected
            )
        async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT status, next_attempt_at FROM inbox_messages WHERE tenant_id=%s",
                (source.tenant_id,),
            )
            assert await cur.fetchone() == {"status": "failed", "next_attempt_at": None}
            await cur.execute(
                "SELECT status FROM external_operations WHERE tenant_id=%s", (source.tenant_id,)
            )
            assert await cur.fetchone() == {"status": "manual_review"}
            await cur.execute(
                "SELECT alert_type, details_json FROM operational_alerts "
                "WHERE tenant_id=%s ORDER BY alert_type",
                (source.tenant_id,),
            )
            alerts = await cur.fetchall()
            assert [r["alert_type"] for r in alerts] == [
                "external_operation_manual_review",
                "inbox_failed",
            ]
            assert "synthetic sensitive message" not in str(alerts)


async def test_expired_turn_cannot_fail_new_generation() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with (
            get_db_connection(cfg, register_pgvector=False) as first,
            get_db_connection(cfg, register_pgvector=False) as second,
        ):
            assert first.info.backend_pid != second.info.backend_pid

            async def expire(conn):
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE inbox_messages SET lease_expires_at = now() - interval '1 second' "
                        "WHERE tenant_id = %s AND id = %s",
                        (source.tenant_id, source.inbox_id),
                    )
                await conn.commit()

            await expire(first)
            old = await register_attempt(first, **scope, lease_seconds=60, max_attempts=5)
            await first.commit()
            assert old.status == "claimed"
            assert old.message_ids == [source.inbox_id]
            await expire(second)
            new = await register_attempt(second, **scope, lease_seconds=60, max_attempts=5)
            await second.commit()
            assert new.status == "claimed"
            assert new.generation > old.generation
            assert not await owns_generation(first, **scope, generation=old.generation)
            await first.rollback()
            assert (
                await record_failure(
                    first,
                    **scope,
                    error=RuntimeError("late worker"),
                    max_attempts=5,
                    human_available=False,
                    generation=old.generation,
                )
                == "stale"
            )
            await first.commit()
            assert await owns_generation(second, **scope, generation=new.generation)
            async with second.cursor() as cur:
                await cur.execute(
                    "SELECT status, attempts FROM inbox_messages WHERE tenant_id = %s AND id = %s",
                    (source.tenant_id, source.inbox_id),
                )
                assert await cur.fetchone() == {"status": "processing", "attempts": new.attempts}
            await second.rollback()


async def test_live_claim_requires_exact_batch_and_wall_clock_lease() -> None:
    cfg = get_settings()
    async with operation_source(cfg) as source:
        scope = {"tenant_id": source.tenant_id, "conversation_id": source.conversation_id}
        async with get_db_connection(cfg, register_pgvector=False) as conn:
            generation = await advance_generation(conn, **scope)
            await conn.commit()
            assert await owns_live_claim(
                conn, **scope, generation=generation, message_ids=[source.inbox_id]
            )
            assert not await owns_live_claim(
                conn, **scope, generation=generation, message_ids=[source.inbox_id + 1]
            )
            assert not await owns_live_claim(
                conn, **scope, generation=generation, message_ids=[source.inbox_id] * 2
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE inbox_messages SET lease_expires_at = clock_timestamp() "
                    "WHERE tenant_id = %s AND id = %s",
                    (source.tenant_id, source.inbox_id),
                )
            assert not await owns_live_claim(
                conn, **scope, generation=generation, message_ids=[source.inbox_id]
            )
            await conn.rollback()
