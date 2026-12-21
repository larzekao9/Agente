"""Conversaciones etiquetadas de memoria, para comparar modelos.

Uso:  uv run python scripts/eval_memory.py [caso ...] [--repetir N] [--json archivo]

El modelo es el configurado (MODEL_PROVIDER). El catálogo se lee del ARM encendido; los
pedidos se simulan aquí y lo guardado en la base del agente se deshace al terminar.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from nova.arm.client import ArmOrderSystem
from nova.arm.schemas import Item2, Item5, Pedido, SalidaCrearPedido, TipoEntrega
from nova.config import Settings, get_settings
from nova.context.memory import LongTermMemoryService
from nova.execution.commerce_flow import normalize
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import get_model_gateway
from nova.memory.turn import load_memory, store_memory
from nova.ops.token_meter import TokenMeter
from nova.orchestration.graph import build_nova_graph, run_agent_turn

# Escrituras del ARM que no se simulan: simplemente no llegan.
BLOCKED = {"request_return", "register_receipt", "register_delivery_data"}
BLOCKED |= {"choose_shipping_payment", "request_human"}


# El ARM limita las consultas por minuto: cada búsqueda se le pide una sola vez.
_CATALOG: dict[tuple[str, str | None], Any] = {}


class SimulatedArm:
    """Lecturas reales; pedidos y cancelaciones solo en memoria."""

    def __init__(self, arm: ArmOrderSystem) -> None:
        self._arm = arm
        self.orders: dict[str, dict[str, Any]] = {}

    def __getattr__(self, name: str) -> Any:
        if name in BLOCKED:

            async def _blocked(**_: Any) -> None:
                return None

            return _blocked
        return getattr(self._arm, name)

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> Any:
        key = (tenant_id, query)
        if key not in _CATALOG:
            _CATALOG[key] = await self._arm.search_catalog(tenant_id=tenant_id, query=query)
        return _CATALOG[key]

    async def create_order(
        self, *, tenant_id: str, resource_id: str, items: Any, delivery_type: str, **_: Any
    ) -> SalidaCrearPedido:
        catalog = {p.id: p for p in await self.search_catalog(tenant_id=tenant_id)}
        lines = [
            Item2(
                productoId=pid,
                nombre=catalog[pid].nombre,
                cantidad=qty,
                precio_unitario_bs=catalog[pid].precio_bs,
                subtotal_bs=catalog[pid].precio_bs * qty,
            )
            for pid, qty in items
        ]
        total = sum(line.subtotal_bs for line in lines)
        code = f"P-{9000 + len(self.orders)}"
        self.orders[code] = {"owner": resource_id, "total": total, "lines": lines, "open": True}
        return SalidaCrearPedido(
            codigo=code,
            tenantId=tenant_id,
            estado="pendiente_pago",
            tipoEntrega=TipoEntrega(delivery_type),
            zona=None,
            items=lines,
            subtotal_bs=total,
            envio_bs=0,
            total_bs=total,
            creado="2026-01-01T00:00:00Z",
            envioPorCotizar=delivery_type == "delivery",
        )

    async def get_customer_order(
        self, *, resource_id: str, order_code: str | None = None, **_: Any
    ) -> list[Pedido]:
        return [
            Pedido(
                codigo=code,
                estado="pendiente" if order["open"] else "cancelado",
                situacion="armado, esperando el pago",
                tipoEntrega="recojo",
                zona=None,
                entrega="por_preparar",
                items=[
                    Item5(
                        productoId=ln.productoId,
                        nombre=ln.nombre,
                        cantidad=ln.cantidad,
                        precio_unitario_bs=ln.precio_unitario_bs,
                        subtotal_bs=ln.subtotal_bs,
                    )
                    for ln in order["lines"]
                ],
                total_bs=order["total"],
            )
            for code, order in self.orders.items()
            if order["owner"] == resource_id and (order_code is None or order_code == code)
        ]

    async def cancel_order(self, *, order_code: str, **_: Any) -> Any:
        self.orders[order_code]["open"] = False
        return argparse.Namespace(
            codigo=order_code, stockRestaurado=True, pagoPendienteDeRevision=None
        )


@dataclass(frozen=True)
class Turn:
    text: str
    has: tuple[str, ...] = ()
    lacks: tuple[str, ...] = ()
    # Carrito esperado: trozo del nombre -> cantidad. `None` = no se comprueba.
    cart: dict[str, int] | None = None
    days_later: bool = False


B3, B4 = 'bisagra de acero 3"', 'bisagra de acero 4"'
CANDADO = {"candado": 1}
TWO_ORDERS = [
    Turn("quiero 1 candado", cart=CANDADO),
    Turn("por separado quiero 1 bisagra", has=("pausa",)),
    Turn("la de 4", cart={B4: 1}),
]
ORDERED = [
    Turn("quiero 1 candado", cart=CANDADO),
    Turn("lo recojo en tienda", has=("confirmas",), cart=CANDADO),
    Turn("si, confirmo", has=("p-9000",)),
]

CASES: dict[str, list[Turn]] = {
    "cambio": [
        Turn("quiero 1 bisagra"),
        Turn("la de 4", cart={B4: 1}),
        Turn("no, finalmente la de 3", cart={B3: 1}),
        Turn("mejor la de 4", cart={B4: 1}),
    ],
    "retorno": [
        *TWO_ORDERS,
        Turn("a que hora atienden?", lacks=("confirmas",)),
        Turn("volvamos al candado", has=("retomamos",), cart=CANDADO),
    ],
    "ambiguo": [
        *TWO_ORDERS,
        Turn("dejemos eso para despues", has=("pausa",)),
        Turn("volvamos a lo de antes", has=("cual retomo",)),
        Turn("el de la bisagra", cart={B4: 1}),
    ],
    "sin_repetir": [
        Turn("quiero 1 candado", cart=CANDADO),
        Turn("lo recojo en tienda", has=("confirmas",), cart=CANDADO),
        Turn("a que hora atienden?", lacks=("lo recoges",), cart=CANDADO),
        Turn("como puedo pagar?", lacks=("lo recoges",), cart=CANDADO),
        Turn("cual era mi carrito?", has=("candado",), lacks=("lo recoges",), cart=CANDADO),
    ],
    "regreso": [
        *ORDERED,
        Turn("hola", has=("la ultima vez", "candado"), days_later=True),
        Turn("quiero lo mismo de la otra vez", has=("confirmas",), cart=CANDADO),
    ],
    "olvido": [
        Turn("quiero 1 candado", cart=CANDADO),
        Turn("dejemos eso para despues", has=("pausa",)),
        Turn("borra mis datos", has=("confirmo borrar",)),
        Turn("confirmo borrar mis datos", has=("borre",)),
        Turn("volvamos al candado", lacks=("retomamos",)),
    ],
    "cancelar": [
        *ORDERED,
        Turn("cancela mi pedido", has=("confirmas", "p-9000")),
        Turn("si", has=("cancele",)),
    ],
    # Las mismas intenciones dichas de otra forma.
    "otras_palabras_cambio": [
        Turn("quiero 1 bisagra"),
        Turn("dame la mas grande", cart={B4: 1}),
        Turn("sabes que, prefiero la de 3 pulgadas", cart={B3: 1}),
        Turn("uy no, la de 4 mejor", cart={B4: 1}),
    ],
    "otras_palabras_pausa": [
        Turn("quiero 1 candado", cart=CANDADO),
        Turn("en otro pedido ponme 1 bisagra de 4", cart={B4: 1}),
        Turn("retomemos lo del candado", cart=CANDADO),
        Turn("y lo de la bisagra?", cart={B4: 1}),
    ],
    "otras_palabras_regreso": [
        *ORDERED,
        Turn("buenas tardes", has=("la ultima vez",), days_later=True),
        Turn("quiero repetir mi pedido anterior", has=("confirmas",), cart=CANDADO),
    ],
    "otras_palabras_olvido": [
        Turn("quiero 1 candado", cart=CANDADO),
        Turn("por favor olviden mis datos", has=("confirmo borrar",)),
        Turn("si", has=("confirmo borrar mis datos",), cart=CANDADO),
        Turn("no", has=("no borre nada",), cart=CANDADO),
    ],
}


@dataclass
class Result:
    ok: int = 0
    total: int = 0
    seconds: list[float] = field(default_factory=list)


def check(turn: Turn, reply: str, out: dict[str, Any]) -> list[str]:
    said = normalize(reply)
    problems = [f"falta «{m}»" for m in turn.has if m not in said]
    problems += [f"sobra «{m}»" for m in turn.lacks if m in said]
    if turn.cart is not None:
        lines = (out.get("pending_cart") or {}).get("lineas") or []
        got = {str(ln["nombre"]): int(ln["cantidad"]) for ln in lines}
        matches = len(got) == len(turn.cart) and all(
            any(part in normalize(name) and got[name] == qty for name in got)
            for part, qty in turn.cart.items()
        )
        if not matches:
            problems.append(f"carrito {got}, esperado {turn.cart}")
    return problems


async def run_case(
    name: str, turns: list[Turn], *, cfg: Settings, meter: TokenMeter, arm_key: str, result: Result
) -> None:
    tenant = cfg.nova_default_tenant_id
    arm = SimulatedArm(ArmOrderSystem(settings=cfg, api_key=arm_key))
    checkpointer = MemorySaver()
    graph = build_nova_graph(
        gateway=meter,
        settings=cfg,
        checkpointer=checkpointer,
        arm=arm,  # type: ignore[arg-type]
    )
    mark = uuid.uuid4().hex[:8]
    async with get_db_connection(cfg, register_pgvector=False) as conn:
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO customers (tenant_id, phone_number) VALUES (%s, %s) RETURNING id",
                    (tenant, f"+000{int(mark, 16)}"),
                )
                customer = int(str((await cur.fetchone() or {})["id"]))
                await cur.execute(
                    "INSERT INTO conversations (tenant_id, customer_id, external_conversation_id) "
                    "VALUES (%s, %s, %s) RETURNING id",
                    (tenant, customer, f"eval-{mark}"),
                )
                conversation = int(str((await cur.fetchone() or {})["id"]))
            transcript: list[dict[str, str]] = []
            for index, turn in enumerate(turns):
                if turn.days_later:
                    async with conn.cursor() as cur:
                        await cur.execute(
                            "UPDATE conversation_topics SET updated_at = now() - interval '1 day' "
                            "WHERE tenant_id = %s AND customer_id = %s",
                            (tenant, customer),
                        )
                started = time.perf_counter()
                memory = await load_memory(
                    conn,
                    tenant_id=tenant,
                    customer_id=customer,
                    conversation_id=conversation,
                    text=turn.text,
                    last_reply=transcript[-1]["content"] if transcript else "",
                )
                summaries = await LongTermMemoryService().get_recent_summaries(
                    conn, tenant_id=tenant, customer_id=customer
                )
                if memory.forget:
                    transcript, summaries = [], []
                    await checkpointer.adelete_thread(f"{tenant}:{conversation}")
                out = await run_agent_turn(
                    graph,
                    tenant_id=tenant,
                    conversation_id=conversation,
                    customer_id=customer,
                    user_input=memory.text,
                    resource_id=f"wa:{mark}",
                    message_id=f"eval-{mark}-{index}",
                    customer_context="\n".join(f"- [pedido anterior] {s}" for s in summaries),
                    transcript=list(transcript),
                    topic_state=memory.topic.as_state(),
                    topic_notice=memory.notice,
                )
                reply = await store_memory(conn, memory, out, source_inbox_id=None)
                seconds = time.perf_counter() - started
                transcript += [
                    {"role": "user", "content": turn.text},
                    {"role": "assistant", "content": reply},
                ]
                problems = check(turn, reply, out)
                result.total += 1
                result.ok += not problems
                result.seconds.append(seconds)
                if problems:
                    print(f"  [FALLA] {name}: {turn.text!r}: {'; '.join(problems)}")
                    print("      " + reply.replace("\n", " | ")[:300])
        finally:
            await conn.rollback()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", help=f"casos: {', '.join(CASES)}")
    parser.add_argument("--repetir", type=int, default=1)
    parser.add_argument("--json", dest="output", help="guarda las cifras en este archivo")
    args = parser.parse_args()
    cfg = get_settings()
    arm_key = cfg.arm_api_key.get_secret_value().strip()
    if not arm_key:
        print("Falta ARM_API_KEY")
        return 2

    model = cfg.hosted_model if cfg.model_provider == "hosted" else cfg.ollama_chat_model
    report: dict[str, Any] = {"modelo": model, "casos": {}}
    meter = TokenMeter(get_model_gateway(cfg))
    seconds: list[float] = []
    ok = total = 0
    for name, turns in CASES.items():
        if args.cases and name not in args.cases:
            continue
        result = Result()
        for _ in range(args.repetir):
            await run_case(name, turns, cfg=cfg, meter=meter, arm_key=arm_key, result=result)
        print(f"{name}: {result.ok}/{result.total}")
        report["casos"][name] = f"{result.ok}/{result.total}"
        ok, total = ok + result.ok, total + result.total
        seconds += result.seconds

    report |= {
        "turnos_correctos": f"{ok}/{total}",
        "segundos_medianos": round(statistics.median(seconds), 2) if seconds else 0,
        "segundos_maximo": round(max(seconds), 2) if seconds else 0,
        "tokens_entrada_por_turno": round(meter.prompt_tokens / max(total, 1)),
        "tokens_salida_por_turno": round(meter.completion_tokens / max(total, 1)),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.output:
        Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
