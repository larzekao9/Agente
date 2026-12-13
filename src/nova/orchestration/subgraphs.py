"""Cada especialista es un grafo propio dentro del principal.

consultas  → varias preguntas que no modifican nada, a la vez
paso       → un paso del plan de este especialista
sin_plan   → no hay plan: persona, modo degradado o respuesta sin ARM
"""

from __future__ import annotations

from itertools import takewhile
from typing import Any, TypedDict, get_type_hints

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from nova.context.prompts import SpecialistName
from nova.orchestration.nodes.specialists import SpecialistNodes
from nova.orchestration.state import NovaState

# El historial se acumula por suma: si el subgrafo lo devolviera, quedaría duplicado.
SpecialistOutput = TypedDict(  # type: ignore[misc]
    "SpecialistOutput",
    {
        key: hint
        for key, hint in get_type_hints(NovaState, include_extras=True).items()
        if key != "messages"
    },
    total=False,
)


def build_specialist_graph(
    nodes: SpecialistNodes, specialist: SpecialistName
) -> CompiledStateGraph[Any, Any, Any, Any]:
    def choose(state: NovaState) -> str:
        if plan := state.get("plan"):
            reads = list(takewhile(nodes._only_reads, plan))
            return "consultas" if len(reads) > 1 else "paso"
        return "sin_plan"

    async def consultas(state: NovaState) -> NovaState:
        reads = list(takewhile(nodes._only_reads, state.get("plan") or []))
        return await nodes._parallel_reads(state, reads)

    async def paso(state: NovaState) -> NovaState:
        return await nodes._planned_step(state, specialist)

    async def sin_plan(state: NovaState) -> NovaState:
        return await nodes._without_plan(state, specialist)

    builder: StateGraph[Any, Any, Any, Any] = StateGraph(NovaState, output_schema=SpecialistOutput)
    builder.add_node("consultas", consultas)
    builder.add_node("paso", paso)
    builder.add_node("sin_plan", sin_plan)
    builder.add_conditional_edges(START, choose, ["consultas", "paso", "sin_plan"])
    for name in ("consultas", "paso", "sin_plan"):
        builder.add_edge(name, END)
    # Sin puntos de guardado propios: la conversación la guarda el grafo principal.
    return builder.compile(checkpointer=False, name=f"specialist_{specialist}")
