"""Los 8 simulacros de caída con recorrido de compra completo y verificación estricta en BD y ARM."""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx


def _main() -> Any:
    return sys.modules["__main__"]


async def ia_caida(h: httpx.AsyncClient) -> None:
    a = _main()
    await a.modo(h, ia="503")
    await asyncio.sleep(35)
    await a.modo(h, ia="ok")


async def ia_principal(h: httpx.AsyncClient) -> None:
    a = _main()
    await a.modo(h, ia="principal")
    await asyncio.sleep(35)
    await a.modo(h, ia="ok")


async def ia_sin_saldo(h: httpx.AsyncClient) -> None:
    a = _main()
    await a.modo(h, ia="401")
    await asyncio.sleep(35)
    await a.modo(h, ia="ok")


async def ia_colgada(h: httpx.AsyncClient) -> None:
    a = _main()
    await a.modo(h, ia="cuelga")
    await asyncio.sleep(35)
    await a.modo(h, ia="ok")


async def kapso_caido(h: httpx.AsyncClient) -> None:
    a = _main()
    await a.modo(h, kapso="503")
    await asyncio.sleep(20)
    await a.modo(h, kapso="ok")


async def arm_caido(h: httpx.AsyncClient) -> None:
    a = _main()
    await a.modo(h, arm="503")
    await asyncio.sleep(15)
    await a.modo(h, arm="ok")


async def base_reiniciada(_: httpx.AsyncClient) -> None:
    """Reinicia bruscamente la instancia temporal propia de PostgreSQL (nunca la del dueño)."""
    a = _main()
    await asyncio.to_thread(a.detener_pg_temporal, inmediato=True)
    await asyncio.sleep(6)
    await asyncio.to_thread(a.iniciar_pg_temporal)


async def agente_muerto(_: httpx.AsyncClient) -> None:
    a = _main()
    a.PROCESOS["agente"].kill()
    a.PROCESOS["agente"].wait()
    await asyncio.sleep(3)
    a.prender("agente")
    await a.esperar(f"{a.AGENTE}/health")


CASOS: dict[str, tuple[str, Callable[[httpx.AsyncClient], Awaitable[None]]]] = {
    "ia": ("La IA contesta 503 durante 35 s", ia_caida),
    "ia_principal": ("Falla solo el modelo principal 35 s", ia_principal),
    "saldo": ("La IA rechaza la clave (401) 35 s", ia_sin_saldo),
    "ia_colgada": ("La IA se cuelga sin responder 35 s", ia_colgada),
    "kapso": ("Kapso caído (503) 20 s", kapso_caido),
    "arm": ("ARM caído (503) 15 s", arm_caido),
    "base": ("Reinicio brusco de PostgreSQL temporal", base_reiniciada),
    "agente": ("El agente muere de golpe y vuelve", agente_muerto),
}


def _reales_para(salientes: list[dict[str, Any]], tel: str) -> list[dict[str, Any]]:
    """Respuestas entregadas a `tel` que NO son el aviso de espera."""
    return [
        s
        for s in salientes
        if s["para"] == tel and "tenemos una demora" not in str(s.get("texto") or "").lower()
    ]


async def _comprar(http: httpx.AsyncClient, c: Any, plazo: float = 120.0) -> bool:
    """Recorrido completo de compra (2 turnos): armar pedido -> confirmar pedido."""
    a = _main()
    ok1 = await c.dice(http, f"Hola {c.mia}, quiero una plancha para recojo, soy {c.mia} Rojas")
    if not ok1:
        return False
    limite = time.time() + plazo
    while time.time() < limite:
        reg = await a.registro(http)
        reales = _reales_para(reg["salientes"], c.tel)
        if len(reales) >= 1:
            break
        await asyncio.sleep(0.5)
    else:
        return False

    # Si el ARM estuvo caído en el paso 1 y no se armó resumen, igual enviamos confirmación o cierre
    ok2 = await c.dice(http, f"Sí, confirmo {c.mia}")
    if not ok2:
        return False
    while time.time() < limite:
        reg = await a.registro(http)
        reales = _reales_para(reg["salientes"], c.tel)
        if len(reales) >= 2:
            return True
        await asyncio.sleep(0.5)
    return False


async def _correr_arm_caido(
    http: httpx.AsyncClient, clientes: list[Any], plazo: float = 120.0
) -> tuple[list[bool], int, int]:
    """Simulacro estricto de ARM caído:
    1) Durante la caída nadie recibe pedido confirmado inexistente y todos reciben aviso de falla.
    2) Al volver el ARM, cada cliente repite su compra y se crea exactamente 1 pedido por cliente.
    """
    import re

    a = _main()
    await a.modo(http, arm="503")
    await asyncio.gather(
        *(
            c.dice(http, f"Hola {c.mia}, quiero una plancha para recojo, soy {c.mia} Rojas")
            for c in clientes
        )
    )

    limite = time.time() + 30.0
    aviso_arm_ok = 0
    while time.time() < limite:
        reg = await a.registro(http)
        aviso_arm_ok = 0
        for c in clientes:
            reales = _reales_para(reg["salientes"], c.tel)
            if reales and any(
                k in str(reales[-1].get("texto") or "").lower()
                for k in ("no respond", "no pude", "inconveniente", "intenta de nuevo")
            ):
                aviso_arm_ok += 1
        if aviso_arm_ok == len(clientes):
            break
        await asyncio.sleep(0.3)

    reg_caido = await a.registro(http)
    codigos_arm = {
        cod for cods in (reg_caido.get("pedidos_por_cliente") or {}).values() for cod in cods
    }
    fantasmas = 0
    for s in reg_caido["salientes"]:
        for cod in re.findall(r"\bP-\d+\b", str(s.get("texto") or "")):
            if cod not in codigos_arm:
                fantasmas += 1

    await a.modo(http, arm="ok")

    async def repetir_compra(c: Any) -> bool:
        previos = len(_reales_para((await a.registro(http))["salientes"], c.tel))
        if not await c.dice(
            http, f"Hola {c.mia}, quiero una plancha para recojo, soy {c.mia} Rojas"
        ):
            return False
        t_lim = time.time() + plazo
        while time.time() < t_lim:
            reales = _reales_para((await a.registro(http))["salientes"], c.tel)
            if len(reales) >= previos + 1:
                break
            await asyncio.sleep(0.3)
        else:
            return False
        if not await c.dice(http, f"Sí, confirmo {c.mia}"):
            return False
        while time.time() < t_lim:
            reales = _reales_para((await a.registro(http))["salientes"], c.tel)
            if len(reales) >= previos + 2:
                return True
            await asyncio.sleep(0.3)
        return False

    resultados = list(await asyncio.gather(*(repetir_compra(c) for c in clientes)))
    return resultados, aviso_arm_ok, fantasmas


async def caidas(cuales: list[str]) -> bool:
    """Ejecuta los simulacros pedidos; exige 0 pending, respuesta real, <=1 aviso y 0 duplicados."""
    a = _main()
    todo_ok = True
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=200)) as http:
        for clave in cuales or list(CASOS):
            nombre, romper = CASOS[clave]
            await http.post(f"{a.FALSOS}/_reset")
            a.psql(
                "TRUNCATE inbox_messages, outbox_messages, conversation_events, "
                "conversations, customers RESTART IDENTITY CASCADE"
            )
            clientes = [a.Cliente() for _ in range(6)]
            t0 = time.time()

            aviso_arm_ok = len(clientes)
            fantasmas = 0
            if clave == "arm":
                resultados, aviso_arm_ok, fantasmas = await _correr_arm_caido(http, clientes)
            else:

                async def uno(c: Any, i: int) -> bool:
                    await asyncio.sleep(i * 0.4)
                    return await _comprar(http, c, plazo=150.0)

                tareas = [asyncio.create_task(uno(c, i)) for i, c in enumerate(clientes)]
                await asyncio.sleep(1.0)
                await romper(http)
                resultados = await asyncio.gather(*tareas)

            await asyncio.sleep(1.5)
            reg = await a.registro(http)

            pendientes_db = int(
                a.psql("SELECT count(*) FROM inbox_messages WHERE status = 'pending'") or "0"
            )
            reales_db = int(
                a.psql(
                    "SELECT count(DISTINCT conversation_id) FROM outbox_messages "
                    "WHERE status = 'sent' AND payload_json->>'aviso' IS DISTINCT FROM 'espera'"
                )
                or "0"
            )
            max_avisos = int(
                a.psql(
                    "SELECT COALESCE(MAX(cnt), 0) FROM ("
                    "  SELECT count(*) AS cnt FROM outbox_messages "
                    "  WHERE payload_json->>'aviso' = 'espera' GROUP BY conversation_id"
                    ") sub"
                )
                or "0"
            )
            por_cliente: dict[str, list[str]] = reg.get("pedidos_por_cliente") or {}
            duplicados = sum(max(0, len(cods) - 1) for cods in por_cliente.values())
            pedidos_ok = sum(1 for cods in por_cliente.values() if len(cods) == 1)
            cruces = len(reg.get("cruces") or [])
            contestados = sum(1 for r in resultados if r)

            ok = (
                contestados == len(clientes)
                and reales_db == len(clientes)
                and pendientes_db == 0
                and max_avisos <= 1
                and duplicados == 0
                and pedidos_ok == len(clientes)
                and aviso_arm_ok == len(clientes)
                and fantasmas == 0
                and cruces == 0
            )
            todo_ok = todo_ok and ok
            extra_arm = (
                f" · aviso_caida {aviso_arm_ok}/{len(clientes)} · fantasmas {fantasmas}"
                if clave == "arm"
                else ""
            )
            print(
                f"{'OK' if ok else 'FALLO':<5} {clave:<13} {nombre} · "
                f"contestados {contestados}/{len(clientes)} · reales_db {reales_db}/{len(clientes)} · "
                f"pending {pendientes_db} · max_aviso {max_avisos} · "
                f"pedidos {pedidos_ok} (dup {duplicados}){extra_arm} · cruces {cruces} · "
                f"total {time.time() - t0:.1f}s",
                flush=True,
            )
    return todo_ok
