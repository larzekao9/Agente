"""Capa 5/6: Interfaz SistemaPedidos e implementación PostgreSQL con reservas TTL e idempotencia."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import psycopg
from pydantic import BaseModel, Field

from nova.execution.order_state_machine import (
    MODIFIABLE_ORDER_STATES,
    ActorRole,
    OrderStatus,
    validate_transition,
)
from nova.execution.output_verifier import cents_to_amount_str

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
DeliveryType = Literal["delivery", "recojo"]


class InsufficientStockError(ValueError):
    """No hay stock suficiente para reservar el producto solicitado."""


class ReservationExpiredError(ValueError):
    """La reserva de stock del pedido venció antes de confirmar o pagar."""


class OrderNotFoundError(LookupError):
    """El pedido no existe o no pertenece al cliente autenticado."""


class OrderItemRequest(BaseModel):
    """Ítem solicitado para crear/modificar pedido (sin precio: el precio siempre sale de BD)."""

    sku: str = Field(..., min_length=1, max_length=64)
    quantity: int = Field(..., gt=0, le=1000)


class ProductSummary(BaseModel):
    """Producto real del catálogo desde PostgreSQL."""

    id: int
    sku: str
    name: str
    description: str
    unit_price_cents: int
    currency: str
    stock_available: int


class ShippingQuote(BaseModel):
    """Cotización oficial de envío desde PostgreSQL."""

    delivery_type: DeliveryType
    zone_code: str | None = None
    zone_name: str
    fee_cents: int
    currency: str = "USD"
    estimated_hours: int = 0


class OrderItemSummary(BaseModel):
    """Línea de pedido con precios autorizados por BD."""

    sku: str
    product_name: str
    quantity: int
    unit_price_cents: int
    line_total_cents: int


class OrderSummary(BaseModel):
    """Resumen completo de un pedido con todas sus cifras en centavos desde BD."""

    id: int
    order_code: str
    customer_id: int
    status: OrderStatus
    delivery_type: DeliveryType
    shipping_zone_code: str | None = None
    shipping_address: str | None = None
    subtotal_cents: int
    shipping_fee_cents: int
    total_cents: int
    currency: str
    reservation_expires_at: datetime | None = None
    items: list[OrderItemSummary] = Field(default_factory=list)
    was_idempotent_replay: bool = False

    def authorized_cents(self) -> set[int]:
        """Devuelve todas las cifras monetarias autorizadas para el verificador de salida."""
        cents = {self.subtotal_cents, self.shipping_fee_cents, self.total_cents}
        for item in self.items:
            cents.add(item.unit_price_cents)
            cents.add(item.line_total_cents)
        return cents

    def format_customer_summary(self) -> str:
        """Formatea un resumen seguro cuyas cifras provienen 100 % de base de datos."""
        lines = [f"Pedido {self.order_code} ({self.status.value}):"]
        for item in self.items:
            unit = cents_to_amount_str(item.unit_price_cents)
            line_tot = cents_to_amount_str(item.line_total_cents)
            lines.append(
                f"- {item.quantity}x {item.product_name}: "
                f"{self.currency} {unit} c/u = {self.currency} {line_tot}"
            )
        lines.append(f"Subtotal: {self.currency} {cents_to_amount_str(self.subtotal_cents)}")
        lines.append(
            f"Envío ({self.delivery_type}): "
            f"{self.currency} {cents_to_amount_str(self.shipping_fee_cents)}"
        )
        lines.append(f"Total: {self.currency} {cents_to_amount_str(self.total_cents)}")
        return "\n".join(lines)


class RevalidationResult(BaseModel):
    """Resultado de revalidar precios, tarifas y reserva antes de pasar a esperando_pago."""

    order: OrderSummary
    price_changed: bool
    previous_total_cents: int


class OrderSystem(Protocol):
    """Interfaz SistemaPedidos (H6): permite Postgres propio o adaptador HTTP CRM/ARM."""

    async def search_catalog(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        query: str | None = None,
    ) -> list[ProductSummary]: ...

    async def calculate_shipping(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        delivery_type: DeliveryType,
        zone_code: str | None = None,
    ) -> ShippingQuote: ...

    async def create_order(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        items: list[OrderItemRequest],
        delivery_type: DeliveryType,
        idempotency_key: str,
        zone_code: str | None = None,
        shipping_address: str | None = None,
        conversation_id: int | None = None,
        reservation_ttl_minutes: int = 30,
        now: datetime | None = None,
    ) -> OrderSummary: ...

    async def get_customer_order(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        order_code: str,
    ) -> OrderSummary: ...


class PostgresOrderSystem:
    """Implementación por defecto de SistemaPedidos sobre PostgreSQL propio."""

    async def upsert_product(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        sku: str,
        name: str,
        unit_price_cents: int,
        stock_available: int,
        description: str = "",
        currency: str = "USD",
    ) -> int:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO products (
                    tenant_id, sku, name, description, unit_price_cents, currency, stock_available
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, sku)
                DO UPDATE SET
                    name = EXCLUDED.name,
                    description = EXCLUDED.description,
                    unit_price_cents = EXCLUDED.unit_price_cents,
                    currency = EXCLUDED.currency,
                    stock_available = EXCLUDED.stock_available,
                    active = TRUE,
                    updated_at = NOW()
                RETURNING id
                """,
                (tenant_id, sku, name, description, unit_price_cents, currency, stock_available),
            )
            row = await cur.fetchone()
            assert row is not None
            return int(row["id"])

    async def upsert_shipping_zone(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        zone_code: str,
        zone_name: str,
        fee_cents: int,
        estimated_hours: int = 24,
        currency: str = "USD",
    ) -> int:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO shipping_zones (
                    tenant_id, zone_code, zone_name, fee_cents, currency, estimated_hours
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, zone_code)
                DO UPDATE SET
                    zone_name = EXCLUDED.zone_name,
                    fee_cents = EXCLUDED.fee_cents,
                    currency = EXCLUDED.currency,
                    estimated_hours = EXCLUDED.estimated_hours,
                    active = TRUE
                RETURNING id
                """,
                (tenant_id, zone_code, zone_name, fee_cents, currency, estimated_hours),
            )
            row = await cur.fetchone()
            assert row is not None
            return int(row["id"])

    async def search_catalog(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        query: str | None = None,
    ) -> list[ProductSummary]:
        async with conn.cursor() as cur:
            if query and query.strip():
                pattern = f"%{query.strip()}%"
                await cur.execute(
                    """
                    SELECT id, sku, name, description, unit_price_cents, currency, stock_available
                    FROM products
                    WHERE tenant_id = %s AND active = TRUE
                      AND (name ILIKE %s OR sku ILIKE %s OR description ILIKE %s)
                    ORDER BY name ASC
                    """,
                    (tenant_id, pattern, pattern, pattern),
                )
            else:
                await cur.execute(
                    """
                    SELECT id, sku, name, description, unit_price_cents, currency, stock_available
                    FROM products
                    WHERE tenant_id = %s AND active = TRUE
                    ORDER BY name ASC
                    """,
                    (tenant_id,),
                )
            rows = await cur.fetchall()
        return [ProductSummary.model_validate(r) for r in rows]

    async def calculate_shipping(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        delivery_type: DeliveryType,
        zone_code: str | None = None,
    ) -> ShippingQuote:
        if delivery_type == "recojo":
            return ShippingQuote(
                delivery_type="recojo",
                zone_code=None,
                zone_name="Recojo en tienda",
                fee_cents=0,
                currency="USD",
                estimated_hours=0,
            )

        if not zone_code:
            raise ValueError("Para delivery se requiere especificar zone_code")

        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT zone_code, zone_name, fee_cents, currency, estimated_hours
                FROM shipping_zones
                WHERE tenant_id = %s AND zone_code = %s AND active = TRUE
                """,
                (tenant_id, zone_code),
            )
            row = await cur.fetchone()

        if row is None:
            raise ValueError(f"Zona de envío no disponible: {zone_code}")

        return ShippingQuote(
            delivery_type="delivery",
            zone_code=str(row["zone_code"]),
            zone_name=str(row["zone_name"]),
            fee_cents=int(row["fee_cents"]),
            currency=str(row["currency"]),
            estimated_hours=int(row["estimated_hours"]),
        )

    async def _load_order_by_id(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        order_id: int,
        was_idempotent_replay: bool = False,
    ) -> OrderSummary:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, order_code, customer_id, status, delivery_type,
                       shipping_zone_code, shipping_address, subtotal_cents,
                       shipping_fee_cents, total_cents, currency, reservation_expires_at
                FROM orders
                WHERE tenant_id = %s AND id = %s
                """,
                (tenant_id, order_id),
            )
            order_row = await cur.fetchone()
            if order_row is None:
                raise OrderNotFoundError(f"Pedido id={order_id} no encontrado")

            await cur.execute(
                """
                SELECT sku, product_name, quantity, unit_price_cents, line_total_cents
                FROM order_items
                WHERE tenant_id = %s AND order_id = %s
                ORDER BY id ASC
                """,
                (tenant_id, order_id),
            )
            item_rows = await cur.fetchall()

        return OrderSummary(
            id=int(order_row["id"]),
            order_code=str(order_row["order_code"]),
            customer_id=int(order_row["customer_id"]),
            status=OrderStatus(str(order_row["status"])),
            delivery_type=order_row["delivery_type"],
            shipping_zone_code=order_row["shipping_zone_code"],
            shipping_address=order_row["shipping_address"],
            subtotal_cents=int(order_row["subtotal_cents"]),
            shipping_fee_cents=int(order_row["shipping_fee_cents"]),
            total_cents=int(order_row["total_cents"]),
            currency=str(order_row["currency"]),
            reservation_expires_at=order_row["reservation_expires_at"],
            items=[OrderItemSummary.model_validate(r) for r in item_rows],
            was_idempotent_replay=was_idempotent_replay,
        )

    async def create_order(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        items: list[OrderItemRequest],
        delivery_type: DeliveryType,
        idempotency_key: str,
        zone_code: str | None = None,
        shipping_address: str | None = None,
        conversation_id: int | None = None,
        reservation_ttl_minutes: int = 30,
        now: datetime | None = None,
    ) -> OrderSummary:
        if not items:
            raise ValueError("El pedido debe tener al menos un producto")
        if delivery_type == "delivery" and not shipping_address:
            raise ValueError("Para delivery se requiere shipping_address")

        # 1. Idempotencia en action_events (eventos_accion §9)
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT resource_id
                FROM action_events
                WHERE tenant_id = %s AND idempotency_key = %s
                """,
                (tenant_id, idempotency_key),
            )
            existing_event = await cur.fetchone()
        if existing_event is not None:
            return await self._load_order_by_id(
                conn,
                tenant_id=tenant_id,
                order_id=int(existing_event["resource_id"]),
                was_idempotent_replay=True,
            )

        # 2. Calcular envío oficial desde BD
        shipping = await self.calculate_shipping(
            conn,
            tenant_id=tenant_id,
            delivery_type=delivery_type,
            zone_code=zone_code,
        )

        # 3. Bloquear productos y validar stock/precios desde BD
        current_time = now or datetime.now(UTC)
        expires_at = current_time + timedelta(minutes=reservation_ttl_minutes)

        resolved_items: list[dict[str, Any]] = []
        subtotal_cents = 0

        async with conn.cursor() as cur:
            for req in items:
                await cur.execute(
                    """
                    SELECT id, sku, name, unit_price_cents, stock_available
                    FROM products
                    WHERE tenant_id = %s AND sku = %s AND active = TRUE
                    FOR UPDATE
                    """,
                    (tenant_id, req.sku),
                )
                prod = await cur.fetchone()
                if prod is None:
                    raise ValueError(f"Producto no encontrado o inactivo: {req.sku}")

                available = int(prod["stock_available"])
                if available < req.quantity:
                    raise InsufficientStockError(
                        f"Stock insuficiente para {req.sku}: disponible={available}, "
                        f"solicitado={req.quantity}"
                    )

                unit_price = int(prod["unit_price_cents"])
                line_total = unit_price * req.quantity
                subtotal_cents += line_total
                resolved_items.append(
                    {
                        "product_id": int(prod["id"]),
                        "sku": str(prod["sku"]),
                        "product_name": str(prod["name"]),
                        "quantity": req.quantity,
                        "unit_price_cents": unit_price,
                        "line_total_cents": line_total,
                    }
                )

            total_cents = subtotal_cents + shipping.fee_cents
            order_code = f"PED-{uuid.uuid4().hex[:8].upper()}"

            await cur.execute(
                """
                INSERT INTO orders (
                    tenant_id, order_code, customer_id, conversation_id, status,
                    delivery_type, shipping_zone_code, shipping_address,
                    subtotal_cents, shipping_fee_cents, total_cents, currency,
                    reservation_expires_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    tenant_id,
                    order_code,
                    customer_id,
                    conversation_id,
                    OrderStatus.BORRADOR.value,
                    delivery_type,
                    shipping.zone_code,
                    shipping_address,
                    subtotal_cents,
                    shipping.fee_cents,
                    total_cents,
                    shipping.currency,
                    expires_at,
                ),
            )
            order_row = await cur.fetchone()
            assert order_row is not None
            order_id = int(order_row["id"])

            for item in resolved_items:
                await cur.execute(
                    """
                    INSERT INTO order_items (
                        tenant_id, order_id, product_id, sku, product_name,
                        quantity, unit_price_cents, line_total_cents
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        tenant_id,
                        order_id,
                        item["product_id"],
                        item["sku"],
                        item["product_name"],
                        item["quantity"],
                        item["unit_price_cents"],
                        item["line_total_cents"],
                    ),
                )
                await cur.execute(
                    """
                    UPDATE products
                    SET stock_available = stock_available - %s, updated_at = NOW()
                    WHERE id = %s AND tenant_id = %s
                    """,
                    (item["quantity"], item["product_id"], tenant_id),
                )
                await cur.execute(
                    """
                    INSERT INTO stock_reservations (
                        tenant_id, order_id, product_id, quantity, status, expires_at
                    )
                    VALUES (%s, %s, %s, %s, 'active', %s)
                    """,
                    (tenant_id, order_id, item["product_id"], item["quantity"], expires_at),
                )

            await cur.execute(
                """
                INSERT INTO order_status_history (
                    tenant_id, order_id, from_status, to_status, actor, reason
                )
                VALUES (%s, %s, NULL, %s, 'agent', 'order_created')
                """,
                (tenant_id, order_id, OrderStatus.BORRADOR.value),
            )

            await cur.execute(
                """
                INSERT INTO action_events (
                    tenant_id, idempotency_key, action_name, resource_id, result_json
                )
                VALUES (%s, %s, 'crear_pedido', %s, %s::jsonb)
                """,
                (
                    tenant_id,
                    idempotency_key,
                    str(order_id),
                    json.dumps({"order_code": order_code, "total_cents": total_cents}),
                ),
            )

        return await self._load_order_by_id(conn, tenant_id=tenant_id, order_id=order_id)

    async def get_customer_order(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        customer_id: int,
        order_code: str,
    ) -> OrderSummary:
        """Consulta un pedido imponiendo aislamiento estricto por customer_id en código (H5)."""
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id FROM orders
                WHERE tenant_id = %s AND customer_id = %s AND order_code = %s
                """,
                (tenant_id, customer_id, order_code),
            )
            row = await cur.fetchone()
        if row is None:
            raise OrderNotFoundError(f"Pedido {order_code} no encontrado para este cliente")
        return await self._load_order_by_id(conn, tenant_id=tenant_id, order_id=int(row["id"]))

    async def transition_order_status(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        order_id: int,
        target_status: OrderStatus,
        actor: ActorRole,
        reason: str = "",
    ) -> OrderSummary:
        """Ejecuta una transición de estado validada por la máquina de estados y registrada."""
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT status FROM orders
                WHERE tenant_id = %s AND id = %s
                FOR UPDATE
                """,
                (tenant_id, order_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise OrderNotFoundError(f"Pedido id={order_id} no encontrado")

            current_status = OrderStatus(str(row["status"]))
            validated_target = validate_transition(current_status, target_status, actor=actor)

            await cur.execute(
                """
                UPDATE orders
                SET status = %s, updated_at = NOW()
                WHERE tenant_id = %s AND id = %s
                """,
                (validated_target.value, tenant_id, order_id),
            )
            await cur.execute(
                """
                INSERT INTO order_status_history (
                    tenant_id, order_id, from_status, to_status, actor, reason
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    tenant_id,
                    order_id,
                    current_status.value,
                    validated_target.value,
                    actor,
                    reason,
                ),
            )

        return await self._load_order_by_id(conn, tenant_id=tenant_id, order_id=order_id)

    async def revalidate_and_confirm_for_payment(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        order_id: int,
        customer_id: int,
        now: datetime | None = None,
    ) -> RevalidationResult:
        """Revalida precios, tarifa y vigencia de reserva antes de pasar a esperando_pago (§9)."""
        current_time = now or datetime.now(UTC)
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, status, delivery_type, shipping_zone_code,
                       total_cents, reservation_expires_at
                FROM orders
                WHERE tenant_id = %s AND id = %s AND customer_id = %s
                FOR UPDATE
                """,
                (tenant_id, order_id, customer_id),
            )
            order_row = await cur.fetchone()
            if order_row is None:
                raise OrderNotFoundError(f"Pedido id={order_id} no encontrado para este cliente")

            cur_status = OrderStatus(str(order_row["status"]))
            if cur_status not in MODIFIABLE_ORDER_STATES:
                raise ValueError(f"El pedido en estado '{cur_status.value}' no puede confirmarse")

            expires_at: datetime | None = order_row["reservation_expires_at"]
            if expires_at is not None and expires_at <= current_time:
                raise ReservationExpiredError("La reserva de stock del pedido ha expirado")

            previous_total_cents = int(order_row["total_cents"])

            # Releer precios vigentes de cada producto en BD
            await cur.execute(
                """
                SELECT oi.id AS item_id, oi.quantity, p.unit_price_cents AS live_price
                FROM order_items oi
                JOIN products p ON p.id = oi.product_id
                WHERE oi.tenant_id = %s AND oi.order_id = %s
                """,
                (tenant_id, order_id),
            )
            item_rows = await cur.fetchall()

            new_subtotal = 0
            for it in item_rows:
                live_price = int(it["live_price"])
                qty = int(it["quantity"])
                line_total = live_price * qty
                new_subtotal += line_total
                await cur.execute(
                    """
                    UPDATE order_items
                    SET unit_price_cents = %s, line_total_cents = %s
                    WHERE id = %s AND tenant_id = %s
                    """,
                    (live_price, line_total, it["item_id"], tenant_id),
                )

            shipping = await self.calculate_shipping(
                conn,
                tenant_id=tenant_id,
                delivery_type=order_row["delivery_type"],
                zone_code=order_row["shipping_zone_code"],
            )
            new_total = new_subtotal + shipping.fee_cents
            price_changed = new_total != previous_total_cents

            await cur.execute(
                """
                UPDATE orders
                SET subtotal_cents = %s,
                    shipping_fee_cents = %s,
                    total_cents = %s,
                    updated_at = NOW()
                WHERE tenant_id = %s AND id = %s
                """,
                (new_subtotal, shipping.fee_cents, new_total, tenant_id, order_id),
            )

        if cur_status == OrderStatus.BORRADOR:
            await self.transition_order_status(
                conn,
                tenant_id=tenant_id,
                order_id=order_id,
                target_status=OrderStatus.CONFIRMADO_POR_CLIENTE,
                actor="agent",
                reason="revalidated_customer_confirmation",
            )

        final_order = await self.transition_order_status(
            conn,
            tenant_id=tenant_id,
            order_id=order_id,
            target_status=OrderStatus.ESPERANDO_PAGO,
            actor="agent",
            reason="ready_for_manual_payment",
        )
        return RevalidationResult(
            order=final_order,
            price_changed=price_changed,
            previous_total_cents=previous_total_cents,
        )

    async def release_expired_reservations(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        now: datetime | None = None,
    ) -> int:
        """Libera stock de reservas vencidas y marca los pedidos pendientes como expirados (H11)."""
        current_time = now or datetime.now(UTC)
        expired_order_ids: set[int] = set()

        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, order_id, product_id, quantity
                FROM stock_reservations
                WHERE tenant_id = %s AND status = 'active' AND expires_at <= %s
                FOR UPDATE SKIP LOCKED
                """,
                (tenant_id, current_time),
            )
            rows = await cur.fetchall()

            for row in rows:
                await cur.execute(
                    """
                    UPDATE products
                    SET stock_available = stock_available + %s, updated_at = NOW()
                    WHERE id = %s AND tenant_id = %s
                    """,
                    (int(row["quantity"]), int(row["product_id"]), tenant_id),
                )
                await cur.execute(
                    """
                    UPDATE stock_reservations
                    SET status = 'expired', updated_at = NOW()
                    WHERE id = %s AND tenant_id = %s
                    """,
                    (int(row["id"]), tenant_id),
                )
                expired_order_ids.add(int(row["order_id"]))

        for oid in expired_order_ids:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT status FROM orders WHERE tenant_id = %s AND id = %s",
                    (tenant_id, oid),
                )
                ord_row = await cur.fetchone()
            if ord_row is not None and ord_row["status"] in (
                OrderStatus.BORRADOR.value,
                OrderStatus.CONFIRMADO_POR_CLIENTE.value,
                OrderStatus.ESPERANDO_PAGO.value,
            ):
                await self.transition_order_status(
                    conn,
                    tenant_id=tenant_id,
                    order_id=oid,
                    target_status=OrderStatus.EXPIRADO,
                    actor="system",
                    reason="stock_reservation_ttl_expired",
                )

        return len(rows)
