"""Decide qué especialistas trabajan y con qué datos."""

import re
from typing import Any, cast

import structlog

from nova.context.prompts import (
    SpecialistName,
)
from nova.context.transcript import refers_back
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
)
from nova.execution.business import business_info
from nova.execution.categories import asks_categories, chosen_category
from nova.execution.choices import HOW_MANY, PICK_ID, added_quantity
from nova.execution.commerce_flow import (
    DELIVERY_ANSWER_RE,
    NOT_CREATED_YET,
    ORDER_CODE_RE,
    PICK_RE,
    YES_ANSWER_RE,
    claims_payment,
    is_cart_reply,
    normalize,
)
from nova.execution.compare import asks_why, is_comparison
from nova.execution.nlu_nlg import (
    IntentKind,
    is_delivery_or_shipping_reply,
    understand_turn,
)
from nova.execution.photo import (
    PAYMENT_WORDS_RE,
    adds_nothing,
)
from nova.execution.postsale_flow import (
    CANCEL_RE,
    handle_postsale_turn,
)
from nova.execution.postsale_flow import CANCEL_RE as ORDER_CANCEL_RE
from nova.execution.pregunta_abierta import (
    OpenAnswer,
    product_question,
    resolve_open_question,
)
from nova.execution.rescate import (
    is_gibberish,
    is_insult,
    is_uncertain_or_abort,
    resolve_product_reference,
)
from nova.execution.scoped_arm import ScopedOrderSystem
from nova.execution.spelling import fix_message
from nova.memory.revision import find_revision
from nova.ops.turn_stats import step
from nova.orchestration.intents import (
    INTENT_SPECIALIST,
    _facts_from_outcome,
    owned_intent,
)
from nova.orchestration.nodes.base import NodeBase
from nova.orchestration.router import classify_by_rules
from nova.orchestration.state import (
    NovaState,
)

logger = structlog.get_logger(__name__)


ORDER_STATUS_ONLY_RE = re.compile(
    r"\b(en que quedo|como va|como esta|que paso con|estado de|donde esta|donde va)\b"
    r".{0,10}\bmi (pedido|orden|compra|paquete)\b"
)

# Tope de pasos por turno: un plan más largo es un error del modelo.
MAX_PLAN_STEPS = 6


# Agente #11: seguimientos que el modelo pequeño lee mal y que el código reconoce sin duda.
REMAINDER_QUESTION_RE = re.compile(
    r"\b(cuanto|que)\b.*\b(sobra\w*|quedari\w*|queda|restante|vuelto)\b"
)
WHOLESALE_FOLLOW_UP_RE = re.compile(
    r"^\W*(?:y\s+)?(?:si\s+)?(?:fueran|fuesen|son|compro|llevo|pido|con)\s+(\d{1,4})\b"
)
WHOLESALE_REPLY_MARK = "precio mayorista desde"

FAREWELL_RE = re.compile(r"^\W*(?:no\s+)?nada(?:\s+mas)?(?:\s+(?:gracias|por ahora))?\W*$")
FAREWELL_REPLY = "Está bien. Aquí estoy cuando necesites algo."


class SupervisorNodes(NodeBase):
    """Decide qué especialistas trabajan y con qué datos."""

    async def router_node(self, state: NovaState) -> NovaState:
        with step("etapa", "supervisor"):
            return await self._router(state)

    async def _router(self, state: NovaState) -> NovaState:
        if self._uses_arm(state):
            return await self._supervise(state)
        decision = await self.router.route(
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

    async def _supervise(self, state: NovaState) -> NovaState:
        """El modelo lee el mensaje y decide qué especialistas trabajan y con qué datos.

        Solo se saltan el modelo los casos inequívocos: petición explícita de persona, imagen de
        comprobante y la respuesta a un paso que el agente acaba de pedir.
        """
        text = state.get("user_input", "")
        pending_cart = state.get("pending_cart")
        pending_action = state.get("pending_action")
        pending_human = state.get("pending_human_request")
        if pending_human:
            retried = await self._notify_human(
                state,
                str(pending_human.get("summary") or "Pedido de atención humana pendiente"),
                message_id=str(pending_human.get("message_id") or "") or None,
            )
            if retried != "failed":
                pending_human = None

        def _decide(plan: list[dict[str, Any]], source: str, reason: str) -> NovaState:
            route: SpecialistName = plan[0]["specialist"] if plan else "handoff"
            plan = plan[:MAX_PLAN_STEPS]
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
            return await self._plan_photo(state, _decide)

        rule = classify_by_rules(text, button_reply_id=state.get("button_reply_id"))
        if rule is not None and rule.route == "handoff":
            return _decide([], "rule", rule.reason)

        if rule is not None and rule.route == "pagos" and rule.reason.startswith("button_reply"):
            intent = "ya_pague" if "comprobante" in text.lower() else "formas_pago"
            step = {"specialist": "pagos", "flow": "intents", "intents": [{"intent": intent}]}
            return _decide([step], "rule", rule.reason)

        if pending_action:
            if pending_action.get("kind") == "clarify_receipt":
                return _decide(
                    [{"specialist": "pagos", "flow": "clarify_receipt"}], "flow", "clarify_receipt"
                )
            return _decide(
                [{"specialist": "postventa", "flow": "pending_action"}], "flow", "pending_action"
            )

        # Un número o un toque sobre un producto lo muestra; no lo agrega al pedido.
        if state.get("button_reply_id") == PICK_ID:
            show = {"specialist": "atencion", "flow": "detalle", "value": text}
            return _decide([show], "flow", "product_choice")

        if more := self._more_of_the_same(state, text, pending_cart):
            add = {"specialist": "ventas", "flow": "actions", "actions": [more.model_dump()]}
            return _decide([add], "flow", "more_of_the_same")

        cart_open = bool(pending_cart and pending_cart.get("lineas"))
        ready = cart_open and bool(pending_cart and pending_cart.get("entrega"))
        if ready and claims_payment(text) and not state.get("has_image"):
            early: dict[str, Any] = {"specialist": "atencion", "flow": "decir", "offset": 0}
            early["value"] = NOT_CREATED_YET
            return _decide([early], "rule", "paid_before_order")

        if not cart_open and FAREWELL_RE.match(normalize(text)):
            bye = {"specialist": "atencion", "flow": "decir", "value": FAREWELL_REPLY, "offset": 0}
            return _decide([bye], "rule", "farewell")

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
        if is_explicit_confirm(text) and can_confirm(text, pending_cart, self._last_reply(state)):
            confirm = [Action(accion="confirmar").model_dump()]
            step = {"specialist": "ventas", "flow": "actions", "actions": confirm}
            return _decide([step], "flow", "explicit_confirm")

        if picked := chosen_category(text, self._last_reply(state)):
            pick = {"specialist": "atencion", "flow": "categoria", "value": picked}
            return _decide([pick], "flow", "category_choice")
        if asks_categories(text):
            return _decide([{"specialist": "atencion", "flow": "categorias"}], "rule", "categories")

        # Primero: ¿contesta lo que acabamos de ofrecer? Solo si no, se interpreta el mensaje.
        if answer := resolve_open_question(text, self._last_reply(state), pending_cart):
            return _decide(self._plan_from_answer(answer), "flow", f"open_question:{answer.kind}")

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
            # «¿Por qué esa y no la de 800?» pide comparar, no el precio del producto nombrado.
            compares = asks_why(text) and is_comparison(text)
            named_one = ref_prod is not None or bool(re.search(r"\d", text))
            compares = compares or (is_comparison(text) and named_one)
            if compares and not wants_buy:
                compare_item = {"intent": "asesoria", "query": text}
                advise = {"specialist": "atencion", "flow": "intents", "intents": [compare_item]}
                return _decide([{**advise, "direct": True}], "flow", "comparison")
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
        # «¿En qué quedó mi pedido?» a solas. Con carrito abierto puede ser el carrito.
        one_question = len([c for c in re.split(r"[,;?¿.]| y ", said) if c.strip()]) == 1
        if (
            one_question
            and ORDER_STATUS_ONLY_RE.search(said)
            and (ORDER_CODE_RE.search(text) or not (pending_cart or {}).get("lineas"))
        ):
            status_step: dict[str, Any] = {
                "specialist": "postventa",
                "flow": "intents",
                "intents": [{"intent": "estado_pedido", "query": text}],
            }
            return _decide([status_step], "flow", "order_status")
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
                ScopedOrderSystem(self.arm, "postventa", calls),
                tenant_id=state.get("tenant_id") or self.cfg.nova_default_tenant_id,
                resource_id=state.get("resource_id", ""),
                message_id=self._message_id(state),
                text=text,
                pending_action=None,
                has_pending_cart=bool(pending_cart),
                read_only=self._is_read_only(state),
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
            and self._answers_us(state, text)
        ):
            return _decide([{"specialist": "ventas", "flow": "cart"}], "flow", "option_reply")

        # Contestar cómo lo recibe o confirmar tampoco necesita interpretación.
        lines_open = (pending_cart or {}).get("lineas")
        if lines_open and not (pending_cart or {}).get("disambiguation") and not pending_action:
            said = normalize(text).strip(" .!")
            chose = DELIVERY_ANSWER_RE.fullmatch(said)
            confirmed = (
                said
                and YES_ANSWER_RE.fullmatch(said)
                and can_confirm(text, pending_cart, self._last_reply(state))
            )
            if chose or confirmed:
                return _decide([{"specialist": "ventas", "flow": "cart"}], "flow", "pending_answer")

        if follow_up := self._commercial_follow_up(state, text):
            return _decide([follow_up[0]], "flow", follow_up[1])

        if self.cfg.nova_model_brain:
            asked = asked_question(self._last_reply(state))
            info = (
                await business_info(
                    self.arm, state.get("tenant_id") or self.cfg.nova_default_tenant_id
                )
                if self.arm is not None
                else None
            )
            tenant = state.get("tenant_id") or self.cfg.nova_default_tenant_id
            fixed = (
                await fix_message(self.arm, tenant_id=tenant, text=text)
                if self.arm is not None
                else text
            )
            actions = await decide_turn(
                self.gateway,
                text=fixed,
                asked=asked,
                seen=bool(state.get("last_products")),
                situation=describe_situation(
                    cart=pending_cart,
                    last_products=list(state.get("last_products") or []),
                    saved_interest=list(state.get("saved_interest") or []),
                    history=self._history(state),
                    asked=asked,
                    earlier=(
                        state.get("related_past")
                        if refers_back(state.get("user_input", ""))
                        else None
                    ),
                ),
                settings=self.cfg,
                rubro=info.rubro if info else "",
            )
            if actions is not None:
                # «ola tnes pinura» no es solo un saludo: nombra algo de la tienda.
                if fixed != text and all(a.accion == "saludo" for a in actions):
                    actions = [Action(accion="buscar", producto=fixed)]
                reason = ",".join(a.accion for a in actions)
                decided = _decide(
                    self._plan_from_actions(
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
            and self._answers_us(state, text)
        ):
            return _decide([{"specialist": "ventas", "flow": "cart"}], "flow", "cart_reply")

        if state.get("last_products") and PICK_RE.match(normalize(text)):
            step = {"specialist": "ventas", "flow": "intents", "intents": [{"intent": "pedido"}]}
            return _decide([step], "flow", "product_pick")

        recent = self._history(state)
        understood = await understand_turn(
            self.gateway,
            text=text,
            recent_messages=recent,
            pending_cart=pending_cart,
            pending_action=pending_action,
            customer_context=self._customer_sheet(state, with_said=False),
            settings=self.cfg,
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

    async def _product_in_photo(self, state: NovaState) -> str:
        """Qué cosa muestra la foto; vacío = se trata como comprobante y lo revisa una persona."""
        look = getattr(self.extractor, "product_in_photo", None)
        key = state.get("media_storage_key")
        text = normalize(state.get("user_input", ""))
        if look is None or self.media_storage is None or not key or PAYMENT_WORDS_RE.search(text):
            return ""
        try:
            return str(await look(self.media_storage.read_bytes(key)))
        except Exception as exc:  # sin visión se sigue como comprobante
            logger.warning("photo_classifier_failed", error=str(exc)[:120])
            return ""

    async def _plan_photo(self, state: NovaState, decide: Any) -> NovaState:
        """La foto se atiende y, si trae texto, también lo que pregunta."""
        objeto = await self._product_in_photo(state)
        step: dict[str, Any] = (
            {"specialist": "atencion", "flow": "photo", "value": objeto}
            if objeto
            else {"specialist": "pagos", "flow": "receipt"}
        )
        reason = "product_photo" if objeto else "receipt_image"
        if not state.get("user_input", "").strip():
            return cast(NovaState, decide([step], "rule", reason))

        rest = await self._supervise(cast(NovaState, {**state, "has_image": False}))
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

    def _more_of_the_same(
        self, state: NovaState, text: str, cart: dict[str, Any] | None
    ) -> Action | None:
        """«agregar 2 pares»: suma a lo que se está viendo o a lo único que hay en el pedido."""
        quantity = added_quantity(text)
        lines = list((cart or {}).get("lineas") or [])
        if not quantity or (cart or {}).get("disambiguation"):
            return None
        focused = state.get("last_focused_product_id")
        asked = HOW_MANY in self._last_reply(state)
        if not asked and len(lines) == 1:
            focused = lines[0]["id"]
        for number, line in enumerate(lines, start=1):
            if line["id"] == focused:
                total = int(line["cantidad"]) + quantity
                return Action(accion="cambiar_cantidad", numero=number, cantidad=total)
        seen = list(state.get("last_products") or [])
        name = next((str(p["nombre"]) for p in seen if p["id"] == focused), "")
        return Action(accion="agregar", producto=name, cantidad=quantity) if name else None

    def _plan_from_answer(self, answer: OpenAnswer) -> list[dict[str, Any]]:
        if answer.kind == "persona":
            return []
        if answer.kind in {"producto", "estado_pedido"}:
            intent: IntentKind = "producto" if answer.kind == "producto" else "estado_pedido"
            item = {"intent": intent, "query": answer.value}
            name = INTENT_SPECIALIST[intent]
            return [{"specialist": name, "flow": "intents", "intents": [item], "direct": True}]
        step = {"specialist": "atencion", "flow": answer.kind}
        return [{**step, "value": answer.value, "offset": answer.offset}]

    def _commercial_follow_up(
        self, state: NovaState, text: str
    ) -> tuple[dict[str, Any], str] | None:
        """Agente #11: el saldo del presupuesto y la cantidad mayorista siguen el hilo anterior.

        qwen3:8b leyó «¿Cuánto me sobraría?» como ver el carrito y «¿Y si fueran 12?» como una
        búsqueda: los dos datos ya están en el estado y la respuesta la escribe el código.
        """
        said = normalize(text)
        if (
            state.get("budget_plan")
            and REMAINDER_QUESTION_RE.search(said)
            and "donde" not in said
            and not re.search(r"\d", said)
        ):
            # Sin intención propia: la cuenta guardada la responde `_apply_budget_plan`.
            step = {
                "specialist": "atencion",
                "flow": "intents",
                "intents": [{"intent": "fuera_de_tema", "query": text}],
            }
            return step, "budget_remainder"
        seen = list(state.get("last_products") or [])
        quantity = WHOLESALE_FOLLOW_UP_RE.search(said)
        if quantity and seen and WHOLESALE_REPLY_MARK in normalize(self._last_reply(state)):
            item = {"producto": str(seen[0].get("nombre", "")), "cantidad": int(quantity.group(1))}
            step = {
                "specialist": "atencion",
                "flow": "intents",
                "intents": [{"intent": "mayoreo", "query": text, "items": [item]}],
            }
            return step, "wholesale_quantity"
        return None

    def _plan_from_actions(
        self, actions: list[Action], text: str, seen: list[dict[str, Any]], focus_id: str | None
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
            # El recorte es solo para buscar productos; lo demás necesita la frase entera.
            trim = len(actions) > 1 and intent in {"producto", "asesoria"}
            asked_here = product_clauses(text) if trim else text
            query = text if intent == "politica" else action.producto or asked_here
            if intent in {"producto", "asesoria"}:
                focus = next((str(p["nombre"]) for p in seen if p.get("id") == focus_id), "")
                intent, query = product_question(intent, action.producto, asked_here, focus)
                if intent == "producto":
                    query = name_from_seen(query, seen)
            intent = owned_intent(cast(IntentKind, intent), query)
            item: dict[str, Any] = {"intent": intent, "query": query}
            if intent == "mayoreo":
                # Agente #11: el umbral sale del catálogo; producto y cantidad van aparte.
                item["items"] = [{"producto": action.producto, "cantidad": action.cantidad}]
            grouped.setdefault(INTENT_SPECIALIST[intent], []).append(item)
        plan += [
            {"specialist": name, "flow": "intents", "intents": items, "direct": True}
            for name, items in grouped.items()
        ]
        if any(a.accion == "resto" for a in actions):
            plan.append({"specialist": "atencion", "flow": "decir", "value": TOO_MANY_REPLY})
        return plan

    def select_specialist_node(self, state: NovaState) -> str:
        return f"specialist_{state.get('route', 'atencion')}"
