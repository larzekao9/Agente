"""Ejecutan el plan contra el ARM."""

import asyncio
from typing import Any

import structlog

from nova.context.prompts import (
    SpecialistName,
    build_system_prompt,
    get_prompt_fingerprint,
)
from nova.execution.arm_tools import tool_buscar_catalogo, tool_registrar_comprobante
from nova.execution.attention_flow import FALLBACK_UNRECOGNIZED_REPLY
from nova.execution.brain import (
    Action,
    run_cart_actions,
)
from nova.execution.categories import category_menu
from nova.execution.choices import HOW_MANY
from nova.execution.commerce_flow import (
    disambiguation_reply,
    handle_commerce_turn,
    list_catalog_categories,
    quote_cart,
    replace_line,
    stated_delivery,
)
from nova.execution.compare import customer_budget
from nova.execution.nlu_nlg import (
    IntentItem,
    TurnFacts,
    UnderstoodTurn,
    collect_turn_facts,
)
from nova.execution.photo import (
    absorb_facts,
    merge_facts,
    photo_facts,
)
from nova.execution.postsale_flow import (
    READ_ONLY_REPLY,
    handle_postsale_turn,
)
from nova.execution.receipt_extractor import (
    extracted_to_arm_datos,
)
from nova.execution.rescate import (
    rescue_reply,
)
from nova.execution.scoped_arm import ScopedOrderSystem
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import (
    ChatMessage,
    ModelUnavailableError,
)
from nova.memory.replies import topic_outcome
from nova.ops.degradation import (
    DegradationMode,
    build_degraded_reply,
    parse_degradation_mode,
)
from nova.ops.turn_stats import step as timed
from nova.orchestration.intents import (
    _HUMAN_NOTIFY_FAILED_REPLY,
    _READ_ONLY_INTENTS,
    MAX_HISTORY_MESSAGES,
    _facts_from_outcome,
)
from nova.orchestration.nodes.base import NodeBase
from nova.orchestration.state import (
    NovaState,
)

logger = structlog.get_logger(__name__)


# Respuestas a algo que ofrecimos.
OPEN_FLOWS = {"decir", "mas", "elegir_otra_vez", "categorias", "categoria", "detalle"}


class SpecialistNodes(NodeBase):
    """Ejecutan el plan contra el ARM."""

    async def _receipt_facts(self, state: NovaState, scoped: Any) -> TurnFacts:
        """Comprobante de pago: se guarda por validar; el agente nunca confirma un pago."""
        pending_cart = state.get("pending_cart")
        pending_action = state.get("pending_action")
        if self._is_read_only(state):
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
        if media_key and self.media_storage is not None:
            try:
                image_bytes = self.media_storage.read_bytes(media_key)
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
        if self.extractor is not None:
            try:
                datos_leidos = extracted_to_arm_datos(await self.extractor.extract(image_bytes))
            except Exception as exc:
                logger.warning("receipt_extractor_failed", error=str(exc))
        reg = await tool_registrar_comprobante(
            scoped,
            tenant_id=state.get("tenant_id") or self.cfg.nova_default_tenant_id,
            resource_id=state.get("resource_id", ""),
            image_bytes=image_bytes,
            kapso_message_id=self._message_id(state),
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

    async def _open_answer_facts(
        self, state: NovaState, scoped: Any, step: dict[str, Any]
    ) -> TurnFacts:
        """Respuestas a algo que ofrecimos: siguiente página, otra cosa o volver a preguntar."""
        cart = state.get("pending_cart")
        amounts: set[float] = set()
        if step["flow"] == "mas":
            res = await tool_buscar_catalogo(
                scoped,
                tenant_id=state.get("tenant_id") or self.cfg.nova_default_tenant_id,
                offset=int(step["offset"]),
            )
            reply, action = res.reply_text, "arm_unavailable" if res.unavailable else "catalog"
            amounts = set(res.authorized_amounts_bs)
        elif step["flow"] == "categorias":
            tenant = state.get("tenant_id") or self.cfg.nova_default_tenant_id
            categories = await list_catalog_categories(scoped, tenant_id=tenant)
            reply = category_menu(categories) if categories else "¿Qué producto buscas?"
            action = "categories"
        elif step["flow"] == "detalle":
            tenant = state.get("tenant_id") or self.cfg.nova_default_tenant_id
            blocks: list[str] = []
            seen: list[dict[str, Any]] = []
            for name in str(step["value"]).splitlines():
                res = await tool_buscar_catalogo(scoped, tenant_id=tenant, query=name)
                blocks.append(res.reply_text)
                seen.extend(res.data.get("productos", []))
                amounts |= set(res.authorized_amounts_bs)
            reply = "\n".join([blocks[0], *(b.split("\n", 1)[-1] for b in blocks[1:])])
            if len(seen) == 1:
                reply = f"{reply}\n{HOW_MANY}"
            action = "catalog"
        elif step["flow"] == "categoria":
            res = await tool_buscar_catalogo(
                scoped,
                tenant_id=state.get("tenant_id") or self.cfg.nova_default_tenant_id,
                category=str(step["value"]),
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
            last_products=seen if step["flow"] == "detalle" else [],
            fallback_parts=[reply],
            pending_cart=cart,
            pending_action=state.get("pending_action"),
            action=action,
            verbatim=True,
            authorized_amounts_bs=amounts,
        )

    def _stated_budget(self, state: NovaState) -> float | None:
        """El tope de precio que dijo el cliente, en este mensaje o antes."""
        said = [str(m["content"]) for m in state.get("messages") or [] if m["role"] == "user"]
        return customer_budget([*said, state.get("user_input", "")])

    def _only_reads(self, step: dict[str, Any]) -> bool:
        """Consultas que no tocan carrito ni pedidos: pueden trabajar a la vez."""
        return step["flow"] == "intents" and all(
            i.get("intent") in _READ_ONLY_INTENTS for i in step.get("intents") or []
        )

    async def _parallel_reads(self, state: NovaState, steps: list[dict[str, Any]]) -> NovaState:
        calls = list(state.get("arm_calls") or [])
        previous = state.get("facts")
        facts = TurnFacts.from_state(previous) if previous else None
        cart = facts.pending_cart if facts else state.get("pending_cart")

        async def _one(step: dict[str, Any]) -> TurnFacts:
            with timed("etapa", step["specialist"]):
                return await _collect(step)

        async def _collect(step: dict[str, Any]) -> TurnFacts:
            return await collect_turn_facts(
                ScopedOrderSystem(self.arm, step["specialist"], calls),
                understood=UnderstoodTurn.model_validate({"intents": step["intents"]}),
                pending_cart=cart,
                pending_action=state.get("pending_action"),
                read_only=self._is_read_only(state),
                last_products=(facts.last_products if facts else None)
                or state.get("last_products"),
                saved_interest=state.get("saved_interest"),
                direct_search=bool(step.get("direct")),
                ancla=state.get("ancla"),
                last_focused_product_id=state.get("last_focused_product_id"),
                tenant_id=state.get("tenant_id") or self.cfg.nova_default_tenant_id,
                resource_id=state.get("resource_id", ""),
                message_id=self._message_id(state),
                text=state.get("fixed_input") or state.get("user_input", ""),
                last_reply=self._last_reply(state),
                budget=self._stated_budget(state),
                budget_plan=state.get("budget_plan"),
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

    async def _use_stated_delivery(self, state: NovaState, facts: TurnFacts) -> None:
        """No se pregunta «¿recojo o delivery?» a quien ya lo dijo."""
        cart = facts.pending_cart or {}
        if not cart.get("lineas") or cart.get("entrega") or cart.get("disambiguation"):
            return
        said = [m["content"] for m in self._conversation(state) if m["role"] == "user"]
        chosen = stated_delivery([*said, state.get("user_input", "")])
        if chosen is None or self.arm is None:
            return
        quoted = await quote_cart(
            self.arm,
            state.get("tenant_id") or self.cfg.nova_default_tenant_id,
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

    async def _specialist_work(self, state: NovaState, specialist: SpecialistName) -> NovaState:
        """Ejecuta el paso del especialista usando solo sus operaciones del ARM."""
        plan = list(state.get("plan") or [])
        step = plan.pop(0)
        calls = list(state.get("arm_calls") or [])
        scoped = ScopedOrderSystem(self.arm, specialist, calls)
        common: dict[str, Any] = {
            "tenant_id": state.get("tenant_id") or self.cfg.nova_default_tenant_id,
            "resource_id": state.get("resource_id", ""),
            "message_id": self._message_id(state),
            "text": state.get("user_input", ""),
        }
        if step["flow"] in {"actions", "intents"} and state.get("fixed_input"):
            common["text"] = state["fixed_input"]
        previous = state.get("facts")
        facts = TurnFacts.from_state(previous) if previous else None
        pending_cart = state.get("pending_cart")
        pending_action = state.get("pending_action")

        if step["flow"] == "receipt":
            facts = await self._receipt_facts(state, scoped)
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
        elif step["flow"] in OPEN_FLOWS:
            facts = merge_facts(facts, await self._open_answer_facts(state, scoped, step))
        elif step["flow"] == "pending_action":
            outcome = await handle_postsale_turn(
                scoped,
                pending_action=pending_action,
                has_pending_cart=bool(pending_cart),
                read_only=self._is_read_only(state),
                **common,
            )
            if outcome.handled:
                facts = _facts_from_outcome(outcome, pending_cart=pending_cart)
        elif step["flow"] == "cart":
            outcome = await handle_commerce_turn(
                scoped, pending_cart=pending_cart, read_only=self._is_read_only(state), **common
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
                last_reply=self._last_reply(state),
                read_only=self._is_read_only(state),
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
                read_only=self._is_read_only(state),
                facts=facts,
                last_products=(facts.last_products if facts else None)
                or state.get("last_products"),
                saved_interest=state.get("saved_interest"),
                direct_search=bool(step.get("direct")),
                ancla=state.get("ancla"),
                last_focused_product_id=state.get("last_focused_product_id"),
                last_reply=self._last_reply(state),
                budget=self._stated_budget(state),
                budget_plan=state.get("budget_plan"),
                **common,
            )

        if facts and facts.action == "cart_started":
            await self._use_stated_delivery(state, facts)

        return {
            "plan": plan,
            "facts": facts.to_state() if facts else None,
            "arm_calls": calls,
            "code_only": step["flow"]
            in {"cart", "pending_action", "done", "actions", "rescue", "mas", "decir", "photo"}
            | {"elegir_otra_vez", "categorias", "categoria", "detalle"},
            "specialists_used": [*(state.get("specialists_used") or []), specialist],
        }

    def after_specialist(self, state: NovaState) -> str:
        if state.get("facts") is None:
            return "finalize"
        plan = state.get("plan") or []
        return f"specialist_{plan[0]['specialist']}" if plan else "writer"

    async def _planned_step(self, state: NovaState, specialist: SpecialistName) -> NovaState:
        with timed("etapa", specialist):
            return await self._specialist_work(state, specialist)

    async def _without_plan(self, state: NovaState, specialist: SpecialistName) -> NovaState:
        fingerprint = get_prompt_fingerprint(specialist)
        mode = parse_degradation_mode(state.get("degradation_mode"))

        # Escalamiento directo a humano sin gastar tokens del LLM
        if specialist == "handoff":
            summary = f"El cliente pidió atención humana: «{state.get('user_input', '')[:300]}»"
            status = await self._notify_human(state, summary)
            if status == "not_configured":
                # Sin destino: no se promete conexión ni se calla a Nova (Agente #10, decisión 1).
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "code:human_not_configured",
                    "used_fallback": False,
                    "handoff_requested": False,
                    "human_request_status": status,
                    "pending_human_request": None,
                    "arm_calls": [],
                    "reply_text": self._human_unavailable_reply(),
                }
            if status == "failed":
                return {
                    "prompt_fingerprint": fingerprint,
                    "model_used": "code:human_notify_failed",
                    "used_fallback": True,
                    "handoff_requested": False,
                    "human_request_status": status,
                    "pending_human_request": {
                        "summary": summary[:600],
                        "message_id": self._message_id(state),
                    },
                    "arm_calls": [],
                    "reply_text": _HUMAN_NOTIFY_FAILED_REPLY,
                }
            return {
                "prompt_fingerprint": fingerprint,
                "model_used": "deterministic:handoff",
                "used_fallback": False,
                "handoff_requested": True,
                "human_request_status": status,
                "pending_human_request": None,
                "arm_calls": ["escalar_a_humano"],
                "reply_text": (
                    "Entendido, te paso con una persona de nuestro equipo. "
                    "A partir de aquí ella continuará tu atención."
                ),
            }

        # Modo READ_ONLY: bloquear flujos de escritura (ventas, pagos, postventa)
        if mode == DegradationMode.READ_ONLY and specialist in ("ventas", "pagos", "postventa"):
            # Solo se promete una persona si el aviso llegó de verdad (Agente #10).
            status = await self._notify_human(
                state,
                "Modo solo lectura: el cliente necesita una persona para "
                f"«{state.get('user_input', '')[:300]}»",
            )
            if status == "delivered":
                tail = " Te paso con una persona de nuestro equipo para continuar con tu solicitud."
            else:
                tail = " Por ahora no puedo registrar operaciones; intenta de nuevo más tarde."
            return {
                "prompt_fingerprint": fingerprint,
                "model_used": "degraded:read_only",
                "used_fallback": True,
                "handoff_requested": status == "delivered",
                "human_request_status": status,
                "reply_text": "En este momento solo puedo responder consultas informativas." + tail,
            }

        # Con ARM conectado pero sin identidad del cliente no se puede consultar nada: no se
        # responde con modelo libre ni con el RAG local (Tarea 1).
        if self.arm is not None:
            return {
                "prompt_fingerprint": fingerprint,
                "model_used": "code:fallback",
                "used_fallback": False,
                "handoff_requested": False,
                "reply_text": FALLBACK_UNRECOGNIZED_REPLY,
            }

        # Especialista de atención con RAG autocrítico si está habilitado (Fase 3, sin ARM)
        if specialist == "atencion" and self.rag_service is not None:
            user_query = state.get("user_input", "").strip()
            tenant_id = state.get("tenant_id") or self.cfg.nova_default_tenant_id
            async with get_db_connection(self.cfg, register_pgvector=True) as rag_conn:
                rag_res = await self.rag_service.answer(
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
                    else f"rag:{self.cfg.ollama_chat_model}"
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
            self.cfg.ollama_router_model
            if state.get("model_tier") == "small"
            else self.cfg.ollama_chat_model
        )

        try:
            resp = await self.gateway.chat(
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
