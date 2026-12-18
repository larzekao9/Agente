"""Protected ARM transport and PostgreSQL registry regressions (synthetic HTTP peer)."""

from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from nova.arm.client import ArmApiError, ArmOrderSystem, derive_idempotency_key
from nova.arm.operation_context import ArmWriteContext, bind_arm_write_context
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.infra.integration_errors import IntegrationError, OperationOutcomeUnknown
from tests.operation_fixture import operation_source


@pytest.mark.parametrize(
    "status,body",
    [
        (200, {"ok": True, "codigo": "P-001", "stockRestaurado": True}),
        (400, {"codigo": "pedido_no_existe", "error": "Pedido inexistente"}),
        (409, {"codigo": "comprobante_ambiguo", "error": "Aclarar comprobante"}),
        (409, {"codigo": "cotizacion_cambiada", "error": "Aceptar cotización de nuevo"}),
        (
            409,
            {
                "codigo": "idempotency_en_curso",
                "error": "Activo",
                "detalles": {"requiereReconciliacion": False},
            },
        ),
        (
            409,
            {
                "codigo": "idempotency_en_curso",
                "error": "Legado",
                "detalles": {"requiereReconciliacion": True},
            },
        ),
        (422, {"codigo": "idempotency_conflicto_parametros", "error": "Conflicto"}),
        (429, {"codigo": "limite_tasa_excedido", "error": "Límite"}),
        (503, {"error": "Unavailable"}),
        (200, {"malformed": True}),
    ],
)
async def test_protected_arm_preserves_key_and_never_redispatches(
    status: int,
    body: dict[str, object],
) -> None:
    cfg = get_settings().model_copy(
        update={
            "operation_keys": SecretStr('{"v1":"' + "ab" * 32 + '"}'),
            "operation_active_key": SecretStr("v1"),
        }
    )
    async with operation_source(cfg) as source:
        requests: list[bytes] = []
        peer = FastAPI()

        @peer.post("/api/arm/v1/cancelarPedido")
        async def cancel(request: Request) -> JSONResponse:
            assert request.headers["X-Tenant-Id"] == source.tenant_id
            assert request.headers["Idempotency-Key"] == derive_idempotency_key(
                source.message_id, "cancelar_pedido"
            )
            requests.append(await request.body())
            # Verify request is committed in an independent connection before HTTP.
            async with (
                get_db_connection(cfg, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT o.status, r.sealed_payload FROM external_operations o "
                    "JOIN external_operation_requests r "
                    "USING (tenant_id,integration_id,operation_id) "
                    "WHERE o.tenant_id=%s",
                    (source.tenant_id,),
                )
                record = await cur.fetchone()
                assert record is not None and record["status"] == "executing"
                assert requests[-1] not in record["sealed_payload"]
            return JSONResponse(body, status_code=status)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=peer),
            base_url="http://arm.test",
        ) as client:
            arm = ArmOrderSystem(
                base_url="http://arm.test",
                api_key="synthetic",
                settings=cfg,
                protected_writes=True,
                http_client=client,
            )
            ctx = ArmWriteContext(
                source,
                "bsuid:" + source.message_id,
                source.message_id,
                confirmed_cancellation=True,
            )

            async def invoke(resource: str | None = None) -> object:
                return await arm.cancel_order(
                    tenant_id=source.tenant_id,
                    resource_id=resource or ctx.resource_id,
                    order_code="P-001",
                    kapso_message_id=source.message_id,
                )

            with pytest.raises(IntegrationError):
                await invoke()
            with (
                bind_arm_write_context(replace(ctx, confirmed_cancellation=False)),
                pytest.raises(IntegrationError),
            ):
                await invoke()
            with bind_arm_write_context(ctx):
                with pytest.raises(IntegrationError):
                    await invoke("bsuid:another-customer")
                for _ in range(2):
                    if status == 200 and body.get("ok"):
                        result = await invoke()
                        assert result.codigo == "P-001"
                    elif body.get("codigo") in (
                        "pedido_no_existe",
                        "comprobante_ambiguo",
                        "cotizacion_cambiada",
                    ):
                        with pytest.raises(ArmApiError) as error:
                            await invoke()
                        assert error.value.codigo == body["codigo"]
                    else:
                        with pytest.raises(OperationOutcomeUnknown):
                            await invoke()
            assert len(requests) == 1
