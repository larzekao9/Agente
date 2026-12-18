"""Ordinary second-adapter contract: durable synthetic reference service."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.authorization import grant_confirmed_action
from nova.operations.booking_adapter import BookingHTTPAdapter
from nova.operations.contracts import OperationStatus
from nova.operations.gateway import OperationGateway
from nova.operations.protection import configured_protector
from nova.operations.repository import list_uncertain
from nova.operations.worker import recover_batch
from tests.operation_fixture import operation_source


def reference_service(path: Path, tenant: str) -> FastAPI:
    """SQLite under pytest tmp_path, deliberately not a real bookings product."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS reservations (tenant TEXT, key TEXT, "
            "digest TEXT NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY (tenant,key))"
        )
    app = FastAPI()

    def authorized(request: Request) -> bool:
        return (
            request.headers.get("Authorization") == "Bearer synthetic-booking"
            and request.headers.get("X-Tenant-Id") == tenant
        )

    @app.post("/reservations")
    async def reserve(request: Request) -> JSONResponse:
        if not authorized(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        key = request.headers.get("Idempotency-Key", "")
        body = await request.body()
        digest = hashlib.sha256(body).hexdigest()
        if not key or not isinstance(json.loads(body).get("slot"), str):
            return JSONResponse({"error": "invalid"}, status_code=400)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT digest,outcome FROM reservations WHERE tenant=? AND key=?", (tenant, key)
            ).fetchone()
            if previous:
                if previous[0] != digest:
                    return JSONResponse({"error": "key conflict"}, status_code=422)
                outcome = json.loads(previous[1])
            else:
                outcome = {
                    "tenant_id": tenant,
                    "key": key,
                    "status": "succeeded",
                    "evidence_ref": "reservation-" + uuid4().hex,
                    "slot": json.loads(body)["slot"],
                }
                db.execute(
                    "INSERT INTO reservations VALUES (?,?,?,?)",
                    (tenant, key, digest, json.dumps(outcome)),
                )
        return JSONResponse(outcome)

    @app.get("/reservations/by-key")
    async def lookup(request: Request, key: str) -> JSONResponse:
        if not authorized(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        with closing(sqlite3.connect(path)) as db:
            row = db.execute(
                "SELECT outcome FROM reservations WHERE tenant=? AND key=?", (tenant, key)
            ).fetchone()
        return JSONResponse(json.loads(row[0]) if row else {}, status_code=200 if row else 404)

    return app


def peer_client(path: Path, tenant: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=reference_service(path, tenant)),
        base_url="http://booking.test",
        headers={"Authorization": "Bearer synthetic-booking", "X-Tenant-Id": tenant},
    )


async def test_reference_service_persists_idempotence_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "reservations.sqlite"
    async with peer_client(path, "tenant") as http:
        first = await http.post(
            "/reservations", json={"slot": "10:00"}, headers={"Idempotency-Key": "k"}
        )
        assert first.status_code == 200
    async with peer_client(path, "tenant") as http:
        same = await http.post(
            "/reservations", json={"slot": "10:00"}, headers={"Idempotency-Key": "k"}
        )
        assert same.content == first.content
        assert (
            await http.post(
                "/reservations", json={"slot": "11:00"}, headers={"Idempotency-Key": "k"}
            )
        ).status_code == 422
        assert (
            await http.get("/reservations/by-key", params={"key": "k"})
        ).content == first.content
        assert (await http.get("/reservations/by-key", params={"key": "absent"})).status_code == 404
        assert (
            await http.get(
                "/reservations/by-key", params={"key": "k"}, headers={"X-Tenant-Id": "other"}
            )
        ).status_code == 403


class LostResponse(httpx.AsyncBaseTransport):
    def __init__(self, app: FastAPI) -> None:
        self.transport = httpx.ASGITransport(app=app)
        self.posts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.transport.handle_async_request(request)
        if request.method == "POST":
            self.posts += 1
            await response.aclose()
            raise httpx.ReadError("Synthetic response not delivered", request=request)
        return response

    async def aclose(self) -> None:
        await self.transport.aclose()


async def test_booking_gateway_lookup_recovers_original_result(tmp_path: Path) -> None:
    cfg = get_settings().model_copy(
        update={
            "arm_enabled": False,
            "operation_keys": SecretStr('{"v1":"' + "ab" * 32 + '"}'),
            "operation_active_key": SecretStr("v1"),
        }
    )
    protector = configured_protector(cfg.operation_keys, cfg.operation_active_key)
    path = tmp_path / "reservations.sqlite"
    async with operation_source(cfg) as source:
        payload = b'{"slot":"10:00"}'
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
        transport = LostResponse(reference_service(path, source.tenant_id))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://booking.test",
            headers={"Authorization": "Bearer synthetic-booking"},
        ) as http:
            adapter = BookingHTTPAdapter(http, source.tenant_id, "booking")
            assert not adapter.capabilities.durable_idempotency
            gateway = OperationGateway(
                {(source.tenant_id, "booking"): adapter}, protector, source, settings=cfg
            )
            with pytest.raises(PermissionError):
                await gateway.execute_result(identity, b"altered", external_key=key)
            with pytest.raises(PermissionError):
                await gateway.execute_result(identity, payload, external_key="other")
            for _ in range(2):
                with pytest.raises(OperationOutcomeUnknown):
                    await gateway.execute_result(identity, payload, external_key=key)
            assert transport.posts == 1
            # Distinct confirmed inbox message for the same customer, not just a replay.
            new_message = source.message_id + "-new"
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    """
                    INSERT INTO inbox_messages
                    (tenant_id, customer_id, conversation_id, external_message_id, idempotency_key,
                     message_type, text_body, raw_payload, received_at, status, lease_expires_at)
                    VALUES (%s,%s,%s,%s,%s,'text','sí confirmo','{}',now(),
                            'processing',now()+interval '1 minute') RETURNING id
                    """,
                    (
                        source.tenant_id,
                        source.customer_id,
                        source.conversation_id,
                        new_message,
                        new_message,
                    ),
                )
                row = await cur.fetchone()
                assert row is not None
                later = replace(source, inbox_id=int(str(row["id"])), message_id=new_message)
                later_key = later.identity("booking", "reserve", "confirm").key
                later_identity = await grant_confirmed_action(
                    conn,
                    later,
                    integration_id="booking",
                    operation_type="reserve",
                    step="confirm",
                    external_key=later_key,
                    payload=payload,
                )
                await conn.commit()
            later_gateway = OperationGateway(
                {(source.tenant_id, "booking"): adapter}, protector, later, settings=cfg
            )
            with pytest.raises(OperationOutcomeUnknown, match="Previous equivalent"):
                await later_gateway.execute_result(later_identity, payload, external_key=later_key)
            assert transport.posts == 1
            async with get_db_connection(cfg, register_pgvector=False) as conn:
                candidates = await list_uncertain(conn, source.tenant_id, "booking")
            assert len(candidates) == 1
            with pytest.raises(PermissionError):
                await adapter.lookup(
                    replace(candidates[0], identity=replace(identity, tenant_id="other"))
                )
            assert await adapter.lookup(replace(candidates[0], external_key="absent")) is None
            assert (
                await recover_batch(
                    source.tenant_id, "booking", adapter, settings=cfg, result_protector=protector
                )
                == 1
            )
            status, result = await gateway.execute_result(identity, payload, external_key=key)
            assert status == OperationStatus.SUCCEEDED
            assert json.loads(result)["slot"] == "10:00"
            assert transport.posts == 1
        async with peer_client(path, source.tenant_id) as http:
            original = await http.get("/reservations/by-key", params={"key": key})
            assert original.content == result
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT count(*) FROM reservations").fetchone() == (1,)


@pytest.mark.parametrize("wrong", ["tenant_id", "key"])
async def test_booking_rejects_mismatched_http_evidence(wrong: str) -> None:
    from nova.operations.contracts import OperationIdentity

    app = FastAPI()

    @app.post("/reservations")
    async def reserve() -> JSONResponse:
        data = {
            "tenant_id": "tenant",
            "key": "key",
            "status": "succeeded",
            "evidence_ref": "opaque",
        }
        data[wrong] = "different"
        return JSONResponse(data)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://booking.test"
    ) as http:
        adapter = BookingHTTPAdapter(http, "tenant", "booking")
        with pytest.raises(ValueError, match="scope mismatch"):
            await adapter.dispatch(
                OperationIdentity("tenant", "booking", "action", "reserve"), "key", b"{}"
            )
