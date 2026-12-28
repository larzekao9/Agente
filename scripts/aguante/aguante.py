"""Prueba de carga y los 8 simulacros contra el agente real con PostgreSQL temporal propio.

Uso:
    uv run python scripts/aguante/aguante.py carga 30 100
    uv run python scripts/aguante/aguante.py caidas [casos...]
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import random
import shutil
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
PG_DATA = SALIDA / "pgdata"
PG_SOCK = SALIDA / "pgsock"
PG_PORT = 54341
PG_BASE_URL = f"postgresql://127.0.0.1:{PG_PORT}"
BASE = f"{PG_BASE_URL}/fusion_aguante"
AGENTE, FALSOS = "http://127.0.0.1:8100", "http://127.0.0.1:8200"
SECRETO = "secreto-de-carga"
MAX_ESPERA_CARGA_SEG = 15.0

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
    "ANTHROPIC_TIMEOUT_SECONDS": "6",
    "ANTHROPIC_MAX_CONCURRENT": "6",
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
    "DB_POOL_MAX": "14",
    "TURNOS_A_LA_VEZ": "10",
    "MESSAGE_WAIT_SECONDS": "0",
    "RECUPERAR_CADA_SEGUNDOS": "3",
    "OUTBOX_WORKER_SECONDS": "2",
    "SEGUIMIENTO_HORAS": "0",
    "PYTHONPATH": str(RAIZ / "src"),
}
PROCESOS: dict[str, subprocess.Popen[bytes]] = {}


def _pg_env() -> dict[str, str]:
    return {**os.environ, "LC_ALL": "C", "LANG": "C"}


def verificar_puertos_libres() -> None:
    """Nunca mata procesos ajenos: si un puerto está ocupado, se detiene y avisa."""
    for puerto in (8100, 8200, PG_PORT):
        r = subprocess.run(
            ["lsof", f"-tiTCP:{puerto}", "-sTCP:LISTEN"], capture_output=True, text=True
        )
        pids = r.stdout.split()
        if pids:
            raise SystemExit(
                f"Puerto {puerto} ocupado (PID {', '.join(pids)}). "
                "Libéralo antes de correr el simulacro."
            )


def iniciar_pg_temporal() -> None:
    PG_SOCK.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "pg_ctl",
            "-D",
            str(PG_DATA),
            "-w",
            "-l",
            str(SALIDA / "pg.log"),
            "-o",
            f"-p {PG_PORT} -h 127.0.0.1 -k {PG_SOCK}",
            "start",
        ],
        env=_pg_env(),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def detener_pg_temporal(*, inmediato: bool = False) -> None:
    if not (PG_DATA / "postmaster.pid").exists():
        return
    modo = "immediate" if inmediato else "fast"
    subprocess.run(
        ["pg_ctl", "-D", str(PG_DATA), "-m", modo, "-w", "stop"],
        env=_pg_env(),
        capture_output=True,
    )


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
    detener_pg_temporal(inmediato=False)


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
    verificar_puertos_libres()
    if SALIDA.exists():
        shutil.rmtree(SALIDA)
    SALIDA.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["initdb", "-D", str(PG_DATA), "--auth=trust", "--no-locale", "--encoding=UTF8"],
        env=_pg_env(),
        check=True,
        capture_output=True,
    )
    iniciar_pg_temporal()
    psql("CREATE DATABASE fusion_aguante", f"{PG_BASE_URL}/postgres")
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=RAIZ,
        env=ENTORNO,
        check=True,
        capture_output=True,
    )
    psql("INSERT INTO tenants (tenant_id, name) VALUES ('prueba', 'Casa Electro Prueba')")
    prender("falsos")
    prender("agente")
    await esperar(f"{FALSOS}/_registro")
    await esperar(f"{AGENTE}/health")


class Cliente:
    def __init__(self) -> None:
        self.tel = f"5917{random.randint(1000000, 9999999)}"
        self.mia, self.chat = palabra(self.tel), f"conv-{uuid.uuid4().hex[:12]}"
        self.ultimo_envio: float = 0.0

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
        self.ultimo_envio = time.time()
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
            await asyncio.gather(*(c.dice(http, f"Hola {c.mia}, busco plancha") for c in clientes))

            deadline = time.time() + 45
            reg: dict[str, Any] = {}
            contestados = 0
            while time.time() < deadline:
                reg = await registro(http)
                reales = [
                    s
                    for s in reg["salientes"]
                    if "tenemos una demora" not in str(s.get("texto") or "").lower()
                ]
                por_tel = Counter(s["para"] for s in reales)
                contestados = sum(1 for c in clientes if por_tel[c.tel] >= 1)
                if contestados == n:
                    break
                await asyncio.sleep(0.2)

            reales = [
                s
                for s in reg["salientes"]
                if "tenemos una demora" not in str(s.get("texto") or "").lower()
            ]
            por_tel = Counter(s["para"] for s in reales)
            primer_tiempo: dict[str, float] = {}
            for s in reales:
                primer_tiempo.setdefault(s["para"], float(s["en"]))
            esperas = [
                primer_tiempo[c.tel] - c.ultimo_envio for c in clientes if c.tel in primer_tiempo
            ]
            peor_espera = max(esperas) if esperas else 999.0
            repetidos = sum(max(0, por_tel[c.tel] - 1) for c in clientes)
            cruces = len(reg["cruces"])
            pendientes = int(
                psql("SELECT count(*) FROM inbox_messages WHERE status = 'pending'") or "0"
            )
            conns = psql(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = 'fusion_aguante'",
                f"{PG_BASE_URL}/postgres",
            )
            log_txt = (SALIDA / "agente.log").read_text(errors="ignore")
            err_ckpt = log_txt.count("checkpoint_migrations_pkey")
            rescates = log_txt.count("mensajes_rescatados")

            ok = (
                contestados == n
                and pendientes == 0
                and repetidos == 0
                and cruces == 0
                and peor_espera <= MAX_ESPERA_CARGA_SEG
                and err_ckpt == 0
                and rescates == 0
            )
            todo_ok = todo_ok and ok
            print(
                f"{'OK' if ok else 'FALLO':<5} carga={n:<3} · contestados {contestados}/{n} · "
                f"pending {pendientes} · peor_espera {peor_espera:.2f}s · repetidos {repetidos} · "
                f"cruces {cruces} · conns_pg={conns} · ckpt_err={err_ckpt} · rescates={rescates} · "
                f"total {time.time() - t0:.1f}s",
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
