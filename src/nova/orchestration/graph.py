"""Capa 4: Grafo LangGraph con checkpointer en PostgreSQL y especialistas controlados."""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager
from itertools import takewhile
from typing import Any, cast

import structlog
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from nova.arm.client import ArmApiError, ArmUnavailableError, OrderSystem
from nova.config import Settings, get_settings
from nova.context.prompts import (
    SpecialistName,
    build_system_prompt,
    get_prompt_fingerprint,
)
from nova.context.rag import SelfCorrectiveRagService
from nova.context.transcript import customer_said, recall, refers_back
from nova.execution.arm_tools import tool_buscar_catalogo, tool_registrar_comprobante
from nova.execution.attention_flow import FALLBACK_UNRECOGNIZED_REPLY
from nova.execution.brain import (
    ACTION_INTENT,
    CART_ACTIONS,
    TOO_MANY_REPLY,
    Action,
    asked_question,
    can_confirm,
    decide_turn,
    describe_situation,
    is_explicit_confirm,
    name_from_seen,
    product_clauses,
    run_cart_actions,
)
from nova.execution.business import business_info
from nova.execution.commerce_flow import (
    CONFIRM_RE,
    DELIVERY_ANSWER_RE,
    ORDER_CODE_RE,
    PICK_RE,
    YES_ANSWER_RE,
    CommerceOutcome,
    disambiguation_reply,
    handle_commerce_turn,
    is_cart_reply,
    list_catalog_categories,
    normalize,
    product_tokens,
    quote_cart,
    replace_line,
    stated_delivery,
)
from nova.execution.nlu_nlg import (
    IntentItem,
    IntentKind,
    TurnFacts,
    UnderstoodTurn,
    _action_required_groups,
    collect_turn_facts,
    draft_and_verify_reply,
    is_delivery_or_shipping_reply,
    understand_turn,
    write_intro,
)
from nova.execution.output_verifier import verify_output_text
from nova.execution.photo import (
    PAYMENT_WORDS_RE,
    absorb_facts,
    adds_nothing,
    merge_facts,
    photo_facts,
)
from nova.execution.postsale_flow import (
    CANCEL_RE,
    READ_ONLY_REPLY,
    RETURN_POLICY_RE,
    RETURN_RE,
    handle_postsale_turn,
)
from nova.execution.postsale_flow import CANCEL_RE as ORDER_CANCEL_RE
from nova.execution.pregunta_abierta import (
    OpenAnswer,
    focus_after,
    product_question,
    resolve_open_question,
)
from nova.execution.receipt_extractor import (
    OllamaVisionReceiptExtractor,
    ReceiptExtractor,
    extracted_to_arm_datos,
)
from nova.execution.reply_review import (
    denies_what_it_shows,
    off_context,
    practical_intro,
    price_changes,
    tidy_reply,
)
from nova.execution.rescate import (
    build_anchor,
    ensure_next_step,
    ensure_not_repeated,
    format_arm_down_reply,
    is_gibberish,
    is_insult,
    is_uncertain_or_abort,
    rescue_reply,
    resolve_product_reference,
)
from nova.execution.scoped_arm import ScopedOrderSystem
from nova.execution.spelling import fix_message, vocabulary_of
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import (
    ChatMessage,
    ModelGateway,
    ModelUnavailableError,
    get_model_gateway,
)
from nova.infra.storage import StorageBackend, get_storage_backend
from nova.memory.replies import topic_outcome
from nova.memory.revision import find_revision
from nova.memory.rules import track_alternatives
from nova.ops.degradation import (
    DegradationMode,
    build_degraded_reply,
    parse_degradation_mode,
)
from nova.orchestration.router import HybridRouter, classify_by_rules
from nova.orchestration.state import (
    STATE_SCHEMA_VERSION,
    ConversationTurnMessage,
    NovaState,
)
from nova.security.guardrails import evaluate_input_guardrails
from nova.security.pii import mask_pii

logger = structlog.get_logger(__name__)

MAX_HISTORY_MESSAGES = 12

SPECIALISTS: tuple[SpecialistName, ...] = ("atencion", "ventas", "pagos", "postventa", "handoff")

INTENT_SPECIALIST: dict[str, SpecialistName] = {
    "saludo": "atencion",
    "cortesia": "atencion",
    "horario": "atencion",
    "ubicacion": "atencion",
    "politica": "atencion",
    "envio": "atencion",
    "asesoria": "atencion",
    "producto": "atencion",
    "fuera_de_tema": "atencion",
    "pedido": "ventas",
    "carrito": "ventas",
    "formas_pago": "pagos",
    "qr": "pagos",
    "ya_pague": "pagos",
    "estado_pedido": "postventa",
    "cancelar": "postventa",
    "devolucion": "postventa",
    "persona": "handoff",
}

def owned_intent(intent: IntentKind, text: str) -> IntentKind:
    """Pedir cancelar o devolver es de postventa aunque se haya leído como pregunta de política."""
    if intent != "politica":
        return intent
    norm = normalize(text)
    if RETURN_POLICY_RE.search(norm):
        return intent
    if ORDER_CANCEL_RE.search(norm):
        return "cancelar"
    return "devolucion" if RETURN_RE.search(norm) else intent


# Pasos que no escriben nada en el ARM: admiten una frase natural delante.
_INTRO_ACTIONS = {
    "cart_started",
    "quoted",
    "ambiguous",
    "ask_delivery",
    "ask_change",
    "cart_view",
    "cart_cancelled",
    "out_of_stock",
}

_EXACT_BLOCK_ACTIONS = {
    "quoted",
    "cart_quoted",
    "order_created",
    "order_status",
    "ambiguous",
    "disambiguate",
    "catalog",
}


def _facts_from_outcome(
    outcome: CommerceOutcome, *, pending_cart: dict[str, Any] | None
) -> TurnFacts:
    """Hechos de un paso de flujo (carrito, cancelación, devolución o delivery)."""
    exact_blocks = [outcome.reply_text] if outcome.action in _EXACT_BLOCK_ACTIONS else []
    return TurnFacts(
        items=[
            {
                "tema": outcome.action or "flujo_activo",
                "bloque_exacto_adjunto": bool(exact_blocks),
                "respuesta_arm": outcome.reply_text,
            }
        ],
        exact_blocks=exact_blocks,
        fallback_parts=[outcome.reply_text],
        authorized_amounts_bs=set(outcome.authorized_amounts_bs),
        authorized_order_codes=set(outcome.authorized_order_codes),
        preserve_pii_tokens=set(outcome.preserve_pii_tokens),
        required_tokens=set(outcome.authorized_order_codes) if exact_blocks else set(),
        required_any_groups=_action_required_groups(outcome.action),
        outbound_image=outcome.outbound_image,
        pending_cart=pending_cart,
        pending_action=outcome.pending_action,
        escalate_summary=outcome.escalate_summary,
        action=outcome.action,
        read_only_blocked=outcome.action == "read_only_blocked",
    )


def make_thread_id(tenant_id: str, conversation_id: int | str) -> str:
    """Construye un thread_id aislado por inquilino y conversación."""
    return f"{tenant_id}:{conversation_id}"


_READ_ONLY_INTENTS = frozenset(
    {
        "saludo", "cortesia", "horario", "ubicacion", "formas_pago", "qr", "politica", "envio",
        "producto", "estado_pedido", "asesoria",
    }
)  # fmt: skip


def build_nova_graph(
    *,
    gateway: ModelGateway,
    settings: Settings | None = None,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    rag_service: SelfCorrectiveRagService | None = None,
    arm: OrderSystem | None = None,
    storage: StorageBackend | None = None,
    receipt_extractor: ReceiptExtractor | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Construye y compila el grafo LangGraph de Nova (Fases 2-3).

    Con `arm`, un nodo de comercio por código atiende comprobantes, datos del negocio,
    catálogo, carrito, pedido y estado antes del modelo.
    """
    cfg = settings or get_settings()
    router = HybridRouter(gateway=gateway, settings=cfg)
    media_storage = storage or (get_storage_backend(cfg) if arm is not None else None)
    extractor = receipt_extractor or (
        OllamaVisionReceiptExtractor(cfg) if arm is not None else None
    )

    async def degradation_gate(state: NovaState) -> NovaState:
        mode = parse_degradation_mode(state.get("degradation_mode") or cfg.nova_degradation_mode)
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

        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "degradation_mode": mode.value,
        }

    def route_after_gate(state: NovaState) -> str:
        mode = parse_degradation_mode(state.get("degradation_mode"))
        if mode in (DegradationMode.OFF, DegradationMode.HUMAN_ONLY, DegradationMode.NO_LLM):
            return "finalize"
        if state.get("route_source") == "input_guardrail":
            return "finalize"
        return "router"

    def _uses_arm(state: NovaState) -> bool:
        return arm is not None and bool(state.get("resource_id"))

    async def router_node(state: NovaState) -> NovaState:
        if _uses_arm(state):
            return await _supervise(state)
        decision = await router.route(
            state.get("user_input", ""),
            button_reply_id=state.get("button_reply_id"),
            has_image=bool(state.get("has_image", False)),
        )
        return {
            "route": decision.route,
            "route_source": decision.source,
            "route_reason": decision.reason,
            "model_tier": decision.model_tier,
            "plan": [],
            "facts": None,
            "specialists_used": [],
        }

    async def _supervise(state: NovaState) -> NovaState:
        """El modelo lee el mensaje y decide qué especialistas trabajan y con qué datos.

        Solo se saltan el modelo los casos inequívocos: petición explícita de persona, imagen de
        comprobante y la respuesta a un paso que el agente acaba de pedir.
        """
        text = state.get("user_input", "")
        pending_cart = state.get("pending_cart")
        pending_action = state.get("pending_action")
        pending_human = state.get("pending_human_request")
        if pending_human and _uses_arm(state):
            retried_ok = await _notify_arm_human(
                state,
                str(pending_human.get("summary") or "Pedido de atención humana pendiente"),
                message_id=str(pending_human.get("message_id") or "") or None,
            )
            if retried_ok:
                pending_human = None

        def _decide(plan: list[dict[str, Any]], source: str, reason: str) -> NovaState:
            route: SpecialistName = plan[0]["specialist"] if plan else "handoff"
            return {
                "route": route,
                "route_source": source,
                "route_reason": reason,
                "model_tier": "small",
                "plan": plan,
                "facts": None,
                "specialists_used": [],
                "fixed_input": "",
                "pending_human_request": pending_human,
            }

        if state.get("topic_notice"):
            return _decide([{"specialist": "ventas", "flow": "topic"}], "flow", "topic")

        if state.get("has_image"):
            return await _plan_photo(state, _decide)

        rule = classify_by_rules(text, button_reply_id=state.get("button_reply_id"))
        if rule is not None and rule.route == "handoff":
            return _decide([], "rule", rule.reason)

        if rule is not None and rule.route == "pagos" and rule.reason.startswith("button_reply"):
            intent = "ya_pague" if "comprobante" in text.lower() else "formas_pago"
            step = {"specialist": "pagos", "flow": "intents", "intents": [{"intent": intent}]}
            return _decide([step], "rule", rule.reason)

        if pending_action:
            return _decide(
                [{"specialist": "postventa", "flow": "pending_action"}], "flow", "pending_action"
            )

        # «No, finalmente la de 3»: cambia una elección ya hecha. Va antes de leer el «no».
        if swap := find_revision(
            text,
            pending_cart,
            alternatives=state.get("alternatives"),
            seen=state.get("seen_products"),
        ):
            change = {"specialist": "ventas", "flow": "revision", "out": swap[0], "into": swap[1]}
            return _decide([change], "flow", "revision")

        # «Sí, confirmo» con el carrito completo crea el pedido; no depende del modelo.
        if is_explicit_confirm(text) and can_confirm(text, pending_cart, _last_reply(state)):
            confirm = [Action(accion="confirmar").model_dump()]
            step = {"specialist": "ventas", "flow": "actions", "actions": confirm}
            return _decide([step], "flow", "explicit_confirm")

        # Primero: ¿contesta lo que acabamos de ofrecer? Solo si no, se interpreta el mensaje.
        if answer := resolve_open_question(text, _last_reply(state), pending_cart):
            return _decide(_plan_from_answer(answer), "flow", f"open_question:{answer.kind}")

        # Fase 1 (§1.2/§1.5): rescate determinista ante texto sin sentido, insultos o duda.
        if is_insult(text):
            return _decide(
                [{"specialist": "atencion", "flow": "rescue", "rescue_kind": "insult"}],
                "rule",
                "rescue:insult",
            )
        if is_gibberish(text):
            return _decide(
                [{"specialist": "atencion", "flow": "rescue", "rescue_kind": "gibberish"}],
                "rule",
                "rescue:gibberish",
            )
        has_active_cart_lines = bool(
            pending_cart and pending_cart.get("lineas") and not pending_cart.get("disambiguation")
        )
        if is_uncertain_or_abort(text) and not (
            has_active_cart_lines and re.search(r"\b(mejor no|dejalo|ya no)\b", normalize(text))
        ):
            return _decide(
                [{"specialist": "atencion", "flow": "rescue", "rescue_kind": "uncertain"}],
                "rule",
                "rescue:uncertain",
            )

        # Fase 1 (§1.4): referencia directa a producto visto («cuanto la primera», «dame la otra»).
        if seen_prods := list(state.get("last_products") or []):
            ref_prod, ref_ambig = resolve_product_reference(
                text,
                seen_prods,
                last_focused_id=state.get("last_focused_product_id"),
            )
            t_norm = normalize(text)
            asks_info = bool(
                re.search(r"\b(cuanto|precio|vale|cuesta|caracterist|detalle|stock|hay)\b", t_norm)
                or "?" in text
            )
            wants_buy = bool(
                re.search(r"\b(dame|quiero|llevo|ponme|agrega|anade|compro)\b", t_norm)
            )
            if ref_prod is not None and asks_info and not wants_buy:
                ref_step: dict[str, Any] = {
                    "specialist": "atencion",
                    "flow": "intents",
                    "intents": [{"intent": "producto", "query": str(ref_prod["nombre"])}],
                    "direct": True,
                }
                return _decide([ref_step], "flow", "product_reference_info")
            if (ref_prod is not None and wants_buy) or (ref_ambig and wants_buy):
                step = {
                    "specialist": "ventas",
                    "flow": "intents",
                    "intents": [{"intent": "pedido"}],
                }
                return _decide([step], "flow", "product_reference_buy")
        # Cancelar un pedido ya creado no se deja al modelo: sin carrito (o nombrando el código)
        # no hay otra cosa que cancelar. Con carrito, «¿puedo cancelar mi pedido?» lo lee como
        # «ver carrito».
        said = normalize(text)
        if ORDER_CANCEL_RE.search(said) and (
            ORDER_CODE_RE.search(text)
            or (not (pending_cart or {}).get("lineas") and "pedido" in said)
            or (pending_cart and "?" in text)
        ):
            cancel_step: dict[str, Any] = {
                "specialist": "postventa",
                "flow": "intents",
                "intents": [{"intent": "cancelar", "query": text}],
            }
            return _decide([cancel_step], "flow", "cancel_question")
        if is_delivery_or_shipping_reply(text):
            calls: list[str] = []
            probe = await handle_postsale_turn(
                ScopedOrderSystem(arm, "postventa", calls),
                tenant_id=state.get("tenant_id") or cfg.nova_default_tenant_id,
                resource_id=state.get("resource_id", ""),
                message_id=_message_id(state),
                text=text,
                pending_action=None,
                has_pending_cart=bool(pending_cart),
                read_only=_is_read_only(state),
            )
            if probe.handled:
                facts = _facts_from_outcome(probe, pending_cart=pending_cart)
                return {
                    **_decide(
                        [{"specialist": "postventa", "flow": "done"}], "flow", "delivery_reply"
                    ),
                    "facts": facts.to_state(),
                    "arm_calls": calls,
                }

        # Elegir una de las opciones que acabamos de listar no necesita interpretación.
        if (
            (pending_cart or {}).get("disambiguation")
            and is_cart_reply(text, pending_cart or {})
            and _answers_us(state, text)
        ):
            return _decide([{"specialist": "ventas", "flow": "cart"}], "flow", "option_reply")

        # Contestar cómo lo recibe o confirmar tampoco necesita interpretación.
        lines_open = (pending_cart or {}).get("lineas")
        if lines_open and not (pending_cart or {}).get("disambiguation") and not pending_action:
            said = normalize(text).strip(" .!")
            chose = DELIVERY_ANSWER_RE.fullmatch(said)
            confirmed = said and YES_ANSWER_RE.fullmatch(said) and can_confirm(
                text, pending_cart, _last_reply(state)
            )
            if chose or confirmed:
                return _decide([{"specialist": "ventas", "flow": "cart"}], "flow", "pending_answer")

        if cfg.nova_model_brain:
            asked = asked_question(_last_reply(state))
            info = (
                await business_info(arm, state.get("tenant_id") or cfg.nova_default_tenant_id)
                if arm is not None
                else None
            )
            tenant = state.get("tenant_id") or cfg.nova_default_tenant_id
            fixed = (
                await fix_message(arm, tenant_id=tenant, text=text) if arm is not None else text
            )
            actions = await decide_turn(
                gateway,
                text=fixed,
                asked=asked,
                seen=bool(state.get("last_products")),
                situation=describe_situation(
                    cart=pending_cart,
                    last_products=list(state.get("last_products") or []),
                    saved_interest=list(state.get("saved_interest") or []),
                    history=_history(state),
                    asked=asked,
                    earlier=(
                        state.get("related_past")
                        if refers_back(state.get("user_input", ""))
                        else None
                    ),
                ),
                settings=cfg,
                rubro=info.rubro if info else "",
            )
            if actions is not None:
                # «ola tnes pinura» no es solo un saludo: nombra algo de la tienda.
                if fixed != text and all(a.accion == "saludo" for a in actions):
                    actions = [Action(accion="buscar", producto=fixed)]
                reason = ",".join(a.accion for a in actions)
                decided = _decide(
                    _plan_from_actions(
                        actions,
                        fixed,
                        list(state.get("last_products") or []),
                        state.get("last_focused_product_id"),
                    ),
                    "model",
                    reason,
                )
                decided["fixed_input"] = fixed
                return decided

        # Sin respuesta utilizable del modelo: se sigue con las reglas.
        if (
            pending_cart
            and not CANCEL_RE.search(normalize(text))
            and is_cart_reply(text, pending_cart)
            and _answers_us(state, text)
        ):
            return _decide([{"specialist": "ventas", "flow": "cart"}], "flow", "cart_reply")

        if state.get("last_products") and PICK_RE.match(normalize(text)):
            step = {"specialist": "ventas", "flow": "intents", "intents": [{"intent": "pedido"}]}
            return _decide([step], "flow", "product_pick")

        recent = _history(state)
        understood = await understand_turn(
            gateway,
            text=text,
            recent_messages=recent,
            pending_cart=pending_cart,
            pending_action=pending_action,
            customer_context=_customer_sheet(state, with_said=False),
            settings=cfg,
        )
        grouped: dict[SpecialistName, list[dict[str, Any]]] = {}
        for item in understood.intents:
            intent = owned_intent(item.intent, item.query or text)
            owned = item.model_copy(update={"intent": intent})
            grouped.setdefault(INTENT_SPECIALIST[intent], []).append(owned.model_dump())
        plan = [
            {"specialist": name, "flow": "intents", "intents": items}
            for name, items in grouped.items()
        ]
        if not plan:
            plan = [{"specialist": "atencion", "flow": "intents", "intents": []}]
        reason = ",".join(i.intent for i in understood.intents) or "sin_intencion"
        return _decide(plan, "model", reason)

    async def _product_in_photo(state: NovaState) -> str:
        """Qué cosa muestra la foto; vacío = se trata como comprobante y lo revisa una persona."""
        look = getattr(extractor, "product_in_photo", None)
        key = state.get("media_storage_key")
        text = normalize(state.get("user_input", ""))
        if look is None or media_storage is None or not key or PAYMENT_WORDS_RE.search(text):
            return ""
        try:
            return str(await look(media_storage.read_bytes(key)))
        except Exception as exc:  # sin visión se sigue como comprobante
            logger.warning("photo_classifier_failed", error=str(exc)[:120])
            return ""

    async def _plan_photo(state: NovaState, decide: Any) -> NovaState:
        """La foto se atiende y, si trae texto, también lo que pregunta."""
        objeto = await _product_in_photo(state)
        step: dict[str, Any] = (
            {"specialist": "atencion", "flow": "photo", "value": objeto}
            if objeto
            else {"specialist": "pagos", "flow": "receipt"}
        )
        reason = "product_photo" if objeto else "receipt_image"
        if not state.get("user_input", "").strip():
            return cast(NovaState, decide([step], "rule", reason))

        rest = await _supervise(cast(NovaState, {**state, "has_image": False}))
        if rest["route"] == "handoff" and not rest["plan"]:
            step["handoff"] = state.get("user_input", "")[:300]
        others: list[dict[str, Any]] = []
        for part in rest["plan"]:
            if part["flow"] == "rescue":
                continue
            if part["flow"] == "intents":
                intents = [
                    i
                    for i in part["intents"]
                    if i["intent"] not in {"ya_pague", "fuera_de_tema", "saludo"}
                    and not (
                        objeto
                        and i["intent"] in {"producto", "asesoria"}
                        and adds_nothing(str(i.get("query") or ""), objeto)
                    )
                ]
                if not intents:
                    continue
                part = {**part, "intents": intents}
            others.append(part)
        decided = cast(NovaState, decide([step, *others], "rule", reason))
        decided["fixed_input"] = rest.get("fixed_input", "")
        return decided

    def _plan_from_answer(answer: OpenAnswer) -> list[dict[str, Any]]:
        if answer.kind == "persona":
            return []
        if answer.kind in {"producto", "estado_pedido"}:
            intent: IntentKind = "producto" if answer.kind == "producto" else "estado_pedido"
            item = {"intent": intent, "query": answer.value}
            name = INTENT_SPECIALIST[intent]
            return [{"specialist": name, "flow": "intents", "intents": [item], "direct": True}]
        step = {"specialist": "atencion", "flow": answer.kind}
        return [{**step, "value": answer.value, "offset": answer.offset}]

    def _plan_from_actions(
        actions: list[Action], text: str, seen: list[dict[str, Any]], focus_id: str | None
    ) -> list[dict[str, Any]]:
        """Reparte las acciones entre especialistas; la compra va junta, a ventas."""
        plan: list[dict[str, Any]] = []
        cart_ops = [a.model_dump() for a in actions if a.accion in CART_ACTIONS]
        if cart_ops:
            plan.append({"specialist": "ventas", "flow": "actions", "actions": cart_ops})
        grouped: dict[SpecialistName, list[dict[str, Any]]] = {}
        for action in actions:
            if action.accion in CART_ACTIONS or action.accion == "resto":
                continue
            intent = ACTION_INTENT[action.accion]
            asked_here = product_clauses(text) if len(actions) > 1 else text
            query = action.producto or asked_here
            if intent in {"producto", "asesoria"}:
                focus = next((str(p["nombre"]) for p in seen if p.get("id") == focus_id), "")
                intent, query = product_question(intent, action.producto, asked_here, focus)
                if intent == "producto":
                    query = name_from_seen(query, seen)
            intent = owned_intent(cast(IntentKind, intent), query)
            item = {"intent": intent, "query": query}
            grouped.setdefault(INTENT_SPECIALIST[intent], []).append(item)
        plan += [
            {"specialist": name, "flow": "intents", "intents": items, "direct": True}
            for name, items in grouped.items()
        ]
        if any(a.accion == "resto" for a in actions):
            plan.append({"specialist": "atencion", "flow": "decir", "value": TOO_MANY_REPLY})
        return plan

    def _conversation(state: NovaState) -> list[dict[str, str]]:
        """Toda la conversación; sin las bandejas (pruebas), lo que guarda el grafo."""
        said = state.get("transcript") or state.get("messages") or []
        return [{"role": str(m["role"]), "content": str(m["content"])} for m in said]

    def _history(state: NovaState) -> list[str]:
        return recall(
            _conversation(state),
            state.get("user_input", ""),
            related=state.get("related_past"),
        )

    def _last_reply(state: NovaState) -> str:
        said = reversed(state.get("messages") or [])
        return next((str(m["content"]) for m in said if m["role"] != "user"), "")

    def _answers_us(state: NovaState, text: str) -> bool:
        """Un «sí», «ok» o «no» suelto solo vale si acabamos de preguntar por el pedido."""
        norm = normalize(text)
        bare_no = bool(re.match(r"^\s*(no|nop)[\s.!]*$", norm))
        if "confirm" in norm or not (CONFIRM_RE.match(norm) or bare_no):
            return True
        last = _last_reply(state)
        return any(
            w in normalize(last) for w in ("confirm", "recog", "delivery", "cual", "cambiar")
        )

    def _customer_sheet(state: NovaState, *, with_said: bool = True) -> str:
        """Todo lo que sabemos de este cliente, para que el modelo no lo pierda de vista."""
        parts: list[str] = []
        # Todo lo que ha contado (no solo los últimos turnos): «estoy arreglando la puerta».
        said = customer_said(_conversation(state))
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

    def select_specialist_node(state: NovaState) -> str:
        return f"specialist_{state.get('route', 'atencion')}"

    def _message_id(state: NovaState) -> str:
        return state.get("message_id") or (
            f"turn-{state.get('conversation_id')}-{state.get('turn_count', 0)}"
        )

    def _is_read_only(state: NovaState) -> bool:
        mode = parse_degradation_mode(state.get("degradation_mode"))
        return mode == DegradationMode.READ_ONLY

    _HUMAN_NOTIFY_FAILED_REPLY = (
        "Intenté avisar a una persona del equipo, pero el sistema no respondió en este momento. "
        "Dejé anotado tu pedido de ayuda para reintentarlo automáticamente; mientras tanto "
        "puedo seguir ayudándote por aquí. ¿Qué necesitas?"
    )

    async def _notify_arm_human(
        state: NovaState, summary: str, *, message_id: str | None = None
    ) -> bool:
        """Avisa al ARM (tarea `atencion_cliente`). Devuelve False si el aviso falló (§3.1)."""
        if arm is None or not state.get("resource_id"):
            return True
        try:
            await arm.request_human(
                tenant_id=state.get("tenant_id") or cfg.nova_default_tenant_id,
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

    async def _receipt_facts(state: NovaState, scoped: Any) -> TurnFacts:
        """Comprobante de pago: se guarda por validar; el agente nunca confirma un pago."""
        pending_cart = state.get("pending_cart")
        pending_action = state.get("pending_action")
        if _is_read_only(state):
            return TurnFacts(
                items=[
                    {
                        "tema": "comprobante",
                        "solo_lectura": True,
                        "nota": "En modo solo lectura no se pueden registrar comprobantes.",
                    }
                ],
                fallback_parts=[READ_ONLY_REPLY],
                pending_cart=pending_cart,
                pending_action=pending_action,
                action="read_only_blocked",
                read_only_blocked=True,
            )
        media_key = state.get("media_storage_key")
        image_bytes = b""
        if media_key and media_storage is not None:
            try:
                image_bytes = media_storage.read_bytes(media_key)
            except OSError as exc:
                logger.error("receipt_storage_read_failed", storage_key=media_key, error=str(exc))
        if not image_bytes:
            return TurnFacts(
                items=[{"tema": "comprobante", "error": "imagen_no_legible"}],
                fallback_parts=[
                    "No pude leer la imagen del comprobante. ¿Puedes reenviarla en JPG o PNG?"
                ],
                pending_cart=pending_cart,
                pending_action=pending_action,
                action="receipt_read_error",
            )
        datos_leidos = None
        if extractor is not None:
            try:
                datos_leidos = extracted_to_arm_datos(await extractor.extract(image_bytes))
            except Exception as exc:
                logger.warning("receipt_extractor_failed", error=str(exc))
        reg = await tool_registrar_comprobante(
            scoped,
            tenant_id=state.get("tenant_id") or cfg.nova_default_tenant_id,
            resource_id=state.get("resource_id", ""),
            image_bytes=image_bytes,
            kapso_message_id=_message_id(state),
            datos_leidos=datos_leidos,
        )
        return TurnFacts(
            items=[
                {
                    "tema": "comprobante",
                    "registrado": reg.ok,
                    "error": reg.error_code,
                    "respuesta_arm": reg.reply_text,
                    "regla": "nunca confirmar el pago; una persona lo validará",
                }
            ],
            fallback_parts=[reg.reply_text],
            authorized_amounts_bs=set(reg.authorized_amounts_bs),
            authorized_order_codes=set(reg.authorized_order_codes),
            required_tokens=set(reg.authorized_order_codes),
            required_any_groups=[
                {"comprobante", "validar", "persona", "revis", "pedido", "imagen"}
            ],
            pending_cart=pending_cart,
            pending_action=pending_action,
            action="receipt_registered" if reg.ok else f"receipt_error:{reg.error_code}",
        )

    async def _open_answer_facts(state: NovaState, scoped: Any, step: dict[str, Any]) -> TurnFacts:
        """Respuestas a algo que ofrecimos: siguiente página, otra cosa o volver a preguntar."""
        cart = state.get("pending_cart")
        amounts: set[float] = set()
        if step["flow"] == "mas":
            res = await tool_buscar_catalogo(
                scoped,
                tenant_id=state.get("tenant_id") or cfg.nova_default_tenant_id,
                offset=int(step["offset"]),
            )
            reply, action = res.reply_text, "arm_unavailable" if res.unavailable else "catalog"
            amounts = set(res.authorized_amounts_bs)
        elif step["flow"] == "elegir_otra_vez" and cart:
            out = disambiguation_reply(cart, cart["disambiguation"], prefix="¿Cuál de ellos?")
            reply, action, cart = out.reply_text, "disambiguate", out.pending_cart
            amounts = set(out.authorized_amounts_bs)
        else:
            reply, action = str(step.get("value") or ""), "ask_product"
        return TurnFacts(
            fallback_parts=[reply],
            pending_cart=cart,
            pending_action=state.get("pending_action"),
            action=action,
            verbatim=True,
            authorized_amounts_bs=amounts,
        )

    def _remember_products(
        state: NovaState, current: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        known = {p.get("id"): p for p in [*(state.get("seen_products") or []), *current]}
        return list(known.values())[-40:]

    def _only_reads(step: dict[str, Any]) -> bool:
        """Consultas que no tocan carrito ni pedidos: pueden trabajar a la vez."""
        return step["flow"] == "intents" and all(
            i.get("intent") in _READ_ONLY_INTENTS for i in step.get("intents") or []
        )

    async def _parallel_reads(state: NovaState, steps: list[dict[str, Any]]) -> NovaState:
        calls = list(state.get("arm_calls") or [])
        previous = state.get("facts")
        facts = TurnFacts.from_state(previous) if previous else None
        cart = facts.pending_cart if facts else state.get("pending_cart")

        async def _one(step: dict[str, Any]) -> TurnFacts:
            return await collect_turn_facts(
                ScopedOrderSystem(arm, step["specialist"], calls),
                understood=UnderstoodTurn.model_validate({"intents": step["intents"]}),
                pending_cart=cart,
                pending_action=state.get("pending_action"),
                read_only=_is_read_only(state),
                last_products=(facts.last_products if facts else None)
                or state.get("last_products"),
                saved_interest=state.get("saved_interest"),
                direct_search=bool(step.get("direct")),
                ancla=state.get("ancla"),
                last_focused_product_id=state.get("last_focused_product_id"),
                tenant_id=state.get("tenant_id") or cfg.nova_default_tenant_id,
                resource_id=state.get("resource_id", ""),
                message_id=_message_id(state),
                text=state.get("fixed_input") or state.get("user_input", ""),
            )

        for found in await asyncio.gather(*(_one(step) for step in steps)):
            facts = absorb_facts(facts, found)
        return {
            "plan": list(state.get("plan") or [])[len(steps) :],
            "facts": facts.to_state() if facts else None,
            "arm_calls": calls,
            "code_only": False,
            "specialists_used": [
                *(state.get("specialists_used") or []),
                *(step["specialist"] for step in steps),
            ],
        }

    async def _use_stated_delivery(state: NovaState, facts: TurnFacts) -> None:
        """No se pregunta «¿recojo o delivery?» a quien ya lo dijo."""
        cart = facts.pending_cart or {}
        if not cart.get("lineas") or cart.get("entrega") or cart.get("disambiguation"):
            return
        said = [m["content"] for m in _conversation(state) if m["role"] == "user"]
        chosen = stated_delivery([*said, state.get("user_input", "")])
        if chosen is None or arm is None:
            return
        quoted = await quote_cart(
            arm,
            state.get("tenant_id") or cfg.nova_default_tenant_id,
            {**cart, "entrega": chosen},
        )
        if not quoted.pending_cart or not quoted.reply_text:
            return
        asked = "¿Lo recoges en tienda o prefieres delivery?"
        facts.fallback_parts = [p for p in facts.fallback_parts if asked not in p]
        facts.exact_blocks = [p for p in facts.exact_blocks if asked not in p]
        facts.fallback_parts.append(quoted.reply_text)
        facts.pending_cart = quoted.pending_cart
        facts.action = quoted.action
        facts.authorized_amounts_bs |= set(quoted.authorized_amounts_bs)

    async def _specialist_work(state: NovaState, specialist: SpecialistName) -> NovaState:
        """Ejecuta el paso del especialista usando solo sus operaciones del ARM."""
        plan = list(state.get("plan") or [])
        step = plan.pop(0)
        calls = list(state.get("arm_calls") or [])
        scoped = ScopedOrderSystem(arm, specialist, calls)
        common: dict[str, Any] = {
            "tenant_id": state.get("tenant_id") or cfg.nova_default_tenant_id,
            "resource_id": state.get("resource_id", ""),
            "message_id": _message_id(state),
            "text": state.get("user_input", ""),
        }
        if step["flow"] in {"actions", "intents"} and state.get("fixed_input"):
            common["text"] = state["fixed_input"]
        previous = state.get("facts")
        facts = TurnFacts.from_state(previous) if previous else None
        pending_cart = state.get("pending_cart")
        pending_action = state.get("pending_action")

        if step["flow"] == "receipt":
            facts = await _receipt_facts(state, scoped)
            if note := step.get("handoff"):
                facts.escalate_summary = f"El cliente envió una foto y pidió ayuda: «{note}»"
        elif step["flow"] == "photo":
            facts = await photo_facts(
                scoped,
                tenant_id=common["tenant_id"],
                objeto=str(step["value"]),
                pending_cart=pending_cart,
            )
            if note := step.get("handoff"):
                facts.escalate_summary = f"El cliente envió una foto y pidió ayuda: «{note}»"
        elif step["flow"] == "rescue":
            rescue_kind = str(step.get("rescue_kind") or "gibberish")
            ancla_actual = state.get("ancla")
            cats = (
                await list_catalog_categories(scoped, tenant_id=common["tenant_id"])
                if not ancla_actual
                else []
            )
            next_trop = int(state.get("tropiezos") or 0) + 1
            reply = rescue_reply(
                next_trop,
                ancla_actual,
                categories=cats,
                insult=(rescue_kind == "insult"),
                uncertain=(rescue_kind == "uncertain"),
            )
            facts = TurnFacts(
                items=[{"tema": f"rescue:{rescue_kind}", "tropiezo": next_trop}],
                fallback_parts=[reply],
                pending_cart=pending_cart,
                pending_action=pending_action,
                action=f"rescue:{rescue_kind}",
                verbatim=True,
            )
        elif step["flow"] == "topic":
            outcome = await topic_outcome(
                scoped,
                tenant_id=common["tenant_id"],
                notice=dict(state.get("topic_notice") or {}),
                cart=pending_cart,
            )
            outcome.pending_action = pending_action
            facts = _facts_from_outcome(outcome, pending_cart=outcome.pending_cart)
            facts.verbatim = True
        elif step["flow"] == "revision" and pending_cart:
            outcome = await replace_line(
                scoped,
                tenant_id=common["tenant_id"],
                cart=pending_cart,
                line_id=str(step["out"]),
                product=dict(step["into"]),
            )
            outcome.pending_action = pending_action
            facts = _facts_from_outcome(outcome, pending_cart=outcome.pending_cart)
        elif step["flow"] in {"decir", "mas", "elegir_otra_vez"}:
            facts = merge_facts(facts, await _open_answer_facts(state, scoped, step))
        elif step["flow"] == "pending_action":
            outcome = await handle_postsale_turn(
                scoped,
                pending_action=pending_action,
                has_pending_cart=bool(pending_cart),
                read_only=_is_read_only(state),
                **common,
            )
            if outcome.handled:
                facts = _facts_from_outcome(outcome, pending_cart=pending_cart)
        elif step["flow"] == "cart":
            outcome = await handle_commerce_turn(
                scoped, pending_cart=pending_cart, read_only=_is_read_only(state), **common
            )
            outcome.pending_action = pending_action
            if outcome.handled:
                facts = _facts_from_outcome(outcome, pending_cart=outcome.pending_cart)

        if step["flow"] == "actions":
            actions = [Action.model_validate(a) for a in step["actions"]]
            outcome = await run_cart_actions(
                scoped,
                actions,
                cart=pending_cart,
                last_products=(facts.last_products if facts else None)
                or list(state.get("last_products") or []),
                saved_interest=list(state.get("saved_interest") or []),
                last_reply=_last_reply(state),
                read_only=_is_read_only(state),
                last_focused_id=state.get("last_focused_product_id"),
                **common,
            )
            if outcome.handled:
                outcome.pending_action = pending_action
                facts = merge_facts(
                    facts, _facts_from_outcome(outcome, pending_cart=outcome.pending_cart)
                )
                pending_cart = outcome.pending_cart
            elif not plan or facts is None:
                # La acción no se podía aplicar: se conversa, sin tocar el carrito.
                step = {"flow": "intents", "intents": [{"intent": "fuera_de_tema"}]}

        if step["flow"] == "intents" or (facts is None and step["flow"] != "actions"):
            understood = UnderstoodTurn.model_validate({"intents": step.get("intents") or []})
            if not understood.intents:
                understood = UnderstoodTurn(intents=[IntentItem(intent="fuera_de_tema")])
            facts = await collect_turn_facts(
                scoped,
                understood=understood,
                pending_cart=pending_cart,
                pending_action=pending_action,
                read_only=_is_read_only(state),
                facts=facts,
                last_products=(facts.last_products if facts else None)
                or state.get("last_products"),
                saved_interest=state.get("saved_interest"),
                direct_search=bool(step.get("direct")),
                ancla=state.get("ancla"),
                last_focused_product_id=state.get("last_focused_product_id"),
                **common,
            )

        if facts and facts.action == "cart_started":
            await _use_stated_delivery(state, facts)

        return {
            "plan": plan,
            "facts": facts.to_state() if facts else None,
            "arm_calls": calls,
            "code_only": step["flow"]
            in {"cart", "pending_action", "done", "actions", "rescue", "mas", "decir", "photo"}
            | {"elegir_otra_vez"},
            "specialists_used": [*(state.get("specialists_used") or []), specialist],
        }

    def after_specialist(state: NovaState) -> str:
        if state.get("facts") is None:
            return "finalize"
        plan = state.get("plan") or []
        return f"specialist_{plan[0]['specialist']}" if plan else "writer"

    async def _strays(state: NovaState, facts: TurnFacts, written: str) -> bool:
        """¿El texto del modelo se sale de la conversación o contradice los datos?"""
        if denies_what_it_shows(written, has_products=bool(facts.last_products)):
            logger.warning("model_text_contradicts_facts", preview=written[:80])
            return True
        if arm is None:
            return False
        try:
            products = await arm.search_catalog(
                tenant_id=state.get("tenant_id") or cfg.nova_default_tenant_id, query=None
            )
        except Exception:  # sin catálogo no se puede comparar
            return False
        context = " ".join(
            [
                *(m["content"] for m in _conversation(state)),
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

    async def writer_node(state: NovaState) -> NovaState:
        """El modelo redacta con los hechos de los especialistas y el código verifica."""
        facts = TurnFacts.from_state(state.get("facts") or {})
        arm_calls = list(state.get("arm_calls") or [])
        pending_human = state.get("pending_human_request")
        escalated_ok = False
        human_notify_failed = False
        if facts.escalate_summary:
            escalated_ok = await _notify_arm_human(state, facts.escalate_summary)
            if escalated_ok:
                arm_calls.append("escalar_a_humano")
                pending_human = None
            else:
                human_notify_failed = True
                pending_human = {
                    "summary": facts.escalate_summary[:600],
                    "message_id": _message_id(state),
                }
        user_text = state.get("user_input", "")
        if human_notify_failed:
            reply_text, model_used, used_fallback = (
                _HUMAN_NOTIFY_FAILED_REPLY,
                "code:human_notify_failed",
                True,
            )
        elif (state.get("code_only") or facts.verbatim) and not facts.read_only_blocked:
            # Preguntas y cifras de un flujo: el texto es del código y qwen3 solo pone delante una
            # frase natural, que se descarta si afirma algo.
            reply_text, model_used, used_fallback = facts.fallback_text(), "code:flow", False
            # Al pausar o retomar el texto ya se entiende solo.
            if facts.action in _INTRO_ACTIONS and not state.get("topic_notice"):
                intro, intro_model = await write_intro(
                    gateway,
                    user_text=user_text,
                    block=reply_text,
                    history=_history(state),
                    settings=cfg,
                )
                intro = practical_intro(intro)
                if intro and not await _strays(state, facts, intro):
                    reply_text, model_used = f"{intro}\n\n{reply_text}", intro_model
        else:
            reply_text, model_used, used_fallback = await draft_and_verify_reply(
                gateway,
                user_text=user_text or "(imagen de comprobante)",
                facts=facts,
                settings=cfg,
                history=_history(state),
                customer_sheet=_customer_sheet(state),
            )
            if not used_fallback and await _strays(state, facts, reply_text):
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
        prev_reply = _last_reply(state)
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
            "seen_products": _remember_products(state, current_products),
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

    def _make_specialist_node(specialist: SpecialistName) -> Any:
        async def _node(state: NovaState) -> NovaState:
            if plan := state.get("plan"):
                reads = list(takewhile(_only_reads, plan))
                if len(reads) > 1:
                    return await _parallel_reads(state, reads)
                return await _specialist_work(state, specialist)

            fingerprint = get_prompt_fingerprint(specialist)
            mode = parse_degradation_mode(state.get("degradation_mode"))

            # Escalamiento directo a humano sin gastar tokens del LLM
            if specialist == "handoff":
                summary = f"El cliente pidió atención humana: «{state.get('user_input', '')[:300]}»"
                notified = await _notify_arm_human(state, summary)
                if not notified:
                    return {
                        "prompt_fingerprint": fingerprint,
                        "model_used": "code:human_notify_failed",
                        "used_fallback": True,
                        "handoff_requested": False,
                        "pending_human_request": {
                            "summary": summary[:600],
                            "message_id": _message_id(state),
                        },
                        "arm_calls": [],
                        "reply_text": _HUMAN_NOTIFY_FAILED_REPLY,
                    }
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "deterministic:handoff",
                    "used_fallback": False,
                    "handoff_requested": True,
                    "pending_human_request": None,
                    "arm_calls": ["escalar_a_humano"] if _uses_arm(state) else [],
                    "reply_text": (
                        "Entendido, te conecto de inmediato con una persona de nuestro equipo. "
                        "A partir de aquí ella continuará tu atención."
                    ),
                }

            # Modo READ_ONLY: bloquear flujos de escritura (ventas, pagos, postventa)
            if mode == DegradationMode.READ_ONLY and specialist in ("ventas", "pagos", "postventa"):
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "degraded:read_only",
                    "used_fallback": True,
                    "handoff_requested": True,
                    "reply_text": (
                        "En este momento solo puedo responder consultas informativas. "
                        "Te conecto con una persona de nuestro equipo para continuar con tu "
                        "solicitud."
                    ),
                }

            # Con ARM conectado pero sin identidad del cliente no se puede consultar nada: no se
            # responde con modelo libre ni con el RAG local (Tarea 1).
            if arm is not None:
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "code:fallback",
                    "used_fallback": False,
                    "handoff_requested": False,
                    "reply_text": FALLBACK_UNRECOGNIZED_REPLY,
                }

            # Especialista de atención con RAG autocrítico si está habilitado (Fase 3, sin ARM)
            if specialist == "atencion" and rag_service is not None:
                user_query = state.get("user_input", "").strip()
                tenant_id = state.get("tenant_id") or cfg.nova_default_tenant_id
                async with get_db_connection(cfg, register_pgvector=True) as rag_conn:
                    rag_res = await rag_service.answer(
                        rag_conn,
                        tenant_id=tenant_id,
                        query=user_query,
                        scope="politica",
                    )
                    await rag_conn.commit()
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": (
                        "rag:cache"
                        if rag_res.from_cache
                        else "rag:abstained"
                        if rag_res.abstained
                        else f"rag:{cfg.ollama_chat_model}"
                    ),
                    "used_fallback": rag_res.abstained,
                    "handoff_requested": False,
                    "reply_text": rag_res.answer,
                }

            system_prompt = build_system_prompt(specialist)
            history = list(state.get("messages") or [])[-MAX_HISTORY_MESSAGES:]
            chat_messages: list[ChatMessage] = [ChatMessage(role="system", content=system_prompt)]
            for item in history:
                chat_messages.append(ChatMessage(role=item["role"], content=item["content"]))
            chat_messages.append(
                ChatMessage(role="user", content=state.get("user_input", "") or "(mensaje vacío)")
            )

            # RF-08: modelo pequeño para consultas simples, modelo principal para flujos complejos
            chosen_model = (
                cfg.ollama_router_model
                if state.get("model_tier") == "small"
                else cfg.ollama_chat_model
            )

            try:
                resp = await gateway.chat(
                    chat_messages,
                    model=chosen_model,
                    temperature=0.2,
                    allow_fallback=True,
                )
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": resp.model_used,
                    "used_fallback": resp.used_fallback,
                    "handoff_requested": False,
                    "reply_text": resp.content,
                }
            except ModelUnavailableError as exc:
                logger.error(
                    "specialist_degraded_to_no_llm",
                    specialist=specialist,
                    error=str(exc),
                )
                fallback = build_degraded_reply(DegradationMode.NO_LLM)
                assert fallback is not None
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "degraded:no_llm",
                    "used_fallback": True,
                    "handoff_requested": False,
                    "reply_text": fallback.text,
                }

        return _node

    async def finalize_node(state: NovaState) -> NovaState:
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
        earlier = _conversation(state)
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

    builder: StateGraph[NovaState] = StateGraph(NovaState)
    builder.add_node("degradation_gate", degradation_gate)
    builder.add_node("router", router_node)
    builder.add_node("specialist_atencion", _make_specialist_node("atencion"))
    builder.add_node("specialist_ventas", _make_specialist_node("ventas"))
    builder.add_node("specialist_pagos", _make_specialist_node("pagos"))
    builder.add_node("specialist_postventa", _make_specialist_node("postventa"))
    builder.add_node("specialist_handoff", _make_specialist_node("handoff"))
    builder.add_node("writer", writer_node)
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "degradation_gate")
    builder.add_conditional_edges(
        "degradation_gate",
        route_after_gate,
        {"router": "router", "finalize": "finalize"},
    )
    specialist_nodes: dict[Hashable, str] = {
        f"specialist_{name}": f"specialist_{name}" for name in SPECIALISTS
    }
    builder.add_conditional_edges("router", select_specialist_node, specialist_nodes)
    # Un mensaje con varias preguntas pasa por varios especialistas antes de redactar.
    for name in SPECIALISTS:
        builder.add_conditional_edges(
            f"specialist_{name}",
            after_specialist,
            {**specialist_nodes, "writer": "writer", "finalize": "finalize"},
        )
    builder.add_edge("writer", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)


@asynccontextmanager
async def open_postgres_graph(
    *,
    gateway: ModelGateway | None = None,
    settings: Settings | None = None,
    enable_rag: bool = False,
    arm: OrderSystem | None = None,
    storage: StorageBackend | None = None,
    receipt_extractor: ReceiptExtractor | None = None,
) -> AsyncIterator[CompiledStateGraph[Any, Any, Any, Any]]:
    """Abre el checkpointer persistente en PostgreSQL y devuelve el grafo compilado."""
    cfg = settings or get_settings()
    model_gw = gateway or get_model_gateway(cfg)
    rag_svc = SelfCorrectiveRagService(gateway=model_gw, settings=cfg) if enable_rag else None
    async with AsyncPostgresSaver.from_conn_string(cfg.database_url) as checkpointer:
        await checkpointer.setup()
        yield build_nova_graph(
            gateway=model_gw,
            settings=cfg,
            checkpointer=checkpointer,
            rag_service=rag_svc,
            arm=arm,
            storage=storage,
            receipt_extractor=receipt_extractor,
        )


async def run_agent_turn(
    graph: CompiledStateGraph[Any, Any, Any, Any],
    *,
    tenant_id: str,
    conversation_id: int | str,
    customer_id: int | str,
    user_input: str,
    button_reply_id: str | None = None,
    has_image: bool = False,
    media_storage_key: str | None = None,
    degradation_mode: str | None = None,
    resource_id: str | None = None,
    message_id: str | None = None,
    customer_context: str = "",
    transcript: list[dict[str, str]] | None = None,
    related_past: list[str] | None = None,
    topic_state: dict[str, Any] | None = None,
    topic_notice: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ejecuta un turno del agente asociado a un thread_id persistente."""
    thread_id = make_thread_id(tenant_id, conversation_id)
    turn_input: NovaState = {
        "schema_version": STATE_SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "conversation_id": str(conversation_id),
        "customer_id": str(customer_id),
        "user_input": user_input,
        "button_reply_id": button_reply_id,
        "has_image": has_image,
        "media_storage_key": media_storage_key,
        # Cada turno parte sin evidencia de cifras ni QR del turno anterior.
        "commerce_action": "",
        "authorized_amounts_bs": [],
        "authorized_order_codes": [],
        "preserve_pii_tokens": [],
        "outbound_image": None,
        "plan": [],
        "facts": None,
        "specialists_used": [],
        "customer_context": customer_context,
        "transcript": transcript or [],
        "related_past": related_past or [],
        "memory_note": {},
        "arm_calls": [],
        "code_only": False,
        "topic_notice": topic_notice,
    }
    if topic_state is not None:
        # La memoria del tema manda sobre lo que el grafo recuerde por su cuenta.
        turn_input.update(cast(NovaState, topic_state))
    if resource_id:
        turn_input["resource_id"] = resource_id
    if message_id:
        turn_input["message_id"] = message_id
    if degradation_mode is not None:
        turn_input["degradation_mode"] = degradation_mode

    result = await graph.ainvoke(
        turn_input,
        config={"configurable": {"thread_id": thread_id}},
    )
    return dict(result)
