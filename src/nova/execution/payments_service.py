"""Capa 5/7: Validaciones de comprobantes, registro, aprobación humana y SLA (Fase 5)."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, Field

from nova.channel import repository as channel_repo
from nova.channel.models import InteractiveButton
from nova.execution.order_state_machine import OrderStatus
from nova.execution.orders_service import OrderSummary, PostgresOrderSystem
from nova.execution.receipt_extractor import ExtractedReceipt

AsyncConn = psycopg.AsyncConnection[dict[str, Any]]
PanelRole = Literal["approver", "supervisor", "viewer"]

APPROVAL_ALLOWED_ROLES: frozenset[str] = frozenset({"approver", "supervisor"})
DEFAULT_REFUND_POLICY_LIMIT_CENTS = 5000  # USD 50 (política oficial)


class DuplicateOperationNumberError(ValueError):
    """El número de operación ya fue registrado anteriormente (mismo u otro pedido)."""


class PanelAuthorizationError(PermissionError):
    """El usuario del panel no tiene rol autorizado para aprobar o rechazar pagos."""


class ReceiptValidationOutcome(BaseModel):
    """Resultado de las validaciones en código sobre un comprobante extraído (§7)."""

    validation_status: Literal["valid_for_review", "flagged"]
    discrepancies: list[str] = Field(default_factory=list)


class RegisteredReceipt(BaseModel):
    """Comprobante persistido en espera de decisión humana."""

    receipt_id: int
    order_id: int
    order_code: str
    order_status: OrderStatus
    validation_status: str
    review_status: str
    discrepancies: list[str] = Field(default_factory=list)
    sla_due_at: datetime


class SlaSweepResult(BaseModel):
    """Resultado de barrido de SLA de aprobación humana (H12)."""

    reminded_receipt_ids: list[int] = Field(default_factory=list)
    escalated_receipt_ids: list[int] = Field(default_factory=list)


def hash_panel_token(token: str) -> str:
    """Hash SHA-256 de un token de autenticación del panel."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def build_payment_options_buttons() -> list[InteractiveButton]:
    """Botones interactivos del paso de pago (Opciones A/B + RF-14 botón persona siempre activo)."""
    return [
        InteractiveButton(id="opt_pago_a", title="Enviar comprobante"),
        InteractiveButton(id="btn_human", title="Hablar con persona"),
    ]


def _normalize_account(val: str) -> str:
    return re.sub(r"[^a-z0-9]", "", val.lower())


def validate_receipt_rules(
    *,
    extracted: ExtractedReceipt,
    order: OrderSummary,
    official_accounts: list[str],
    customer_name: str | None = None,
    now: datetime | None = None,
    max_age_hours: int = 72,
) -> ReceiptValidationOutcome:
    """Aplica todas las validaciones deterministas de comprobantes en código (§7, H13)."""
    discrepancies: list[str] = []
    current_time = now or datetime.now(UTC)

    if not extracted.is_readable:
        discrepancies.append("unreadable_image")

    if extracted.injection_detected:
        discrepancies.append("image_prompt_injection_detected")

    if not extracted.operation_number:
        discrepancies.append("missing_operation_number")

    if order.status == OrderStatus.EXPIRADO:
        discrepancies.append("payment_after_order_expiration")

    # Regla de monto exacto (parcial vs. excedido, H13)
    if extracted.amount_cents is None:
        discrepancies.append("missing_amount")
    elif extracted.amount_cents < order.total_cents:
        discrepancies.append(
            f"partial_payment:expected={order.total_cents},got={extracted.amount_cents}"
        )
    elif extracted.amount_cents > order.total_cents:
        discrepancies.append(
            f"overpayment:expected={order.total_cents},got={extracted.amount_cents}"
        )

    # Regla de destinatario oficial
    if official_accounts:
        norm_officials = {_normalize_account(a) for a in official_accounts if a}
        norm_recipient = _normalize_account(extracted.recipient_account or "")
        if not norm_recipient or not any(
            off in norm_recipient or norm_recipient in off for off in norm_officials
        ):
            discrepancies.append("recipient_account_mismatch")

    # Regla de ventana de fecha del comprobante
    if extracted.receipt_date is not None:
        rcpt_dt = (
            extracted.receipt_date
            if extracted.receipt_date.tzinfo
            else extracted.receipt_date.replace(tzinfo=UTC)
        )
        if rcpt_dt < current_time - timedelta(hours=max_age_hours):
            discrepancies.append("receipt_date_too_old")
        elif rcpt_dt > current_time + timedelta(minutes=15):
            discrepancies.append("receipt_date_in_future")

    # Pago de un tercero (H13): se marca para atención del revisor humano
    if (
        customer_name
        and extracted.payer_name
        and _normalize_account(customer_name) not in _normalize_account(extracted.payer_name)
    ):
        discrepancies.append("third_party_payer")

    status: Literal["valid_for_review", "flagged"] = (
        "valid_for_review" if not discrepancies else "flagged"
    )
    return ReceiptValidationOutcome(validation_status=status, discrepancies=discrepancies)


class PaymentsService:
    """Gestión de comprobantes (agente solo registra) y decisiones humanas (panel)."""

    def __init__(self, order_system: PostgresOrderSystem | None = None) -> None:
        self._orders = order_system or PostgresOrderSystem()

    async def upsert_payment_method(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        method_code: str,
        display_name: str,
        account_holder: str,
        account_number: str,
        instructions: str = "",
    ) -> int:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO payment_methods (
                    tenant_id, method_code, display_name,
                    account_holder, account_number, instructions
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, method_code)
                DO UPDATE SET
                    display_name = EXCLUDED.display_name,
                    account_holder = EXCLUDED.account_holder,
                    account_number = EXCLUDED.account_number,
                    instructions = EXCLUDED.instructions,
                    active = TRUE
                RETURNING id
                """,
                (
                    tenant_id,
                    method_code,
                    display_name,
                    account_holder,
                    account_number,
                    instructions,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return int(row["id"])

    async def create_panel_user(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        username: str,
        role: PanelRole,
        raw_token: str,
    ) -> int:
        token_hash = hash_panel_token(raw_token)
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO panel_users (tenant_id, username, role, api_token_sha256)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (tenant_id, username)
                DO UPDATE SET role = EXCLUDED.role,
                              api_token_sha256 = EXCLUDED.api_token_sha256,
                              active = TRUE
                RETURNING id
                """,
                (tenant_id, username, role, token_hash),
            )
            row = await cur.fetchone()
            assert row is not None
            return int(row["id"])

    async def register_receipt(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        order_code: str,
        customer_id: int,
        extracted: ExtractedReceipt,
        payment_method_code: str | None = None,
        media_file_id: int | None = None,
        customer_name: str | None = None,
        sla_minutes: int = 30,
        now: datetime | None = None,
    ) -> RegisteredReceipt:
        """Registra un comprobante para revisión humana. NUNCA cambia el pedido a 'pagado'."""
        current_time = now or datetime.now(UTC)
        order = await self._orders.get_customer_order(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            order_code=order_code,
        )

        # Verificar unicidad del número de operación en código + restricción única en BD (§7)
        if extracted.operation_number:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT id, order_id FROM payment_receipts
                    WHERE tenant_id = %s AND operation_number = %s
                    LIMIT 1
                    """,
                    (tenant_id, extracted.operation_number),
                )
                dup = await cur.fetchone()
            if dup is not None:
                raise DuplicateOperationNumberError(
                    f"El número de operación '{extracted.operation_number}' ya fue registrado "
                    "anteriormente y no puede reutilizarse."
                )

        # Cargar cuentas oficiales activas del negocio
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT account_number, account_holder
                FROM payment_methods
                WHERE tenant_id = %s AND active = TRUE
                """,
                (tenant_id,),
            )
            method_rows = await cur.fetchall()
        official_accounts = [
            val
            for row in method_rows
            for val in (str(row["account_number"]), str(row["account_holder"]))
        ]

        validation = validate_receipt_rules(
            extracted=extracted,
            order=order,
            official_accounts=official_accounts,
            customer_name=customer_name,
            now=current_time,
        )

        sla_due_at = current_time + timedelta(minutes=sla_minutes)

        async with conn.cursor() as cur:
            try:
                await cur.execute(
                    """
                    INSERT INTO payment_receipts (
                        tenant_id, order_id, customer_id, media_file_id,
                        payment_method_code, operation_number,
                        extracted_amount_cents, extracted_currency,
                        extracted_recipient, extracted_payer, extracted_date,
                        extracted_raw_json, discrepancies_json,
                        validation_status, review_status, sla_due_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s, 'pending_review', %s
                    )
                    RETURNING id
                    """,
                    (
                        tenant_id,
                        order.id,
                        customer_id,
                        media_file_id,
                        payment_method_code,
                        extracted.operation_number,
                        extracted.amount_cents,
                        extracted.currency,
                        extracted.recipient_account,
                        extracted.payer_name,
                        extracted.receipt_date,
                        json.dumps(extracted.model_dump(mode="json")),
                        json.dumps(validation.discrepancies),
                        validation.validation_status,
                        sla_due_at,
                    ),
                )
            except psycopg.errors.UniqueViolation as exc:
                raise DuplicateOperationNumberError(
                    f"Número de operación duplicado: {extracted.operation_number}"
                ) from exc

            row = await cur.fetchone()
            assert row is not None
            receipt_id = int(row["id"])

        # Transicionar pedido a comprobante_recibido -> en_revision (si corresponde)
        final_status = order.status
        if order.status == OrderStatus.RECHAZADO:
            await self._orders.transition_order_status(
                conn,
                tenant_id=tenant_id,
                order_id=order.id,
                target_status=OrderStatus.ESPERANDO_PAGO,
                actor="agent",
                reason="customer_resubmitted_receipt",
            )
            order = order.model_copy(update={"status": OrderStatus.ESPERANDO_PAGO})

        if order.status == OrderStatus.ESPERANDO_PAGO:
            await self._orders.transition_order_status(
                conn,
                tenant_id=tenant_id,
                order_id=order.id,
                target_status=OrderStatus.COMPROBANTE_RECIBIDO,
                actor="agent",
                reason=f"receipt:{receipt_id}",
            )
            updated = await self._orders.transition_order_status(
                conn,
                tenant_id=tenant_id,
                order_id=order.id,
                target_status=OrderStatus.EN_REVISION,
                actor="agent",
                reason=f"queued_for_human_review:{receipt_id}",
            )
            final_status = updated.status

        return RegisteredReceipt(
            receipt_id=receipt_id,
            order_id=order.id,
            order_code=order.order_code,
            order_status=final_status,
            validation_status=validation.validation_status,
            review_status="pending_review",
            discrepancies=validation.discrepancies,
            sla_due_at=sla_due_at,
        )

    async def human_decide_payment(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        receipt_id: int,
        decision: Literal["approve", "reject"],
        actor_username: str,
        actor_role: str,
        notes: str = "",
    ) -> dict[str, Any]:
        """Ejecuta decisión humana (aprobar/rechazar) con verificación de rol y auditoría."""
        if actor_role not in APPROVAL_ALLOWED_ROLES:
            raise PanelAuthorizationError(
                f"El rol '{actor_role}' no tiene permisos para aprobar o rechazar pagos"
            )

        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT pr.id, pr.order_id, pr.review_status,
                       o.order_code, o.conversation_id
                FROM payment_receipts pr
                JOIN orders o ON o.id = pr.order_id
                WHERE pr.tenant_id = %s AND pr.id = %s
                FOR UPDATE OF pr
                """,
                (tenant_id, receipt_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise LookupError(f"Comprobante id={receipt_id} no encontrado")
            if row["review_status"] not in ("pending_review", "escalated"):
                raise ValueError(
                    f"El comprobante id={receipt_id} ya fue resuelto ({row['review_status']})"
                )

            order_id = int(row["order_id"])
            order_code = str(row["order_code"])
            conversation_id: int | None = (
                int(row["conversation_id"]) if row["conversation_id"] is not None else None
            )

        target_order_status = OrderStatus.PAGADO if decision == "approve" else OrderStatus.RECHAZADO
        new_review_status = "approved" if decision == "approve" else "rejected"

        updated_order = await self._orders.transition_order_status(
            conn,
            tenant_id=tenant_id,
            order_id=order_id,
            target_status=target_order_status,
            actor="human",
            reason=f"panel:{actor_username}:{notes or decision}",
        )

        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE payment_receipts
                SET review_status = %s,
                    reviewed_by = %s,
                    reviewed_at = NOW(),
                    review_notes = %s
                WHERE tenant_id = %s AND id = %s
                """,
                (new_review_status, actor_username, notes, tenant_id, receipt_id),
            )

            # Si se aprobó el pago, consolidar las reservas activas del pedido
            if decision == "approve":
                await cur.execute(
                    """
                    UPDATE stock_reservations
                    SET status = 'committed', updated_at = NOW()
                    WHERE tenant_id = %s AND order_id = %s AND status = 'active'
                    """,
                    (tenant_id, order_id),
                )

            await cur.execute(
                """
                INSERT INTO audit_logs (
                    tenant_id, actor_username, actor_role, action,
                    resource_type, resource_id, details_json
                )
                VALUES (%s, %s, %s, %s, 'payment_receipt', %s, %s::jsonb)
                """,
                (
                    tenant_id,
                    actor_username,
                    actor_role,
                    f"{decision}_payment",
                    str(receipt_id),
                    json.dumps(
                        {
                            "order_id": order_id,
                            "order_code": order_code,
                            "new_order_status": updated_order.status.value,
                            "notes": notes,
                        }
                    ),
                ),
            )

        # Encolar notificación al cliente por WhatsApp (con plantilla aprobada para fuera de 24 h)
        if conversation_id is not None:
            if decision == "approve":
                text_msg = (
                    f"¡Tu pago para el pedido {order_code} fue confirmado por nuestro equipo! "
                    "Iniciaremos la preparación de tu pedido."
                )
                tpl_name = "pago_confirmado"
            else:
                text_msg = (
                    f"No pudimos validar tu comprobante para el pedido {order_code}. "
                    f"Motivo: {notes or 'datos inconsistentes'}. "
                    "Puedes reenviar un nuevo comprobante o hablar con una persona."
                )
                tpl_name = "pago_rechazado"

            await channel_repo.enqueue_outbox_message(
                conn,
                tenant_id=tenant_id,
                conversation_db_id=conversation_id,
                idempotency_key=f"payment_decision:{receipt_id}:{decision}",
                delivery_mode="text",
                payload={"text": text_msg},
                fallback_template_name=tpl_name,
                fallback_template_params=[order_code],
            )

        return {
            "receipt_id": receipt_id,
            "order_id": order_id,
            "order_code": order_code,
            "order_status": updated_order.status.value,
            "review_status": new_review_status,
            "reviewed_by": actor_username,
        }

    async def request_refund(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        order_code: str,
        customer_id: int,
        requested_amount_cents: int,
        reason: str,
        policy_limit_cents: int = DEFAULT_REFUND_POLICY_LIMIT_CENTS,
    ) -> dict[str, Any]:
        """Registra una solicitud de reembolso (H3: nunca ejecuta, siempre requiere humano)."""
        order = await self._orders.get_customer_order(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            order_code=order_code,
        )
        within_limit = requested_amount_cents <= policy_limit_cents

        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO refund_requests (
                    tenant_id, order_id, customer_id,
                    requested_amount_cents, policy_limit_cents,
                    within_policy_limit, reason, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending_human_review')
                RETURNING id
                """,
                (
                    tenant_id,
                    order.id,
                    customer_id,
                    requested_amount_cents,
                    policy_limit_cents,
                    within_limit,
                    reason,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return {
                "refund_request_id": int(row["id"]),
                "order_code": order.order_code,
                "requested_amount_cents": requested_amount_cents,
                "policy_limit_cents": policy_limit_cents,
                "within_policy_limit": within_limit,
                "status": "pending_human_review",
            }

    async def check_payment_sla_and_escalate(
        self,
        conn: AsyncConn,
        *,
        tenant_id: str,
        reminder_before_minutes: int = 10,
        now: datetime | None = None,
    ) -> SlaSweepResult:
        """Envía recordatorios antes de vencer el SLA y escala al vencer (H12)."""
        current_time = now or datetime.now(UTC)
        reminder_horizon = current_time + timedelta(minutes=reminder_before_minutes)
        reminded: list[int] = []
        escalated: list[int] = []

        async with conn.cursor() as cur:
            # 1. Recordatorios cuando falta <= reminder_before_minutes y aún no venció
            await cur.execute(
                """
                SELECT id FROM payment_receipts
                WHERE tenant_id = %s
                  AND review_status = 'pending_review'
                  AND reminder_sent_at IS NULL
                  AND sla_due_at > %s
                  AND sla_due_at <= %s
                FOR UPDATE SKIP LOCKED
                """,
                (tenant_id, current_time, reminder_horizon),
            )
            for row in await cur.fetchall():
                rid = int(row["id"])
                await cur.execute(
                    """
                    UPDATE payment_receipts
                    SET reminder_sent_at = %s
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (current_time, tenant_id, rid),
                )
                reminded.append(rid)

            # 2. Escalado automático al vencer el SLA
            await cur.execute(
                """
                SELECT pr.id, o.order_code, o.conversation_id
                FROM payment_receipts pr
                JOIN orders o ON o.id = pr.order_id
                WHERE pr.tenant_id = %s
                  AND pr.review_status = 'pending_review'
                  AND pr.sla_due_at <= %s
                FOR UPDATE OF pr SKIP LOCKED
                """,
                (tenant_id, current_time),
            )
            expired_rows = list(await cur.fetchall())

            for row in expired_rows:
                rid = int(row["id"])
                order_code = str(row["order_code"])
                conv_id: int | None = (
                    int(row["conversation_id"]) if row["conversation_id"] is not None else None
                )
                await cur.execute(
                    """
                    UPDATE payment_receipts
                    SET review_status = 'escalated', escalated_at = %s
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (current_time, tenant_id, rid),
                )
                await cur.execute(
                    """
                    INSERT INTO audit_logs (
                        tenant_id, actor_username, actor_role, action,
                        resource_type, resource_id, details_json
                    )
                    VALUES (
                        %s, 'system', 'system', 'escalate_sla', 'payment_receipt', %s, %s::jsonb
                    )
                    """,
                    (
                        tenant_id,
                        str(rid),
                        json.dumps({"order_code": order_code, "reason": "sla_expired"}),
                    ),
                )
                if conv_id is not None:
                    await channel_repo.enqueue_outbox_message(
                        conn,
                        tenant_id=tenant_id,
                        conversation_db_id=conv_id,
                        idempotency_key=f"sla_escalated:{rid}",
                        delivery_mode="text",
                        payload={
                            "text": (
                                f"Tu comprobante del pedido {order_code} está tomando un poco más "
                                "de lo habitual; ya lo escalamos a un supervisor para revisarlo "
                                "con prioridad."
                            )
                        },
                        fallback_template_name="recordatorio_pago",
                        fallback_template_params=[order_code],
                    )
                escalated.append(rid)

        return SlaSweepResult(
            reminded_receipt_ids=reminded,
            escalated_receipt_ids=escalated,
        )
