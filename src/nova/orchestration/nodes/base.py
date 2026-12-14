"""Dependencias y lecturas del estado que usan varias etapas."""

import re
from typing import Any

import structlog

from nova.arm.client import ArmApiError, ArmUnavailableError, OrderSystem
from nova.config import Settings
from nova.context.rag import SelfCorrectiveRagService
from nova.context.transcript import customer_said, recall
from nova.execution.commerce_flow import (
    CONFIRM_RE,
    normalize,
)
from nova.execution.receipt_extractor import (
    ReceiptExtractor,
)
from nova.infra.models_gateway import (
    ModelGateway,
)
from nova.infra.storage import StorageBackend
from nova.ops.degradation import (
    DegradationMode,
    parse_degradation_mode,
)
from nova.orchestration.router import HybridRouter
from nova.orchestration.state import (
    NovaState,
)
from nova.security.pii import mask_pii

logger = structlog.get_logger(__name__)


class NodeBase:
    """Dependencias y lecturas del estado que usan varias etapas."""

    def __init__(
        self,
        *,
        gateway: ModelGateway,
        cfg: Settings,
        router: HybridRouter,
        arm: OrderSystem | None,
        rag_service: SelfCorrectiveRagService | None,
        media_storage: StorageBackend | None,
        extractor: ReceiptExtractor | None,
    ) -> None:
        self.arm = arm
        self.cfg = cfg
        self.extractor = extractor
        self.gateway = gateway
        self.media_storage = media_storage
        self.rag_service = rag_service
        self.router = router

    def _uses_arm(self, state: NovaState) -> bool:
        return self.arm is not None and bool(state.get("resource_id"))

    def _conversation(self, state: NovaState) -> list[dict[str, str]]:
        """Toda la conversación; sin las bandejas (pruebas), lo que guarda el grafo."""
        said = state.get("transcript") or state.get("messages") or []
        return [{"role": str(m["role"]), "content": str(m["content"])} for m in said]

    def _history(self, state: NovaState) -> list[str]:
        return recall(
            self._conversation(state),
            state.get("user_input", ""),
            related=state.get("related_past"),
        )

    def _last_reply(self, state: NovaState) -> str:
        said = reversed(state.get("messages") or [])
        return next((str(m["content"]) for m in said if m["role"] != "user"), "")

    def _paged_reply(self, state: NovaState) -> str:
        """La última lista por páginas de las que aún se recuerdan."""
        said = [m for m in (state.get("messages") or []) if m["role"] != "user"]
        texts = (str(m["content"]) for m in reversed(said[-6:]))
        return next((t for t in texts if "Te muestro" in t and " de " in t), "")

    def _answers_us(self, state: NovaState, text: str) -> bool:
        """Un «sí», «ok» o «no» suelto solo vale si acabamos de preguntar por el pedido."""
        norm = normalize(text)
        bare_no = bool(re.match(r"^\s*(no|nop)[\s.!]*$", norm))
        if "confirm" in norm or not (CONFIRM_RE.match(norm) or bare_no):
            return True
        last = self._last_reply(state)
        return any(
            w in normalize(last) for w in ("confirm", "recog", "delivery", "cual", "cambiar")
        )

    def _customer_sheet(self, state: NovaState, *, with_said: bool = True) -> str:
        """Todo lo que sabemos de este cliente, para que el modelo no lo pierda de vista."""
        parts: list[str] = []
        # Todo lo que ha contado (no solo los últimos turnos): «estoy arreglando la puerta».
        said = customer_said(self._conversation(state))
        if said and with_said:
            parts.append("Lo que te ha contado, en orden: " + said)
        cart = (state.get("pending_cart") or {}).get("lineas")
        if cart:
            items = ", ".join(f"{ln['cantidad']} × {ln['nombre']}" for ln in cart)
            parts.append(f"Carrito sin confirmar: {items}")
        if saved := state.get("saved_interest"):
            items = ", ".join(f"{ln['cantidad']} × {ln['nombre']}" for ln in saved)
            parts.append(f"Estaba viendo y no confirmó: {items}")
        if seen := state.get("last_products"):
            parts.append("Productos que vio: " + ", ".join(p["nombre"] for p in seen[:6]))
        if memory := state.get("customer_context"):
            parts.append(memory)
        return "\n".join(parts)

    def _message_id(self, state: NovaState) -> str:
        return state.get("message_id") or (
            f"turn-{state.get('conversation_id')}-{state.get('turn_count', 0)}"
        )

    def _is_read_only(self, state: NovaState) -> bool:
        mode = parse_degradation_mode(state.get("degradation_mode"))
        return mode == DegradationMode.READ_ONLY

    async def _notify_arm_human(
        self, state: NovaState, summary: str, *, message_id: str | None = None
    ) -> bool:
        """Avisa al ARM (tarea `atencion_cliente`). Devuelve False si el aviso falló (§3.1)."""
        if self.arm is None or not state.get("resource_id"):
            return True
        try:
            await self.arm.request_human(
                tenant_id=state.get("tenant_id") or self.cfg.nova_default_tenant_id,
                resource_id=state.get("resource_id", ""),
                resumen=mask_pii(summary)[:600],
                kapso_message_id=message_id
                or state.get("message_id")
                or f"turn-{state.get('conversation_id')}-{state.get('turn_count', 0)}",
            )
            return True
        except (ArmUnavailableError, ArmApiError) as exc:
            logger.error("arm_request_human_failed", error=str(exc))
            return False

    def _remember_products(
        self, state: NovaState, current: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        known = {p.get("id"): p for p in [*(state.get("seen_products") or []), *current]}
        return list(known.values())[-40:]
