"""Real pinned ARM HTTP integration, only in the isolated GitHub CI job."""

import os
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from nova.arm.client import ArmApiError, ArmOrderSystem, ArmRecoveryAdapter
from nova.arm.operation_context import ArmWriteContext, bind_arm_write_context
from nova.config import get_settings
from nova.infra.integration_errors import OperationOutcomeUnknown
from nova.operations.worker import recover_batch
from tests.operation_fixture import operation_source

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("NOVA_REAL_ARM_CI") != "1" or os.environ.get("GITHUB_ACTIONS") != "true",
        reason="Only isolated real ARM CI job",
    ),
]


async def test_real_arm_protected_quotation_receipt_handoff() -> None:
    cfg = get_settings().model_copy(
        update={
            "operation_keys": SecretStr('{"v1":"' + "ab" * 32 + '"}'),
            "operation_active_key": SecretStr("v1"),
        }
    )
    key = Path(os.environ["ARM_CI_KEY_FILE"]).read_text()
    async with operation_source(cfg, tenant="nova-ci-arm-http") as source:
        resource = "bsuid:" + source.message_id
        base = "http://127.0.0.1:3190"
        async with (
            httpx.AsyncClient(base_url=base) as client,
            httpx.AsyncClient(base_url=base, headers={"X-CI-Drop-Response": "1"}) as dropped,
        ):
            arm = ArmOrderSystem(
                base_url=base,
                api_key=key,
                settings=cfg,
                http_client=client,
                protected_writes=True,
            )
            losing = ArmOrderSystem(
                base_url=base,
                api_key=key,
                settings=cfg,
                http_client=dropped,
                protected_writes=True,
            )
            product = next(
                p for p in await arm.search_catalog(tenant_id=source.tenant_id) if p.stock >= 5
            )
            ctx = ArmWriteContext(source, resource, source.message_id, confirmed_purchase=True)
            common = dict(
                tenant_id=source.tenant_id,
                resource_id=resource,
                kapso_message_id=source.message_id,
            )
            with bind_arm_write_context(ctx):
                first = await arm.emit_quote(
                    **common, items=[(product.id, 1)], delivery_type="recojo"
                )
                quote = await arm.emit_quote(
                    **common,
                    items=[(product.id, 1)],
                    delivery_type="recojo",
                    step="reemitir_cotizacion",
                )
                assert quote.quote_id == first.quote_id and quote.version == first.version + 1
                with pytest.raises(ArmApiError) as old:
                    await arm.confirm_quote(
                        **common,
                        quote_id=first.quote_id,
                        version=first.version,
                        step="confirmar_cotizacion_vieja",
                    )
                assert old.value.codigo == "cotizacion_no_vigente"
                sale = await arm.confirm_quote(
                    **common, quote_id=quote.quote_id, version=quote.version
                )
                repeated = await arm.confirm_quote(
                    **common,
                    quote_id=quote.quote_id,
                    version=quote.version,
                )
                assert sale == repeated
                orders = await arm.get_customer_order(
                    tenant_id=source.tenant_id, resource_id=resource
                )
                assert len(orders) == 1
                with pytest.raises(ArmApiError):
                    await arm.get_customer_order(
                        tenant_id=source.tenant_id,
                        resource_id="bsuid:another",
                        order_code=sale.codigo,
                    )
                with pytest.raises(ArmApiError):
                    await arm.search_catalog(tenant_id="different-tenant")
                second = await arm.emit_quote(
                    **common,
                    items=[(product.id, 1)],
                    delivery_type="recojo",
                    step="emitir_segunda",
                )
                for client_arm in (losing, arm):
                    with pytest.raises(OperationOutcomeUnknown):
                        await client_arm.confirm_quote(
                            **common,
                            quote_id=second.quote_id,
                            version=second.version,
                            step="confirmar_segunda",
                        )
                with pytest.raises(OperationOutcomeUnknown):
                    await arm.emit_quote(
                        **common,
                        items=[(product.id, 1)],
                        delivery_type="recojo",
                        step="bloquear_nueva_compra",
                    )
                orders = await arm.get_customer_order(
                    tenant_id=source.tenant_id, resource_id=resource
                )
                assert len(orders) == 2  # committed despite lost HTTP response; no duplicate
                image = bytes.fromhex("89504e470d0a1a0a") + bytes(64)
                with pytest.raises(ArmApiError) as ambiguous:
                    await arm.register_receipt(**common, image_bytes=image)
                assert ambiguous.value.codigo == "comprobante_ambiguo"
                receipt = await arm.register_receipt(
                    **common,
                    image_bytes=image,
                    order_code=sale.codigo,
                    concept="pedido",
                    step="aclarar_comprobante",
                )
                assert receipt.estado == "por_validar" and receipt.pedidoCodigo == sale.codigo
                human = await arm.request_human(**common, resumen="Solicitud sintética")
                again = await arm.request_human(**common, resumen="Solicitud sintética")
                assert human.tareaId == again.tareaId
            assert (
                await recover_batch(
                    source.tenant_id,
                    "arm",
                    ArmRecoveryAdapter(),
                    settings=cfg,
                )
                == 1
            )
