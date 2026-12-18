"""Bind a trusted domain decision to the actual persisted customer message.

Only application code after its domain-specific consent checks may issue grants.
The model has no access to this module or to the identifiers used to issue grants.
"""

from __future__ import annotations

from dataclasses import dataclass

from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.contracts import OperationIdentity, request_fingerprint
from nova.operations.repository import Connection, OperationConflict


@dataclass(frozen=True, slots=True)
class ActionSource:
    tenant_id: str
    customer_id: int
    conversation_id: int
    inbox_id: int
    message_id: str

    def identity(self, integration_id: str, operation_type: str, step: str) -> OperationIdentity:
        # The source is supplied by the channel runtime, not the model.
        return OperationIdentity(
            self.tenant_id, integration_id, f"inbox:{self.inbox_id}:{step}", operation_type
        )


async def authorize_persisted(
    conn: Connection,
    source: ActionSource,
    identity: OperationIdentity,
    payload: bytes,
    external_key: str,
) -> bool:
    """Check immutable authorization and scope against the real inbox/customer."""
    if identity.tenant_id != source.tenant_id or not external_key:
        return False
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT 1 FROM external_operation_authorizations a
            JOIN inbox_messages i ON i.id = a.inbox_id AND i.tenant_id = a.tenant_id
                AND i.customer_id = a.customer_id AND i.conversation_id = a.conversation_id
            JOIN conversations c ON c.id = a.conversation_id AND c.tenant_id = a.tenant_id
                AND c.customer_id = a.customer_id
            JOIN customers u ON u.id = a.customer_id AND u.tenant_id = a.tenant_id
            WHERE a.tenant_id = %s AND a.integration_id = %s AND a.operation_id = %s
              AND a.action_id = %s AND a.operation_type = %s
              AND a.customer_id = %s AND a.conversation_id = %s AND a.inbox_id = %s
              AND i.external_message_id = %s AND a.external_key = %s
              AND a.request_hash = %s
            """,
            (
                identity.tenant_id,
                identity.integration_id,
                identity.key,
                identity.action_id,
                identity.operation_type,
                source.customer_id,
                source.conversation_id,
                source.inbox_id,
                source.message_id,
                external_key,
                request_fingerprint(payload),
            ),
        )
        return await cur.fetchone() is not None


async def grant_confirmed_action(
    conn: Connection,
    source: ActionSource,
    *,
    integration_id: str,
    operation_type: str,
    step: str,
    external_key: str,
    payload: bytes,
    allow_failed_source: bool = False,
) -> OperationIdentity:
    """Persist consent after a trusted policy allows this exact write.

    The channel identity must already exist and be claimed for processing.
    An existing grant is immutable; mismatched proposals are never new grants.
    The caller must commit before the gateway can use it in another connection.
    Only a trusted failure-notification policy may allow a failed source.
    """
    identity = source.identity(integration_id, operation_type, step)
    if not external_key or not step:
        raise ValueError("Missing stable action key")
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO external_operation_authorizations
                (tenant_id, integration_id, operation_id, action_id, operation_type,
                 customer_id, conversation_id, inbox_id, external_key, request_hash)
            SELECT i.tenant_id, %s, %s, %s, %s,
                   i.customer_id, i.conversation_id, i.id, %s, %s
            FROM inbox_messages i
            JOIN conversations c ON c.id = i.conversation_id AND c.tenant_id = i.tenant_id
                AND c.customer_id = i.customer_id
            JOIN customers u ON u.id = i.customer_id AND u.tenant_id = i.tenant_id
            WHERE i.tenant_id = %s AND i.customer_id = %s AND i.conversation_id = %s
              AND i.id = %s AND i.external_message_id = %s
              AND ((i.status = 'processing' AND i.lease_expires_at > now())
                   OR (%s AND i.status = 'failed' AND c.status = 'handoff'))
            ON CONFLICT (tenant_id, integration_id, operation_id) DO NOTHING
            """,
            (
                integration_id,
                identity.key,
                identity.action_id,
                operation_type,
                external_key,
                request_fingerprint(payload),
                source.tenant_id,
                source.customer_id,
                source.conversation_id,
                source.inbox_id,
                source.message_id,
                allow_failed_source,
            ),
        )
    if not await authorize_persisted(conn, source, identity, payload, external_key):
        raise OperationConflict("Action not authorized for this customer, message or request")
    return identity


async def fence_customer_action(
    conn: Connection,
    source: ActionSource,
    identity: OperationIdentity,
    equivalent_types: tuple[str, ...],
) -> None:
    """Serialize only the database claim, and block new equivalent uncertain actions."""
    async with conn.cursor() as cur:
        # A private transaction-level lock; never held during HTTP. All claims for
        # this customer/integration serialize even across different conversations.
        lock_scope = (
            f"nova:operation:{identity.tenant_id}:{identity.integration_id}:{source.customer_id}"
        )
        await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_scope,))
        await cur.execute(
            """
            SELECT 1 FROM external_operations o
            JOIN external_operation_authorizations a
                USING (tenant_id, integration_id, operation_id)
            WHERE o.tenant_id = %s AND o.integration_id = %s AND a.customer_id = %s
              AND o.operation_type = ANY(%s)
              AND o.operation_id <> %s
              AND o.status IN ('prepared','executing','unknown','reconciling','manual_review')
              AND NOT EXISTS (
                  SELECT 1 FROM external_operations own
                  WHERE own.tenant_id = o.tenant_id AND own.integration_id = o.integration_id
                    AND own.operation_id = %s AND own.status <> 'prepared'
              )
            LIMIT 1
            """,
            (
                identity.tenant_id,
                identity.integration_id,
                source.customer_id,
                list(equivalent_types),
                identity.key,
                identity.key,
            ),
        )
        if await cur.fetchone() is not None:
            raise OperationOutcomeUnknown("Previous equivalent action requires reconciliation")
