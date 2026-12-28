"""Simulacros de caída para tienda física + ARM (incluye ARM caído)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import aguante as a
import httpx


async def ia_caida(h: httpx.AsyncClient) -> None:
    await a.modo(h, ia="503")
    await asyncio.sleep(5)
    await a.modo(h, ia="ok")


async def ia_principal(h: httpx.AsyncClient) -> None:
    await a.modo(h, ia="principal")
    await asyncio.sleep(5)
    await a.modo(h, ia="ok")


async def ia_sin_saldo(h: httpx.AsyncClient) -> None:
    await a.modo(h, ia="401")
    await asyncio.sleep(5)
    await a.modo(h, ia="ok")


async def kapso_caido(h: httpx.AsyncClient) -> None:
    await a.modo(h, kapso="503")
    await asyncio.sleep(5)
    await a.modo(h, kapso="ok")


async def arm_caido(h: httpx.AsyncClient) -> None:
    """ARM devuelve 503 durante el turno y luego vuelve."""
    await a.modo(h, arm="503")
    await asyncio.sleep(5)
    await a.modo(h, arm="ok")


async def agente_muerto(_: httpx.AsyncClient) -> None:
    import sys

    principal = sys.modules["__main__"]
    principal.PROCESOS["agente"].kill()
    principal.PROCESOS["agente"].wait()
    await asyncio.sleep(2)
    principal.prender("agente")
    await principal.esperar(f"{principal.AGENTE}/health")


CASOS: dict[str, tuple[str, Callable[[httpx.AsyncClient], Awaitable[None]]]] = {
    "ia": ("La IA contesta 503", ia_caida),
    "ia_principal": ("Falla solo el modelo principal", ia_principal),
    "saldo": ("La IA rechaza la clave (401)", ia_sin_saldo),
    "kapso": ("Kapso caído (503)", kapso_caido),
    "arm": ("ARM caído (503)", arm_caido),
    "agente": ("El agente se reinicia de golpe", agente_muerto),
}


async def caidas(cuales: list[str]) -> bool:
    """Ejecuta los simulacros pedidos; devuelve True si todos cumplen las reglas."""
    todo_ok = True
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=200)) as http:
        for clave in cuales or list(CASOS):
            nombre, romper = CASOS[clave]
            await http.post(f"{a.FALSOS}/_reset")
            clientes = [a.Cliente() for _ in range(10)]
            t0 = time.time()

            async def uno(c: a.Cliente, i: int) -> bool:
                await asyncio.sleep(i * 0.25)
                return await c.dice(http, f"Hola {c.mia}, quiero una plancha")

            envios = [asyncio.create_task(uno(c, i)) for i, c in enumerate(clientes)]
            await asyncio.sleep(0.8)
            await romper(http)
            await asyncio.gather(*envios)

            # Esperar a que todos reciban respuesta (máx 45 s tras recuperación)
            deadline = time.time() + 45
            reg: dict[str, object] = {}
            contestados = 0
            while time.time() < deadline:
                reg = await a.registro(http)
                por_tel = {s["para"] for s in reg["salientes"]}  # type: ignore[index]
                contestados = sum(1 for c in clientes if c.tel in por_tel)
                if contestados == len(clientes):
                    break
                await asyncio.sleep(0.5)

            cruces = len(reg.get("cruces") or [])  # type: ignore[arg-type]
            ok = contestados == len(clientes) and cruces == 0
            todo_ok = todo_ok and ok
            print(
                f"{'OK' if ok else 'FALLO':<5} {clave:<13} {nombre} · "
                f"contestados {contestados}/{len(clientes)} · cruces {cruces} · "
                f"total {time.time() - t0:.1f}s",
                flush=True,
            )
    return todo_ok
