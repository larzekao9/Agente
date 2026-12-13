"""Conversaciones reales contra el modelo de Ollama y el ARM, sin escribir nada en el ARM.

Uso:  uv run python scripts/eval_conversations.py
Necesita Ollama y el ARM encendidos y `ARM_API_KEY` en `.env`. Las operaciones que escriben
(crear pedido, cancelar, devolver, avisar a una persona...) quedan bloqueadas.
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from nova.arm.client import ArmOrderSystem
from nova.config import get_settings
from nova.execution.commerce_flow import normalize
from nova.infra.models_gateway import get_model_gateway
from nova.orchestration.graph import build_nova_graph, run_agent_turn

WRITES = {
    "create_order",
    "cancel_order",
    "request_return",
    "register_receipt",
    "register_delivery_data",
    "choose_shipping_payment",
    "request_human",
}


class ReadOnlyArm:
    """Deja pasar solo las lecturas del ARM."""

    def __init__(self, arm: ArmOrderSystem) -> None:
        self._arm = arm

    def __getattr__(self, name: str) -> Any:
        if name in WRITES:

            async def _blocked(**_: Any) -> None:
                print(f"      (bloqueado en la evaluación: {name})")
                return None

            return _blocked
        return getattr(self._arm, name)


# (mensaje, especialista esperado, textos que deben aparecer, textos que no deben aparecer)
Turn = tuple[str, str, tuple[str, ...], tuple[str, ...]]
NO_STORE = ("estamos en:", "despues de pagar")

CONVERSATIONS: dict[str, list[Turn]] = {
    "catalogo": [
        ("hola", "atencion", (), ()),
        ("catalogo", "atencion", ("bs",), ()),
        ("que productos tienes?", "atencion", ("bs",), ("no encontre",)),
        ("ese es todo el catalogo?", "atencion", (), ("no tengo el catalogo", "bloque")),
    ],
    "productos": [
        ("tienen pintura?", "atencion", ("pintura",), NO_STORE),
        ("tienen taladro percutor?", "atencion", (), NO_STORE),
        ("tienen cemento", "atencion", (), NO_STORE),
        ("tienen candados contra robo?", "atencion", (), ("persona del equipo para",)),
        ("cuanto cuesta el martillo?", "atencion", ("bs",), NO_STORE),
    ],
    "compra": [
        ("tienen pintura blanca?", "atencion", ("pintura",), NO_STORE),
        ("dame la blanca", "ventas", ("pintura",), ("no encontre",)),
        ("cuanto es el total?", "ventas", ("bs",), ()),
        ("a que hora atienden?", "atencion", (), ("confirmas",)),
    ],
    "pagos": [
        ("pagar", "pagos", (), ("no encontre",)),
        ("como puedo pagar?", "pagos", (), ("no encontre",)),
        ("pasame el qr", "pagos", (), ("despues de pagar",)),
    ],
    "rotomartillos": [
        ("precios?", "atencion", ("agotado",), ()),
        ("quiero martillos", "atencion", ("rotomartillo",), ()),
        ("que caracteristicas tiene el rotomartillo mas economico?", "atencion", ("650",), ()),
        ("cual me recomiendas?", "atencion", ("800w",), ()),
        ("bueno te compro ese modelo", "ventas", ("cual prefieres",), ("gracias por tu compra",)),
        ("el de 800", "ventas", ("800w",), ()),
        ("delivery", "ventas", ("1450", "confirmas"), ()),
        ("y que tienen de desarmadores?", "atencion", (), ()),
        ("cual era mi carrito?", "ventas", ("800w", "sin confirmar"), ("no encontre",)),
        ("cual era mi pedido?", "ventas", ("800w",), ("no encontre",)),
        ("que tal el dia", "atencion", (), ("lo confirmas",)),
    ],
    "negocio": [
        ("donde queda la tienda y que horario tienen?", "atencion", (), ()),
        ("donde esta mi pedido?", "postventa", (), ("estamos en:",)),
    ],
    "persona": [
        ("no quiero hablar con una persona, solo dime si hay clavos", "atencion", (), ()),
        ("quiero hablar con una persona", "handoff", ("persona",), ()),
    ],
}


async def main() -> int:
    cfg = get_settings()
    key = cfg.arm_api_key.get_secret_value().strip()
    if not key:
        print("Falta ARM_API_KEY en .env")
        return 2
    only = set(sys.argv[1:])
    failures = total = 0
    for name, turns in CONVERSATIONS.items():
        if only and name not in only:
            continue
        print(f"\n=== {name}")
        graph = build_nova_graph(
            gateway=get_model_gateway(cfg),
            settings=cfg,
            checkpointer=MemorySaver(),
            arm=ReadOnlyArm(ArmOrderSystem(settings=cfg, api_key=key)),  # type: ignore[arg-type]
        )
        conversation = f"eval-{uuid.uuid4().hex[:8]}"
        for index, (text, specialist, must, must_not) in enumerate(turns):
            total += 1
            started = time.perf_counter()
            out = await run_agent_turn(
                graph,
                tenant_id=cfg.nova_default_tenant_id,
                conversation_id=conversation,
                customer_id=1,
                user_input=text,
                resource_id="wa:+59170009999",
                message_id=f"{conversation}-{index}",
            )
            seconds = time.perf_counter() - started
            reply = normalize(out["reply_text"])
            used = out.get("specialists_used") or [out.get("route")]
            problems = []
            if specialist not in used:
                problems.append(f"especialista {used}, esperado {specialist}")
            problems += [f"falta «{m}»" for m in must if m not in reply]
            problems += [f"sobra «{m}»" for m in must_not if m in reply]
            failures += bool(problems)
            mark = "FALLA" if problems else "ok"
            print(f"[{mark}] {text!r} -> {'+'.join(used)} {out.get('model_used')} {seconds:.1f}s")
            print("      " + out["reply_text"].replace("\n", "\n      ")[:500])
            for problem in problems:
                print(f"      !! {problem}")
    print(f"\n{total - failures}/{total} turnos correctos")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
