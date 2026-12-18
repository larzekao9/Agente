"""Agente #11: verificación por asociación y plantillas, sin modelo ni grafo."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from nova.arm.facts import product_fact
from nova.commerce.facts import FactLedger, ProductFact, now
from nova.commerce.money import fmt, money, total
from nova.commerce.verify import check_associations
from nova.execution.compare import compare_reply
from nova.execution.nlu_nlg import TurnFacts, bind_ledger, draft_and_verify_reply
from nova.execution.templates import BudgetPlan, budget_plan
from nova.infra.models_gateway import ChatMessage, ChatResponse
from tests.test_commercial_facts_regression import CATALOG


def _fact(pid: str, name: str, price: str, stock: float = 10, **extra: Any) -> ProductFact:
    return ProductFact(pid, name, price, stock, "t", "prueba", now().isoformat(), **extra)


def _ledger(*facts: ProductFact) -> FactLedger:
    ledger = FactLedger()
    for fact in facts:
        ledger.add_product(fact)
    return ledger


PAINT = _fact("PI-001", "Pintura látex interior blanco mate 4 L", "185")
ROLLER = _fact("PI-003", 'Rodillo de lana 9" con bandeja', "45")
DRILL_800 = _fact("HE-001", "Rotomartillo SDS Plus 800W", "1450", 5)
DRILL_650 = _fact("HE-002", "Rotomartillo SDS Plus 650W", "980", 0)
LOCK = _fact("CE-002", "Candado de acero 50 mm", "75", 40, mayoreo_desde=12)


# --- Importes ----------------------------------------------------------------------------


def test_each_price_with_its_product_passes() -> None:
    ledger = _ledger(PAINT, ROLLER)
    assert check_associations("La pintura cuesta Bs 185.00 y el rodillo Bs 45.00.", ledger) == []


def test_price_of_another_product_is_crossed() -> None:
    ledger = _ledger(PAINT, ROLLER)
    assert check_associations("El rodillo cuesta Bs 185.00.", ledger) == ["importe_cruzado:18500"]


def test_price_follows_the_product_named_in_the_previous_clause() -> None:
    ledger = _ledger(PAINT, ROLLER)
    assert check_associations("Te recomiendo el rodillo. Cuesta Bs 45.00.", ledger) == []
    assert check_associations("Te recomiendo el rodillo. Cuesta Bs 185.00.", ledger)


def test_variants_do_not_share_prices() -> None:
    ledger = _ledger(DRILL_800, DRILL_650)
    assert check_associations("El rotomartillo 800W cuesta Bs 1450.00.", ledger) == []
    assert check_associations("El rotomartillo 800W cuesta Bs 980.00.", ledger)


def test_global_amounts_need_no_product() -> None:
    ledger = _ledger(PAINT, ROLLER)
    ledger.add_amount(230, "total")
    text = "Pintura Bs 185 + rodillo Bs 45 = Bs 230. Te sobran Bs 20."
    assert check_associations(text, ledger, customer_text="tengo 250 bs") == [
        "importe_cruzado:2000"
    ]
    ledger.add_amount(20, "saldo")
    assert check_associations(text, ledger, customer_text="tengo 250 bs") == []


def test_invented_amount_is_flagged() -> None:
    assert check_associations("Cuesta Bs 999.", _ledger(PAINT, ROLLER)) == [
        "importe_sin_respaldo:99900"
    ]


def test_comparison_template_keeps_each_price_with_its_product() -> None:
    options = [p for p in CATALOG if p.id in {"HE-001", "HE-003"}]
    question = "¿qué diferencia hay entre el taladro y el rotomartillo?"
    out = compare_reply(options, question=question, last_reply="", budget=None)
    assert out
    ledger = FactLedger()
    for p in options:
        ledger.add_product(product_fact(p, tenant_id="t"))
    ledger.add_amount(1030, "otro")  # la diferencia entre los dos, que también da el código
    assert check_associations(out[0], ledger) == []


# --- Cantidades, stock y atributos ------------------------------------------------------------


def test_cart_quantity_belongs_to_its_line() -> None:
    ledger = _ledger(ROLLER, LOCK)
    ledger.add_line("PI-003", 2, "45")
    ledger.add_line("CE-002", 1, "75")
    assert check_associations("Llevas 2 rodillos y 1 candado.", ledger) == []
    assert check_associations("Anoté 2 candados.", ledger) == ["cantidad_sin_respaldo:2"]


def test_wholesale_threshold_is_a_valid_quantity() -> None:
    ledger = _ledger(LOCK)
    text = "El candado tiene precio mayorista desde 12 unidades."
    assert check_associations(text, ledger) == []
    assert check_associations("El candado tiene precio mayorista desde 6 unidades.", ledger)


def test_quantity_said_by_the_customer_is_allowed() -> None:
    ledger = _ledger(LOCK)
    assert (
        check_associations("Con 10 candados aún no llegas.", ledger, customer_text="si compro 10")
        == []
    )


def test_packaging_quantity_is_checked() -> None:
    ledger = _ledger(LOCK)
    ledger.add_line("CE-002", 3, "75")
    assert check_associations("Son 3 cajas de candados.", ledger) == []
    assert check_associations("Son 5 cajas de candados.", ledger) == ["cantidad_sin_respaldo:5"]


def test_invented_stock_is_flagged() -> None:
    assert check_associations("Quedan 3 candados.", _ledger(LOCK)) == ["cantidad_sin_respaldo:3"]
    assert check_associations("Quedan 40 candados.", _ledger(LOCK)) == []


def test_sold_out_cannot_be_presented_as_available() -> None:
    ledger = _ledger(DRILL_800, DRILL_650)
    assert check_associations("El rotomartillo 650W está agotado.", ledger) == []
    assert check_associations("El rotomartillo 650W está disponible.", ledger) == [
        "agotado_como_disponible:HE-002"
    ]


def test_attribute_of_another_variant_is_crossed() -> None:
    white = _fact(
        "PI-001", "Pintura látex interior 4 L blanca", "185", atributos={"color": "blanco"}
    )
    grey = _fact("PI-004", "Pintura látex interior 4 L gris", "190", atributos={"color": "gris"})
    ledger = _ledger(white, grey)
    assert check_associations("La pintura blanca viene en color blanco.", ledger) == []
    assert check_associations("La pintura blanca viene en color gris.", ledger) == [
        "atributo_cruzado:PI-001:color"
    ]


# --- La frase del modelo se descarta (decisión 1) -------------------------------------------


class _Draft:
    def __init__(self, text: str) -> None:
        self.text = text

    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        return ChatResponse(content=self.text, model_used="guion", latency_ms=1)


def _free_sentence_facts() -> TurnFacts:
    """Hechos sin lista adjunta: el modelo redacta la frase entera."""
    facts = TurnFacts()
    facts.items.append({"tema": "producto", "respuesta_arm": "Rodillo Bs 45; candado Bs 75."})
    facts.fallback_parts.append("El rodillo cuesta Bs 45.00 y el candado Bs 75.00.")
    facts.authorized_amounts_bs.update({45.0, 75.0})
    facts.last_products = [
        {
            "id": "PI-003",
            "nombre": 'Rodillo de lana 9" con bandeja',
            "precio_bs": 45.0,
            "stock": 30,
            "_fetched_at": now().isoformat(),
        },
        {
            "id": "CE-002",
            "nombre": "Candado de acero 50 mm",
            "precio_bs": 75.0,
            "stock": 40,
            "_fetched_at": now().isoformat(),
        },
    ]
    bind_ledger(facts, tenant_id="t", seen=[])
    return facts


async def test_crossed_model_sentence_falls_back_to_the_code_text() -> None:
    reply, model, fallback = await draft_and_verify_reply(
        _Draft("El candado cuesta Bs 45.00 y el rodillo Bs 75.00."),  # type: ignore[arg-type]
        user_text="¿cuánto cuestan?",
        facts=_free_sentence_facts(),
    )
    assert fallback and model == "code:fallback"
    assert reply == "El rodillo cuesta Bs 45.00 y el candado Bs 75.00."


async def test_correct_model_sentence_is_kept() -> None:
    reply, _, fallback = await draft_and_verify_reply(
        _Draft("El candado cuesta Bs 75.00 y el rodillo Bs 45.00."),  # type: ignore[arg-type]
        user_text="¿cuánto cuestan?",
        facts=_free_sentence_facts(),
    )
    assert not fallback
    assert reply.startswith("El candado cuesta Bs 75.00 y el rodillo Bs 45.00.")


# --- Dinero, plantillas y frescura -------------------------------------------------------


def test_money_is_decimal_and_rounds_half_up() -> None:
    assert money(0.1) + money(0.2) == Decimal("0.30")
    assert money("2.675") == Decimal("2.68")
    assert total([money(185), money(45)]) == Decimal("230.00")
    assert fmt(20) == "Bs 20.00"


def test_budget_plan_picks_one_available_product_per_thing_named() -> None:
    seen = [
        {"id": p.id, "nombre": p.nombre, "precio_bs": float(p.precio_bs), "stock": p.stock}
        for p in CATALOG
    ]
    plan = budget_plan("tengo 250 para pintura blanca y un rodillo", 250, seen)
    assert plan is not None
    assert [pid for pid, _, _ in plan.lines] == ["PI-001", "PI-003"]
    assert plan.total == Decimal("230.00") and plan.left == Decimal("20.00")


def test_budget_plan_survives_the_state_round_trip() -> None:
    plan = BudgetPlan(lines=[("PI-003", "Rodillo", money(45))], budget=money(100))
    again = BudgetPlan.from_state(plan.to_state())
    assert again is not None and again.total == plan.total and again.is_fresh()


def test_fact_freshness_window_is_ten_minutes() -> None:
    fresh = _fact("PI-003", "Rodillo", "45")
    assert fresh.is_fresh()
    assert not fresh.is_fresh(now() + timedelta(minutes=11))


def test_ledger_survives_the_state_round_trip() -> None:
    ledger = _ledger(PAINT, LOCK)
    ledger.add_line("CE-002", 2, "75")
    again = FactLedger.from_state(ledger.to_state())
    assert again.amounts_of("CE-002") == ledger.amounts_of("CE-002")
    assert again.quantities == ledger.quantities
