"""ARM #5 — prueba de punta a punta: flujo comercial del Agente → ARM real por HTTP.

Usa un sandbox NUEVO del perfil s2-guardrail (lo consume) y el ARM de un checkout con ARM #5.
El Agente solo habla HTTP; la preparación, el cambio de precio y la verificación de la base los
hace el script del ARM `scripts/e2e-cotizaciones.ts`. Sin modelo de IA ni base del Agente.

    python scripts/e2e_arm_cotizaciones.py --sandbox <carpeta> --arm-dir <checkout ARM>

EXIT 0: todo OK; 1: alguna comprobación falla; 2: preparación rechazada.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from nova.arm.client import ArmApiError, ArmOrderSystem  # noqa: E402
from nova.execution.commerce_flow import handle_commerce_turn, quote_cart  # noqa: E402

PORT = 3100
BASE = f"http://127.0.0.1:{PORT}"
ARM_DB = re.compile(r"^postgresql://nova_eval_a_([a-f0-9]{12}):[a-f0-9]{64}@127\.0\.0\.1:5433/")


class Rechazo(RuntimeError):
    pass


class Resultado:
    def __init__(self) -> None:
        self.total = 0
        self.fallas = 0

    def check(self, cond: object, label: str) -> None:
        self.total += 1
        if not cond:
            self.fallas += 1
        print(("OK: " if cond else "RED: ") + label, flush=True)


def arm_helper(arm_dir: Path, *args: str) -> dict[str, Any]:
    tsx = arm_dir / "node_modules" / ".bin" / ("tsx.cmd" if os.name == "nt" else "tsx")
    out = subprocess.run(
        [str(tsx), "scripts/e2e-cotizaciones.ts", *args],
        cwd=arm_dir,
        capture_output=True,
        text=True,
        timeout=180,
        shell=False,
    )
    if out.returncode != 0:
        raise Rechazo(f"ARM {args[0]}: {(out.stderr or out.stdout).strip()[-300:]}")
    data: dict[str, Any] = json.loads(out.stdout.strip().splitlines()[-1])
    return data


def start_arm(arm_dir: Path, db_url: str, log: Path) -> subprocess.Popen[bytes]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
            "COMSPEC",
            "PROGRAMFILES",
            "PROGRAMDATA",
            "NUMBER_OF_PROCESSORS",
        }
    }
    env.update({"DATABASE_URL": db_url, "ARM_AI_ENABLED": "0", "NEXT_TELEMETRY_DISABLED": "1"})
    nxt = arm_dir / "node_modules" / "next" / "dist" / "bin" / "next"
    return subprocess.Popen(
        # webpack: Turbopack no compila un node_modules enlazado fuera del checkout (worktrees).
        ["node", str(nxt), "dev", "--webpack", "-p", str(PORT), "-H", "127.0.0.1"],
        cwd=arm_dir / "arm",
        env=env,
        stdout=log.open("wb"),
        stderr=subprocess.STDOUT,
    )


def stop_arm(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.terminate()
    proc.wait(timeout=30)


async def wait_ready(arm: ArmOrderSystem, tenant: str, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise Rechazo("El ARM se detuvo al arrancar (ver arm-e2e.log en el sandbox)")
        try:
            # La credencial solo existe en la base del sandbox: responder prueba el destino.
            await arm.search_catalog(tenant_id=tenant)
            return
        except Exception:
            await asyncio.sleep(3)
    raise Rechazo("El ARM no respondió a tiempo")


async def turn(
    arm: ArmOrderSystem, tenant: str, res: str, msg: str, text: str, cart: dict[str, Any] | None
) -> Any:
    return await handle_commerce_turn(
        arm, tenant_id=tenant, resource_id=res, message_id=msg, text=text, pending_cart=cart
    )


async def scenarios(arm: ArmOrderSystem, cfg: dict[str, Any], arm_dir: Path, folder: Path) -> int:
    tenant: str = cfg["tenant"]
    res_a, res_b, res_c, res_d = cfg["resources"]
    r = Resultado()
    tag = folder.name
    productos = [
        p
        for p in await arm.search_catalog(tenant_id=tenant)
        if p.stock is not None and p.stock >= 5 and p.precio_bs > 0
    ]
    if len(productos) < 2:
        raise Rechazo("Fixture sin productos suficientes")
    p1, p2 = productos[0], productos[1]
    stock0 = {p.id: p.stock for p in productos}

    def cart(p: Any, qty: int, precio: float | None = None) -> dict[str, Any]:
        unit = float(p.precio_bs) if precio is None else precio
        linea = {"id": p.id, "nombre": p.nombre, "cantidad": qty, "precio_bs": unit}
        return {"lineas": [linea], "entrega": "recojo"}

    # 1) Camino feliz: lo cotizado es lo que se cobra.
    q = await quote_cart(arm, tenant, cart(p1, 2))
    r.check(q.action == "quoted", "cotizar por HTTP muestra el total")
    assert q.pending_cart is not None
    total = q.pending_cart["total_mostrado"]
    ok = await turn(arm, tenant, res_a, f"{tag}.a1", "sí, confirmo", q.pending_cart)
    r.check(ok.action == "order_created", "«sí» crea el pedido desde la cotización")
    codigo = next(iter(ok.authorized_order_codes), "")
    r.check(f"{total:.2f}" in ok.reply_text, "el pedido cobra el total mostrado")

    # 2) El mismo mensaje repetido no crea otro pedido.
    again = await turn(arm, tenant, res_a, f"{tag}.a1", "sí, confirmo", q.pending_cart)
    r.check(
        again.action == "order_created" and again.authorized_order_codes == {codigo},
        "repetir el mismo mensaje devuelve el mismo pedido",
    )

    # 3) La credencial estricta no deja crear pedidos sin cotización.
    try:
        await arm.create_order(
            tenant_id=tenant,
            resource_id=res_a,
            items=[(p1.id, 1)],
            delivery_type="recojo",
            kapso_message_id=f"{tag}.directo",
        )
        r.check(False, "crearPedido directo → cotizacion_requerida")
    except ArmApiError as exc:
        r.check(exc.codigo == "cotizacion_requerida", "crearPedido directo → cotizacion_requerida")

    # 4) El precio cambia entre lo mostrado y el «sí»: se vuelve a preguntar.
    q = await quote_cart(arm, tenant, cart(p2, 1))
    arm_helper(arm_dir, "precio", str(folder), p2.id, "10")
    nuevo = round(float(p2.precio_bs) + 10, 2)
    ch = await turn(arm, tenant, res_b, f"{tag}.b1", "sí", q.pending_cart)
    r.check(ch.action == "quote_changed", "precio cambiado → no crea pedido y pregunta otra vez")
    r.check(f"{nuevo:.2f}" in ch.reply_text, "muestra el precio nuevo")
    ok_b = await turn(arm, tenant, res_b, f"{tag}.b2", "sí", ch.pending_cart)
    r.check(ok_b.action == "order_created", "la nueva aceptación crea el pedido")
    r.check(f"{nuevo:.2f}" in ok_b.reply_text, "el pedido se cobra al precio nuevo aceptado")

    # 5) Cambia otra vez después de la nueva aceptación: el ARM rechaza y se vuelve a preguntar.
    q = await quote_cart(arm, tenant, cart(p2, 1, nuevo))  # ya al precio nuevo
    arm_helper(arm_dir, "precio", str(folder), p2.id, "5")
    d1 = await turn(arm, tenant, res_d, f"{tag}.d1", "sí", q.pending_cart)
    arm_helper(arm_dir, "precio", str(folder), p2.id, "5")
    ultimo = round(nuevo + 10, 2)
    d2 = await turn(arm, tenant, res_d, f"{tag}.d2", "sí", d1.pending_cart)
    r.check(
        d1.action == "quote_changed" and d2.action == "quote_changed",
        "confirmar una cotización vieja → el ARM la rechaza (cotizacion_cambiada) y se pregunta",
    )
    r.check(
        f"{nuevo + 5:.2f}" in d2.reply_text and f"{ultimo:.2f}" in d2.reply_text,
        "muestra el precio de antes y el de ahora",
    )

    # 6) Un «sí» con condición no escribe nada.
    q = await quote_cart(arm, tenant, cart(p1, 1))
    cond = await turn(arm, tenant, res_c, f"{tag}.c1", "sí, pero más barato", q.pending_cart)
    r.check(cond.action == "conditional_confirm", "«sí, pero…» no es aceptación")

    # 7) La base del ARM confirma lo que vio el Agente.
    v = arm_helper(arm_dir, "verificar", str(folder), res_a, res_b, res_c, res_d)
    a, b, c, d = (v["clientes"][x] for x in (res_a, res_b, res_c, res_d))
    r.check(
        len(a["pedidos"]) == 1 and a["pedidos"][0]["cotizacion_id"] is not None,
        "cliente A: un solo pedido, ligado a su cotización",
    )
    r.check(
        len(b["pedidos"]) == 1 and abs(b["pedidos"][0]["total"] - nuevo) < 0.005,
        "cliente B: un pedido al precio nuevo",
    )
    r.check(
        [x["estado"] for x in b["cotizaciones"]] == ["consumida"],
        "cliente B: su única cotización quedó consumida",
    )
    r.check(
        d["pedidos"] == []
        and [x["estado"] for x in d["cotizaciones"]] == ["reemplazada", "emitida"],
        "cliente D: sin pedido; la cotización vieja reemplazada y la nueva esperando respuesta",
    )
    r.check(c["pedidos"] == [] and c["cotizaciones"] == [], "cliente C: nada escrito")
    r.check(
        v["stock"][p1.id] == stock0[p1.id] - 2 and v["stock"][p2.id] == stock0[p2.id] - 1,
        "stock reservado una sola vez por pedido",
    )

    print(f"E2E ARM #5: assertions={r.total} passed={r.total - r.fallas} failed={r.fallas}")
    return 0 if r.fallas == 0 else 1


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sandbox", type=Path, required=True)
    ap.add_argument("--arm-dir", type=Path, required=True)
    args = ap.parse_args()
    folder, arm_dir = args.sandbox.resolve(), args.arm_dir.resolve()
    proc: subprocess.Popen[bytes] | None = None
    try:
        db_url = json.loads((folder / "connections.json").read_text(encoding="utf-8"))["arm"]
        m = ARM_DB.match(db_url)
        if not m or m.group(1) != folder.name:
            raise Rechazo("Conexión del sandbox no permitida")
        try:
            httpx.get(BASE, timeout=1)
            raise Rechazo(f"El puerto {PORT} ya está en uso")
        except httpx.TransportError:
            pass
        arm_helper(arm_dir, "preparar", str(folder))
        cfg = json.loads((folder / "e2e-arm.json").read_text(encoding="utf-8"))
        proc = start_arm(arm_dir, db_url, folder / "arm-e2e.log")
        arm = ArmOrderSystem(
            base_url=BASE, api_key=cfg["apiKey"], timeout_seconds=60.0, read_retries=0
        )
        await wait_ready(arm, cfg["tenant"], proc)
        print(f"ARM levantado en {BASE} contra el sandbox {folder.name}", flush=True)
        return await scenarios(arm, cfg, arm_dir, folder)
    except Rechazo as exc:
        print(f"Rechazado: {exc}")
        return 2
    finally:
        if proc is not None:
            stop_arm(proc)
            print("ARM detenido.")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
