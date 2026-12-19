"""Transactional registry primitives. Caller must commit before external I/O."""

from __future__ import annotations

from dataclasses import dataclass

from psycopg import AsyncConnection

from nova.operations.contracts import OperationIdentity, OperationStatus, can_transition

Connection = AsyncConnection[dict[str, object]]


class OperationConflict(ValueError):
    """An existing authorization has different immutable request metadata."""


@dataclass(frozen=True, slots=True)
class OperationRecord:
    status: OperationStatus
    version: int


def _record(row: dict[str, object]) -> OperationRecord:
    version = row["version"]
    if not isinstance(version, int):
        raise TypeError("Invalid operation version")
    return OperationRecord(OperationStatus(str(row["status"])), version)


async def prepare(
    conn: Connection,
    identity: OperationIdentity,
    *,
    external_key: str,
    request_hash: str,
    request_ref: str,
) -> OperationRecord:
    if not external_key or not request_ref:
        raise ValueError("External key and protected request reference are required")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO external_operations
                (tenant_id, integration_id, action_id, operation_type, operation_id,
                 external_key, request_hash, request_ref)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant_id, integration_id, operation_id) DO NOTHING
            """,
            (
                identity.tenant_id,
                identity.integration_id,
                identity.action_id,
                identity.operation_type,
                identity.key,
                external_key,
                request_hash,
                request_ref,
            ),
        )
        await cur.execute(
            """
            SELECT status, version, external_key, request_hash, request_ref
            FROM external_operations
            WHERE tenant_id = %s AND integration_id = %s AND operation_id = %s
            FOR UPDATE
            """,
            (identity.tenant_id, identity.integration_id, identity.key),
        )
        row = await cur.fetchone()
        if row is None:
            raise RuntimeError("Operation registry record missing")
        if (row["external_key"], row["request_hash"], row["request_ref"]) != (
            external_key,
            request_hash,
            request_ref,
        ):
            raise OperationConflict("Operation request metadata mismatch")
        return _record(row)


async def transition(
    conn: Connection,
    identity: OperationIdentity,
    expected: OperationRecord,
    target: OperationStatus,
    *,
    lease_seconds: int | None = None,
    result_ref: str | None = None,
) -> OperationRecord | None:
    """Compare-and-swap; expired owners cannot publish outcomes."""
    if not can_transition(expected.status, target):
        raise ValueError("Invalid operation transition")
    active = target in (OperationStatus.EXECUTING, OperationStatus.RECONCILING)
    terminal = target in (OperationStatus.SUCCEEDED, OperationStatus.REJECTED)
    if active != (lease_seconds is not None) or (lease_seconds is not None and lease_seconds <= 0):
        raise ValueError("Invalid lease")
    if terminal != bool(result_ref):
        raise ValueError("Terminal transitions require an evidence reference")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE external_operations
            SET status = %s, version = version + 1,
                attempts = attempts + CASE WHEN %s THEN 1 ELSE 0 END,
                lease_until = CASE WHEN %s THEN
                    clock_timestamp() + make_interval(secs => %s) ELSE NULL END,
                result_ref = %s, updated_at = clock_timestamp()
            WHERE tenant_id = %s AND integration_id = %s AND operation_id = %s
              AND status = %s AND version = %s
              AND (lease_until IS NULL OR lease_until > clock_timestamp())
            RETURNING status, version
            """,
            (
                target.value,
                active,
                active,
                lease_seconds or 0,
                result_ref,
                identity.tenant_id,
                identity.integration_id,
                identity.key,
                expected.status.value,
                expected.version,
            ),
        )
        row = await cur.fetchone()
        return None if row is None else _record(row)


async def expire_claims(conn: Connection, tenant_id: str, integration_id: str) -> int:
    """Expired claims become uncertain, never eligible for fresh execution."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE external_operations
            SET status = 'unknown', version = version + 1,
                lease_until = NULL, updated_at = clock_timestamp()
            WHERE tenant_id = %s AND integration_id = %s
              AND status IN ('executing', 'reconciling')
              AND lease_until <= clock_timestamp()
            """,
            (tenant_id, integration_id),
        )
        return cur.rowcount


@dataclass(frozen=True, slots=True)
class RecoveryCandidate:
    identity: OperationIdentity
    record: OperationRecord
    external_key: str
    request_hash: str
    request_ref: str
    attempts: int = 0


async def list_uncertain(
    conn: Connection, tenant_id: str, integration_id: str, *, limit: int = 50
) -> list[RecoveryCandidate]:
    if not 1 <= limit <= 1000:
        raise ValueError("Invalid recovery batch size")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT action_id, operation_type, operation_id, status, version,
                   external_key, request_hash, request_ref, attempts
            FROM external_operations
            WHERE tenant_id = %s AND integration_id = %s AND status = 'unknown'
            ORDER BY updated_at, operation_id
            LIMIT %s
            """,
            (tenant_id, integration_id, limit),
        )
        rows = await cur.fetchall()
    candidates = []
    for row in rows:
        identity = OperationIdentity(
            tenant_id, integration_id, str(row["action_id"]), str(row["operation_type"])
        )
        if identity.key != row["operation_id"]:
            raise ValueError("Invalid persisted operation identity")
        candidates.append(
            RecoveryCandidate(
                identity,
                _record(row),
                str(row["external_key"]),
                str(row["request_hash"]),
                str(row["request_ref"]),
                int(str(row["attempts"])),
            )
        )
    return candidates
