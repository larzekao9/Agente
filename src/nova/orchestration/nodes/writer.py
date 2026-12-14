"""Redacta la respuesta y la revisa."""

import json
import re
from typing import Any

import structlog

from nova.context.prompts import (
    get_prompt_fingerprint,
)
from nova.execution.chat_questions import COMPLAINT_AGAIN_REPLY, COMPLAINT_REPLY
from nova.execution.commerce_flow import (
    normalize,
    product_tokens,
)
from nova.execution.nlu_nlg import (
    TurnFacts,
    draft_and_verify_reply,
    write_intro,
)
from nova.execution.pregunta_abierta import (
    focus_after,
)
from nova.execution.reply_review import (
    denies_what_it_shows,
    off_context,
    practical_intro,
)
from nova.execution.rescate import (
    build_anchor,
    ensure_next_step,
    ensure_not_repeated,
    format_arm_down_reply,
)
from nova.execution.spelling import vocabulary_of
from nova.memory.rules import track_alternatives
from nova.ops.turn_stats import step
from nova.orchestration.intents import (
    _HUMAN_NOTIFY_FAILED_REPLY,
    _INTRO_ACTIONS,
)
from nova.orchestration.nodes.base import NodeBase
from nova.orchestration.state import (
    NovaState,
)

logger = structlog.get_logger(__name__)


# Datos que el negocio cargó tal cual: el modelo no les agrega nada.
FIXED_TOPICS = {"politica", "horario", "ubicacion", "formas_pago", "qr", "estado_pedido"}
# Preguntas sobre un producto que una lista no contesta: ahí sí redacta el modelo.
OPEN_QUESTION_RE = re.compile(
    r"\b(sirve|sirven|resiste|aguanta|recomiend\w+|cual me|viene|trae|para (exterior|interior))\b"
)


def _only_fixed_data(facts: TurnFacts, user_text: str) -> bool:
    """Hay una política o un estado de pedido y el texto del código ya contesta todo."""
    if facts.read_only_blocked or OPEN_QUESTION_RE.search(normalize(user_text)):
        return False
    listed = all(
        item.get("tema") in FIXED_TOPICS
        or (item.get("tema") == "producto" and item.get("accion") == "catalog")
        for item in facts.items
    )
    # Solo políticas y estado de pedido: lo demás lo redacta el modelo, con verificación.
    return listed and any(item.get("tema") in {"politica", "estado_pedido"} for item in facts.items)


class WriterNodes(NodeBase):
    """Redacta la respuesta y la revisa."""

    async def _strays(self, state: NovaState, facts: TurnFacts, written: str) -> bool:
        """¿El texto del modelo se sale de la conversación o contradice los datos?"""
        if denies_what_it_shows(written, has_products=bool(facts.last_products)):
            logger.warning("model_text_contradicts_facts", preview=written[:80])
            return True
        if self.arm is None:
            return False
        try:
            products = await self.arm.search_catalog(
                tenant_id=state.get("tenant_id") or self.cfg.nova_default_tenant_id, query=None
            )
        except Exception:  # sin catálogo no se puede comparar
            return False
        context = " ".join(
            [
                *(m["content"] for m in self._conversation(state)),
                state.get("user_input", ""),
                facts.fallback_text(),
                json.dumps(facts.items, ensure_ascii=False, default=str),
                state.get("customer_context", ""),
            ]
        )
        strayed = off_context(written, context=context, vocabulary=vocabulary_of(products))
        if strayed:
            logger.warning("model_text_off_context", words=strayed[:5])
        return bool(strayed)

    async def writer_node(self, state: NovaState) -> NovaState:
        with step("etapa", "redactor"):
            return await self._writer(state)

    async def _writer(self, state: NovaState) -> NovaState:
        """El modelo redacta con los hechos de los especialistas y el código verifica."""
        facts = TurnFacts.from_state(state.get("facts") or {})
        arm_calls = list(state.get("arm_calls") or [])
        pending_human = state.get("pending_human_request")
        escalated_ok = False
        human_notify_failed = False
        if facts.escalate_summary:
            escalated_ok = await self._notify_arm_human(state, facts.escalate_summary)
            if escalated_ok:
                arm_calls.append("escalar_a_humano")
                pending_human = None
            else:
                human_notify_failed = True
                pending_human = {
                    "summary": facts.escalate_summary[:600],
                    "message_id": self._message_id(state),
                }
        user_text = state.get("user_input", "")
        if human_notify_failed:
            reply_text, model_used, used_fallback = (
                _HUMAN_NOTIFY_FAILED_REPLY,
                "code:human_notify_failed",
                True,
            )
        elif _only_fixed_data(facts, user_text):
            reply_text, model_used, used_fallback = facts.fallback_text(), "code:datos", False
        elif (state.get("code_only") or facts.verbatim) and not facts.read_only_blocked:
            # Preguntas y cifras de un flujo: el texto es del código y qwen3 solo pone delante una
            # frase natural, que se descarta si afirma algo.
            reply_text, model_used, used_fallback = facts.fallback_text(), "code:flow", False
            # Al pausar o retomar el texto ya se entiende solo.
            if facts.action in _INTRO_ACTIONS and not state.get("topic_notice"):
                intro, intro_model = await write_intro(
                    self.gateway,
                    user_text=user_text,
                    block=reply_text,
                    history=self._history(state),
                    settings=self.cfg,
                )
                intro = practical_intro(intro)
                if intro and not await self._strays(state, facts, intro):
                    reply_text, model_used = f"{intro}\n\n{reply_text}", intro_model
        else:
            reply_text, model_used, used_fallback = await draft_and_verify_reply(
                self.gateway,
                user_text=user_text or "(imagen de comprobante)",
                facts=facts,
                settings=self.cfg,
                history=self._history(state),
                customer_sheet=self._customer_sheet(state),
            )
            # Aquí no se usa `_strays`: recomendar un producto del catálogo que el cliente no
            # nombró es lo que hace un buen vendedor. Los precios ya los revisó el verificador.
            if not used_fallback and denies_what_it_shows(
                reply_text, has_products=bool(facts.last_products)
            ):
                logger.warning("model_text_contradicts_facts", preview=reply_text[:80])
                reply_text, model_used, used_fallback = (
                    facts.fallback_text(),
                    "code:off_context",
                    True,
                )
        lines = (facts.pending_cart or {}).get("lineas") or []
        saved_interest = list(state.get("saved_interest") or [])
        if facts.action == "cart_cancelled":
            saved_interest = list((state.get("pending_cart") or {}).get("lineas") or [])
        elif lines or facts.action == "order_created":
            saved_interest = []
        memory_note: dict[str, str] = {}
        if facts.action == "order_created" and (cart := state.get("pending_cart")):
            lines = ", ".join(f"{ln['cantidad']} × {ln['nombre']}" for ln in cart["lineas"])
            codes = ", ".join(sorted(facts.authorized_order_codes))
            memory_note = {"ultimo_pedido": f"{codes}: {lines}"}
            if cart.get("entrega"):
                memory_note["entrega_preferida"] = str(cart["entrega"])
        elif interest := (lines or saved_interest):
            # Lo que quiere llevar se recuerda aunque no confirme.
            memory_note = {
                "le_interesa": ", ".join(f"{ln['cantidad']} × {ln['nombre']}" for ln in interest)
            }
        # Fase 1-2 (§1.1-§1.3, §2.2): punto seguro (`ancla`), `tropiezos`, ARM caído y no repetir.
        prev_reply = self._last_reply(state)
        prev_tropiezos = int(state.get("tropiezos") or 0)
        prev_arm_fail = int(state.get("arm_fail_count") or 0)
        prev_ancla = state.get("ancla")
        current_products = facts.last_products or list(state.get("last_products") or [])
        is_tropiezo = facts.action.startswith("rescue:") or facts.action == "unrecognized_fallback"

        if facts.action == "arm_unavailable":
            new_arm_fail = prev_arm_fail + 1
            new_tropiezos = prev_tropiezos
            q_tokens = product_tokens(normalize(user_text))
            failed_query = " ".join(q_tokens[:3])
            reply_text = format_arm_down_reply(new_arm_fail, query=failed_query, ancla=prev_ancla)
            model_used = "code:arm_down"
            used_fallback = True
            if prev_ancla is None and failed_query:
                new_ancla: dict[str, Any] | None = {
                    "tema": "productos",
                    "etiqueta": failed_query,
                    "pregunta": f"¿quieres que revisemos {failed_query} ahora?",
                    "opciones": [],
                }
            else:
                new_ancla = prev_ancla
        elif is_tropiezo:
            new_arm_fail = prev_arm_fail
            new_tropiezos = prev_tropiezos + 1
            new_ancla = prev_ancla
        else:
            new_arm_fail = 0
            new_tropiezos = 0
            new_ancla = build_anchor(
                action=facts.action,
                pending_cart=facts.pending_cart,
                last_products=current_products,
                previous_anchor=prev_ancla,
                focused_product_id=facts.focused_product_id,
            )

        if state.get("route_reason") != "cortesia":
            reply_text = ensure_next_step(reply_text)
        small_talk = state.get("route_reason") in {"saludo", "cortesia"} or bool(
            re.search(r"\bque tal\b|\bcomo (estas|esta|te va)\b", normalize(user_text))
        )
        if state.get("route_reason") == "receipt_image":
            # Cada comprobante es un envío nuevo: el mismo acuse no significa que no se entendió.
            repeated, checked_tropiezos = False, new_tropiezos
        elif small_talk:
            # Charla: repetirse no significa que no se entendió.
            repeated = normalize(reply_text) == normalize(prev_reply)
            checked_tropiezos = new_tropiezos
            if repeated:
                reply_text = "Todo bien por aquí, gracias. ¿Qué andas buscando?"
                repeated = False
        elif reply_text.startswith(COMPLAINT_REPLY):
            # Dos quejas seguidas: se dice otra cosa, sin sacar lo último que se miraba.
            repeated, checked_tropiezos = False, new_tropiezos
            if normalize(prev_reply).startswith(normalize(COMPLAINT_REPLY)):
                reply_text = COMPLAINT_AGAIN_REPLY
        else:
            reply_text, checked_tropiezos, repeated = ensure_not_repeated(
                reply_text,
                prev_reply,
                tropiezos=new_tropiezos if is_tropiezo else prev_tropiezos,
                ancla=new_ancla,
            )
        if repeated:
            new_tropiezos = checked_tropiezos
            model_used = "code:rescue"

        return {
            "arm_calls": arm_calls,
            "topic_choices": (state.get("topic_notice") or {}).get("options"),
            "alternatives": track_alternatives(
                state.get("pending_cart"), facts.pending_cart, state.get("alternatives")
            ),
            "memory_note": memory_note,
            "saved_interest": saved_interest,
            "last_products": current_products,
            "seen_products": self._remember_products(state, current_products),
            "ancla": new_ancla,
            "tropiezos": new_tropiezos,
            "arm_fail_count": new_arm_fail,
            "last_focused_product_id": facts.focused_product_id
            or focus_after(reply_text, state.get("last_focused_product_id")),
            "pending_cart": facts.pending_cart,
            "pending_action": facts.pending_action,
            "commerce_action": facts.action or "unrecognized_fallback",
            "prompt_fingerprint": get_prompt_fingerprint(state.get("route", "atencion")),
            "model_used": model_used,
            "used_fallback": used_fallback,
            "pending_human_request": pending_human,
            "handoff_requested": escalated_ok,
            "reply_text": reply_text,
            "authorized_amounts_bs": sorted(facts.authorized_amounts_bs),
            "authorized_order_codes": sorted(facts.authorized_order_codes),
            "preserve_pii_tokens": sorted(facts.preserve_pii_tokens),
            "outbound_image": facts.outbound_image,
        }
