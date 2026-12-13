from nova.execution.nlu_nlg import MISSING_DATA_REPLY, TurnFacts
from nova.execution.postsale_flow import topic_clauses
from nova.orchestration.nodes.supervisor import ORDER_STATUS_ONLY_RE
from nova.orchestration.nodes.writer import _only_fixed_data


def test_each_policy_is_searched_with_its_own_words() -> None:
    mixed = "quiero saber el precio de los candados y tambien su politica de devoluciones"
    assert topic_clauses(mixed, "politica") == ["tambien su politica de devoluciones"]
    assert topic_clauses("como puedo pagar y aceptan cambios?", "politica") == ["aceptan cambios"]
    assert topic_clauses("tienen candados", "politica") == ["tienen candados"]


def test_unknown_data_goes_last() -> None:
    facts = TurnFacts(fallback_parts=[MISSING_DATA_REPLY, "Candado: Bs 75"])
    assert facts.fallback_text().startswith("Candado")


def test_model_is_skipped_only_for_fixed_data() -> None:
    policy = {"tema": "politica"}
    listing = {"tema": "producto", "accion": "catalog"}
    assert _only_fixed_data(TurnFacts(items=[listing, policy]), "precio y devoluciones")
    assert not _only_fixed_data(TurnFacts(items=[listing]), "tienen candados")
    assert not _only_fixed_data(TurnFacts(items=[{"tema": "horario"}]), "a que hora abren")
    assert not _only_fixed_data(
        TurnFacts(items=[listing, policy]), "sirve para exterior? y devoluciones"
    )


def test_order_status_phrases() -> None:
    for text in ("en que quedo mi pedido", "como va mi compra", "estado de mi orden"):
        assert ORDER_STATUS_ONLY_RE.search(text)
    assert not ORDER_STATUS_ONLY_RE.search("quiero cambiar mi pedido")
