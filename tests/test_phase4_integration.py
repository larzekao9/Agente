"""Pruebas de integración de Fase 4: pedidos, idempotencia, revalidación, aislamiento y TTL."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from nova.channel import repository as channel_repo
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.execution.order_state_machine import OrderStatus, UnauthorizedStateTransitionError
from nova.execution.orders_service import (
    InsufficientStockError,
    OrderItemRequest,
    OrderNotFoundError,
    PostgresOrderSystem,
)
from nova.execution.output_verifier import verify_output_text
from nova.infra.db import get_db_connection


@pytest.mark.integration
async def test_phase4_orders_idempotency_revalidation_isolation_and_ttl() -> None:
    """Criterios Fase 4: cifras desde BD, revalidación, idempotencia, aislamiento y TTL stock."""
    settings = get_settings()
    orders_svc = PostgresOrderSystem()
    tenant_id = f"tenant_ord_{uuid.uuid4().hex[:8]}"

    async with get_db_connection(settings, register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)",
                    (tenant_id, "Orders Test Tenant"),
                )

            cust_a = await channel_repo.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(business_scoped_user_id=f"u_a_{tenant_id}"),
            )
            cust_b = await channel_repo.upsert_customer(
                conn,
                tenant_id=tenant_id,
                identity=CustomerIdentity(business_scoped_user_id=f"u_b_{tenant_id}"),
            )

            await orders_svc.upsert_product(
                conn,
                tenant_id=tenant_id,
                sku="MOCH-001",
                name="Mochila Urbana Impermeable",
                unit_price_cents=3500,
                stock_available=5,
            )
            await orders_svc.upsert_shipping_zone(
                conn,
                tenant_id=tenant_id,
                zone_code="LIMA_CENTRO",
                zone_name="Lima Centro",
                fee_cents=500,
                estimated_hours=24,
            )

            # 1. Crear pedido con idempotencia (2x 35.00 + envío 5.00 = 75.00 USD)
            t0 = datetime.now(UTC)
            idem_key = f"create_order_{tenant_id}_1"
            order_1 = await orders_svc.create_order(
                conn,
                tenant_id=tenant_id,
                customer_id=cust_a,
                items=[OrderItemRequest(sku="MOCH-001", quantity=2)],
                delivery_type="delivery",
                zone_code="LIMA_CENTRO",
                shipping_address="Av. Larco 123",
                idempotency_key=idem_key,
                reservation_ttl_minutes=30,
                now=t0,
            )
            assert order_1.subtotal_cents == 7000
            assert order_1.shipping_fee_cents == 500
            assert order_1.total_cents == 7500
            assert order_1.status == OrderStatus.BORRADOR
            assert order_1.was_idempotent_replay is False

            # Repetición con misma clave de idempotencia -> mismo pedido, no descuenta stock 2 veces
            order_replay = await orders_svc.create_order(
                conn,
                tenant_id=tenant_id,
                customer_id=cust_a,
                items=[OrderItemRequest(sku="MOCH-001", quantity=2)],
                delivery_type="delivery",
                zone_code="LIMA_CENTRO",
                shipping_address="Av. Larco 123",
                idempotency_key=idem_key,
                reservation_ttl_minutes=30,
                now=t0,
            )
            assert order_replay.id == order_1.id
            assert order_replay.order_code == order_1.order_code
            assert order_replay.was_idempotent_replay is True

            # Stock debe haber bajado solo una vez: 5 - 2 = 3
            catalog_after = await orders_svc.search_catalog(
                conn, tenant_id=tenant_id, query="MOCH-001"
            )
            assert catalog_after[0].stock_available == 3

            # Intentar pedir 4 (más que el stock restante de 3) -> InsufficientStockError
            with pytest.raises(InsufficientStockError):
                await orders_svc.create_order(
                    conn,
                    tenant_id=tenant_id,
                    customer_id=cust_b,
                    items=[OrderItemRequest(sku="MOCH-001", quantity=4)],
                    delivery_type="recojo",
                    idempotency_key=f"overstock_{tenant_id}",
                    now=t0,
                )

            # 2. Aislamiento por cliente (H5): cliente B no puede ver el pedido de cliente A
            with pytest.raises(OrderNotFoundError):
                await orders_svc.get_customer_order(
                    conn,
                    tenant_id=tenant_id,
                    customer_id=cust_b,
                    order_code=order_1.order_code,
                )

            # 3. Verificador de cifras sobre el resumen oficial
            summary_text = order_1.format_customer_summary()
            ver = verify_output_text(summary_text, authorized_cents=order_1.authorized_cents())
            assert ver.ok is True

            # 4. Revalidación antes de cerrar (§9): cambia precio en BD de 35.00 a 40.00 USD
            await orders_svc.upsert_product(
                conn,
                tenant_id=tenant_id,
                sku="MOCH-001",
                name="Mochila Urbana Impermeable",
                unit_price_cents=4000,
                stock_available=3,
            )
            reval = await orders_svc.revalidate_and_confirm_for_payment(
                conn,
                tenant_id=tenant_id,
                order_id=order_1.id,
                customer_id=cust_a,
                now=t0 + timedelta(minutes=5),
            )
            assert reval.price_changed is True
            assert reval.previous_total_cents == 7500
            assert reval.order.total_cents == 8500  # 2 * 40.00 + 5.00 envío
            assert reval.order.status == OrderStatus.ESPERANDO_PAGO

            # Agente intenta marcar pagado -> bloqueado por máquina de estados
            with pytest.raises(UnauthorizedStateTransitionError):
                await orders_svc.transition_order_status(
                    conn,
                    tenant_id=tenant_id,
                    order_id=order_1.id,
                    target_status=OrderStatus.PAGADO,
                    actor="agent",
                )

            # 5. Vencimiento de reserva TTL (H11): tras 35 min libera stock y expira el pedido
            released = await orders_svc.release_expired_reservations(
                conn,
                tenant_id=tenant_id,
                now=t0 + timedelta(minutes=35),
            )
            assert released == 1

            expired_order = await orders_svc.get_customer_order(
                conn,
                tenant_id=tenant_id,
                customer_id=cust_a,
                order_code=order_1.order_code,
            )
            assert expired_order.status == OrderStatus.EXPIRADO

            catalog_restored = await orders_svc.search_catalog(
                conn, tenant_id=tenant_id, query="MOCH-001"
            )
            assert catalog_restored[0].stock_available == 5

            await conn.commit()
        finally:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM action_events WHERE tenant_id = %s", (tenant_id,))
                await cur.execute(
                    "DELETE FROM order_status_history WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute(
                    "DELETE FROM stock_reservations WHERE tenant_id = %s", (tenant_id,)
                )
                await cur.execute("DELETE FROM order_items WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM orders WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM shipping_zones WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM products WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (tenant_id,))
                await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()
