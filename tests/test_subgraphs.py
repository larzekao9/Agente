from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph

from nova.orchestration.graph import SPECIALISTS, build_nova_graph, run_agent_turn
from tests.test_specialists import FakeArm, StubGateway


def test_every_specialist_is_its_own_graph() -> None:
    graph = build_nova_graph(gateway=StubGateway(), arm=FakeArm())  # type: ignore[arg-type]
    for name in SPECIALISTS:
        inner = graph.nodes[f"specialist_{name}"].bound
        assert isinstance(inner, CompiledStateGraph)
        assert {"consultas", "paso", "sin_plan"} <= set(inner.nodes)


async def test_subgraphs_do_not_duplicate_the_history() -> None:
    graph = build_nova_graph(
        gateway=StubGateway(),  # type: ignore[arg-type]
        checkpointer=InMemorySaver(),
        arm=FakeArm(),  # type: ignore[arg-type]
    )
    for turn, text in enumerate(("hola", "cuál es el horario?"), start=1):
        state = await run_agent_turn(
            graph,
            tenant_id="t",
            conversation_id=1,
            customer_id=1,
            user_input=text,
            resource_id="59170000000",
            message_id=f"m{turn}",
        )
        assert len(state["messages"]) == 2 * turn
