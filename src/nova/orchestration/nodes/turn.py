"""Entrada y cierre del turno."""

import structlog

from nova.execution.output_verifier import verify_output_text
from nova.execution.reply_review import (
    price_changes,
    tidy_reply,
)
from nova.ops.degradation import (
    DegradationMode,
    build_degraded_reply,
    parse_degradation_mode,
)
from nova.orchestration.nodes.base import NodeBase
from nova.orchestration.state import (
    STATE_SCHEMA_VERSION,
    ConversationTurnMessage,
    NovaState,
)
from nova.security.guardrails import evaluate_input_guardrails
from nova.security.pii import mask_pii

logger = structlog.get_logger(__name__)


class TurnNodes(NodeBase):
    """Entrada y cierre del turno."""

    async def degradation_gate(self, state: NovaState) -> NovaState:
        mode = parse_degradation_mode(
            state.get("degradation_mode") or self.cfg.nova_degradation_mode
        )
        degraded = build_degraded_reply(mode)
        if degraded is not None:
            return {
                "schema_version": STATE_SCHEMA_VERSION,
                "degradation_mode": mode.value,
                "route": "handoff" if degraded.handoff_requested else "atencion",
                "route_source": "degradation",
                "route_reason": f"mode:{mode.value}",
                "model_tier": "small",
                "model_used": f"degraded:{mode.value}",
                "used_fallback": True,
                "handoff_requested": degraded.handoff_requested,
                "reply_text": degraded.text,
            }
        # Capa 2: Guardrail de entrada (inyección de prompt, exfiltración, descuentos falsos)
        guard = evaluate_input_guardrails(state.get("user_input", ""))
        if guard.blocked and guard.safe_rejection_reply:
            logger.warning(
                "input_guardrail_blocked",
                flags=guard.flags,
                masked_input=guard.masked_for_log[:200],
            )
            return {
                "schema_version": STATE_SCHEMA_VERSION,
                "degradation_mode": mode.value,
                "route": "atencion",
                "route_source": "input_guardrail",
                "route_reason": ",".join(guard.flags),
                "model_tier": "small",
                "model_used": "guardrail:blocked",
                "used_fallback": False,
                "handoff_requested": False,
                "reply_text": guard.safe_rejection_reply,
            }

        # El checkpointer conserva los campos no actualizados entre turnos.
        # Una entrada válida no debe heredar el rechazo ni su ruta anterior.
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "degradation_mode": mode.value,
            "route_source": "",
            "route_reason": "",
            "model_used": "",
            "used_fallback": False,
            "handoff_requested": False,
            "reply_text": "",
        }

    def route_after_gate(self, state: NovaState) -> str:
        mode = parse_degradation_mode(state.get("degradation_mode"))
        if mode in (DegradationMode.OFF, DegradationMode.HUMAN_ONLY, DegradationMode.NO_LLM):
            return "finalize"
        if state.get("route_source") == "input_guardrail":
            return "finalize"
        return "router"

    async def finalize_node(self, state: NovaState) -> NovaState:
        next_turn = int(state.get("turn_count") or 0) + 1
        user_text = state.get("user_input", "")
        reply_text = state.get("reply_text", "")

        # Capa 5/6: Verificación de frases prohibidas y enmascarado de PII antes de salir
        if state.get("commerce_action"):
            # Respuesta armada por código: cada cifra y código debe venir de la respuesta del ARM.
            out_check = verify_output_text(
                reply_text,
                authorized_amounts_bs=set(state.get("authorized_amounts_bs") or []),
                authorized_order_codes=set(state.get("authorized_order_codes") or []),
            )
        else:
            out_check = verify_output_text(reply_text)
        if not out_check.ok:
            logger.warning("output_guardrail_rejected", violations=out_check.violations)
            reply_text = (
                "No puedo confirmar esa información automáticamente. "
                "¿Deseas que te conecte con una persona de nuestro equipo para ayudarte?"
            )
        safe_reply = mask_pii(
            reply_text,
            preserve_tokens=state.get("preserve_pii_tokens") or None,
        )
        earlier = self._conversation(state)
        safe_reply = tidy_reply(
            safe_reply, already_talking=any(m["role"] != "user" for m in earlier)
        )
        if changed := price_changes(safe_reply, earlier):
            safe_reply = f"{changed}\n\n{safe_reply}"

        new_messages: list[ConversationTurnMessage] = [
            {"role": "user", "content": mask_pii(user_text)},
            {"role": "assistant", "content": safe_reply},
        ]
        return {
            "turn_count": next_turn,
            "reply_text": safe_reply,
            "messages": new_messages,
        }
