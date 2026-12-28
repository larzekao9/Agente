"""Prueba de carga y simulacros contra el agente real con ARM, Claude y Kapso falsos.

Uso:
    uv run python scripts/aguante/aguante.py carga 30 100
    uv run python scripts/aguante/aguante.py caidas
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import random
import signal
import subprocess
import sys
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from falsos import palabra

AQUI = Path(__file__).parent
RAIZ = AQUI.parents[1]
SALIDA = Path(os.environ.get("AGUANTE_DIR", "/tmp/aguante-fusion"))
PG = os.environ.get("AGUANTE_PG", "postgresql://localhost:5432")
BASE = f"{PG}/fusion_aguante"
AGENTE, FALSOS = "http://127.0.0.1:8100", "http://127.0.0.1:8200"
SECRETO = "secreto-de-carga"

ENTORNO = {
    "PATH": os.environ["PATH"],
    "HOME": os.environ["HOME"],
    "TZ": "America/La_Paz",
    "NOVA_ENV": "production",
    "NOVA_DEFAULT_TENANT_ID": "prueba",
    "DATABASE_URL": BASE,
    "DATABASE_TEST_URL": BASE,
    "MODEL_PROVIDER": "anthropic",
    "AGENT_MODE": "herramientas",
    "MEMORIA_VECTORIAL": "false",
    "ANTHROPIC_API_KEY": "falsa",
    "ANTHROPIC_BASE_URL": FALSOS,
    "ANTHROPIC_MODEL": "claude-haiku-5-5",
    "ANTHROPIC_MODEL_RESPALDO": "claude-sonnet-5",
    "ANTHROPIC_API_KEY_RESPALDO": "falsa-respaldo",
    "ANTHROPIC_BASE_URL_RESPALDO": FALSOS,
    "KAPSO_API_BASE_URL": FALSOS,
    "KAPSO_API_KEY": "falsa",
    "KAPSO_WEBHOOK_SECRET": SECRETO,
    "KAPSO_PHONE_NUMBER_ID": "111",
    "ARM_API_BASE_URL": FALSOS,
    "ARM_API_KEY": "falsa-arm",
    "ARM_EVENTS_SECRET": "secreto-arm",
    "ARM_AVISAR_BANDEJA": "false",
    "STORAGE_BACKEND": "local",
    "STORAGE_LOCAL_DIR": str(SALIDA / "comprobantes"),
    "DB_POOL_MAX": "12",
    "TURNOS_A_LA_VEZ": "8",
    "MESSAGE_WAIT_SECONDS": "0",
    "RECUPERAR_CADA_SEGUNDOS": "3",
    "OUTBOX_WORKER_SECONDS": "2",
    "SEGUIMIENTO_HORAS": "0",
    "PYTHONPATH": str(RAIZ / "src"),
}
PROCESOS: dict[str, subprocess.Popen[bytes]] = {}


def psql(consulta: str, base: str = BASE) -> str:
    r = subprocess.run(["psql", base, "-qtAX", "-c", consulta], capture_output=True, text=True)
    return r.stdout.strip() or r.stderr.strip()


def prender(nombre: str) -> None:
    SALIDA.mkdir(parents=True, exist_ok=True)
    args = {
        "falsos": ["falsos:app", "--port", "8200", "--app-dir", str(AQUI), "--log-level", "error"],
        "agente": ["nova.main:app", "--port", "8100", "--no-access-log"],
    }[nombre]
    registro_log = (SALIDA / f"{nombre}.log").open("ab")
    PROCESOS[nombre] = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", *args],
        cwd=RAIZ,
        env=ENTORNO,
        stdout=registro_log,
        stderr=registro_log,
    )


def apagar() -> None:
    for proc in list(PROCESOS.values()):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    PROCESOS.clear()


async def esperar(url: str, seg: float = 30) -> None:
    async with httpx.AsyncClient(timeout=2) as c:
        for _ in range(int(seg * 5)):
            try:
                if (await c.get(url)).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    raise SystemExit(f"no respondió {url}")


async def preparar() -> None:
    for puerto in (8100, 8200):
        r = subprocess.run(
            ["lsof", f"-tiTCP:{puerto}", "-sTCP:LISTEN"], capture_output=True, text=True
        )
        for pid in r.stdout.split():
            os.kill(int(pid), signal.SIGTERM)
    await asyncio.sleep(0.5)
    psql("DROP DATABASE IF EXISTS fusion_aguante WITH (FORCE)", f"{PG}/postgres")
    psql("CREATE DATABASE fusion_aguante", f"{PG}/postgres")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=RAIZ,
        env=ENTORNO,
        check=True,
        capture_output=True,
    )
    psql("INSERT INTO tenants (tenant_id, name) VALUES ('prueba', 'Casa Electro Prueba')")
    SALIDA.mkdir(parents=True, exist_ok=True)
    for f in ("falsos.log", "agente.log"):
        (SALIDA / f).unlink(missing_ok=True)
    prender("falsos")
    prender("agente")
    await esperar(f"{FALSOS}/_registro")
    await esperar(f"{AGENTE}/health")


class Cliente:
    def __init__(self) -> None:
        self.tel = f"5917{random.randint(1000000, 9999999)}"
        self.mia, self.chat = palabra(self.tel), f"conv-{uuid.uuid4().hex[:12]}"

    def mensaje(self, dicho: str) -> dict[str, Any]:
        return {
            "id": f"wamid.in.{uuid.uuid4().hex}",
            "type": "text",
            "from": self.tel,
            "timestamp": str(int(time.time())),
            "text": {"body": dicho},
            "kapso": {
                "direction": "inbound",
                "whatsapp_conversation_id": self.chat,
                "phone_number": self.tel,
            },
        }

    async def dice(self, http: httpx.AsyncClient, dicho: str, reintentos: int = 3) -> bool:
        mensaje = self.mensaje(dicho)
        await http.post(f"{FALSOS}/_recibido", json=mensaje)
        cuerpo = json.dumps(
            {
                "message": mensaje,
                "phone_number_id": "111",
                "conversation": {"id": self.chat, "phone_number": self.tel},
            }
        ).encode()
        cabeceras = {
            "X-Webhook-Signature": hmac.new(SECRETO.encode(), cuerpo, hashlib.sha256).hexdigest(),
            "X-Idempotency-Key": uuid.uuid4().hex,
            "Content-Type": "application/json",
        }
        for n in range(reintentos + 1):
            try:
                r = await http.post(
                    f"{AGENTE}/webhooks/kapso", content=cuerpo, headers=cabeceras, timeout=10
                )
                if r.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            if n < reintentos:
                await asyncio.sleep(1.5 * (n + 1))
        return False


async def registro(http: httpx.AsyncClient) -> dict[str, Any]:
    r = await http.get(f"{FALSOS}/_registro", timeout=30)
    return dict(r.json())


async def modo(http: httpx.AsyncClient, **cambios: Any) -> None:
    await http.post(f"{FALSOS}/_modo", json=cambios)


async def correr_carga(tandas: list[int]) -> bool:
    todo_ok = True
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=200)) as http:
        for n in tandas:
            await http.post(f"{FALSOS}/_reset")
            clientes = [Cliente() for _ in range(n)]
            t0 = time.time()
            await asyncio.gather(*(c.dice(http, f"Hola {c.mia}, quiero plancha") for c in clientes))

            deadline = time.time() + 60
            reg: dict[str, Any] = {}
            contestados = 0
            while time.time() < deadline:
                reg = await registro(http)
                por_tel = Counter(s["para"] for s in reg["salientes"])
                contestados = sum(1 for c in clientes if por_tel[c.tel] >= 1)
                if contestados == n:
                    break
                await asyncio.sleep(0.3)

            por_tel = Counter(s["para"] for s in reg["salientes"])
            repetidos = sum(max(0, por_tel[c.tel] - 1) for c in clientes)
            cruces = len(reg["cruces"])
            conns = psql(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = 'fusion_aguante'",
                f"{PG}/postgres",
            )
            ok = contestados == n and repetidos == 0 and cruces == 0
            todo_ok = todo_ok and ok
            print(
                f"{'OK' if ok else 'FALLO':<5} carga={n:<3} · contestados {contestados}/{n} · "
                f"repetidos {repetidos} · cruces {cruces} · conns_pg={conns} · "
                f"ia_max={reg['cuenta']['ia_max']} · total {time.time() - t0:.1f}s",
                flush=True,
            )
    return todo_ok


async def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Uso: aguante.py carga 30 100 | caidas [casos...]")
    cmd = sys.argv[1]
    await preparar()
    try:
        if cmd == "carga":
            tandas = [int(x) for x in sys.argv[2:]] or [30, 100]
            ok = await correr_carga(tandas)
        elif cmd == "caidas":
            import caidas as mod_caidas

            ok = await mod_caidas.caidas(sys.argv[2:])
        else:
            raise SystemExit(f"Comando desconocido: {cmd}")
    finally:
        apagar()
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
