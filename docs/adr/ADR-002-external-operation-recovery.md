# ADR-002 — External operation recovery (proposed)

## Scope

The neutral contracts in nova.operations are not wired into the runtime yet.
ARM retains its existing idempotency keys until an explicit compatibility plan
is tested. No database migration or external write is introduced by this ADR.

## Durable registry

Use PostgreSQL with a tenant foreign key and a composite unique identity
(tenant_id, integration_id, action_id, operation_type). Persist the exact
external idempotency key separately from the internal identity. Bind the
request fingerprint to the first authorized action; a mismatch is a conflict,
not permission to create another action. Action IDs must originate from a
trusted persisted authorization, not model output or a retry counter.

Proposed fields: identity, external key, request fingerprint, status, attempt
count, version, lease owner and expiration, timestamps, protected request
reference and protected result reference. Scope every query by tenant and
integration. A hash alone cannot reconstruct a request. Define access,
retention and encryption for replayable payloads before storing them; do not
duplicate receipt images or credentials into an unrestricted JSON ledger.

Use independent short transactions via nova.infra.db.get_db_connection,
with explicit commits before external calls. Never hold a database transaction
open during network I/O. Claim via atomic conditional update with a version
and lease; stale executing claims become unknown, not prepared. Fence stale
workers when recording results. Terminal results are immutable. Database
constraints and concurrent tests must enforce the invariants, not just Python.

## Recovery

Lookup is preferred where available. Replay is permitted only with the exact
original request and external key, within the adapter's documented guarantee.
A capability flag alone is not proof that a particular replay is safe.
An inconclusive lookup, expired guarantee, legacy ambiguity or unavailable
request requires manual review unless independent evidence resolves it.
Do not regenerate the action using the language model. No automatic transition
from unknown to executing. A reconciliation claim may perform a proven safe
same-request replay and record its outcome without reopening the original turn.

## Acceptance before activation

Test concurrent claims, crash before dispatch and after remote commit,
payload conflicts, cross-tenant access, expired leases, stale worker results,
and unsupported adapters. Test actual ARM recovery using isolated databases,
preserving existing keys and historical ambiguous records. Demonstrate a
second non-commerce adapter. Define customer-facing uncertainty and human
review, including deployments with no human destination. No destructive
downgrade of unresolved operation records.

The current contracts only describe identity, structural transitions and
preferred recovery strategy. They do not provide persistence, authorization,
execution, evidence validation or exactly-once guarantees.
