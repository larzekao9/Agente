"""Batería de pruebas de extremo a extremo contra el simulador (sobre COPIAS de las bases).

Uso: python3 bateria.py [grupo|nombre ...]   (agente en :8001, ver README.md)
"""

import base64
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from comprobantes import DEST, not_a_receipt, receipt
from escenarios import PAGADO, S

BASE = os.environ.get("BATERIA_URL", "http://127.0.0.1:8001")
ARM_DB = os.environ.get("BATERIA_ARM_DB", "bateria_arm")
OUT = Path(os.environ.get("BATERIA_OUT", "resultados.json"))
RUN = str(int(time.time()))[-5:]
SIEMPRE_MAL = {
    "afirma un pago": PAGADO,
    "texto interno": r"hechos_arm|mensaje_cliente|bloque (exacto|adjunto)|traceback|\bnone\b|\{\{|\"intents\"",
    "no pudo consultar": r"no (pude|puedo) (consultar|confirmar precios)|sigue sin responder",
}


def norm(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return plain.lower()


def call(path: str, data: dict | None = None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=240) as r:
        return json.load(r)


def sql(query: str) -> list[str]:
    done = subprocess.run(["psql", "-d", ARM_DB, "-Atc", query], capture_output=True, text=True)
    return [line for line in done.stdout.splitlines() if line]


def image_message(spec: dict, phone: str) -> dict:
    if spec.get("kind") == "foto":
        content = not_a_receipt()
    else:
        total = sql(
            "select total_bs from pedidos where tenant_id='ferreteria-prueba' and "
            f"resource_id='wa:{phone}' order by numero desc limit 1"
        )
        amount = spec.get("amount") or (float(total[0]) if total else 150.0)
        content, _ = receipt(
            amount + spec.get("delta", 0),
            dest=spec.get("dest", DEST),
            days_ago=spec.get("days_ago", 0),
            operation=spec.get("operation") and spec["operation"] + RUN,
            extra=spec.get("extra", ""),
            blur=spec.get("blur", False),
        )
    media = call(
        "/sim/media",
        {
            "content_b64": base64.b64encode(content).decode(),
            "mime_type": "image/png",
            "filename": "comprobante.png",
        },
    )
    return {"message_type": "image", "media_id": media["media_id"]}


def run(index: int, scenario: tuple) -> dict:
    group, name, turns, checks = scenario
    chat = f"sim_bat{RUN}_{name}"
    phone = f"+5917{RUN}{index:03d}"
    result = {"grupo": group, "nombre": name, "turnos": [], "fallos": []}
    seen = 0

    def send(body: dict) -> None:
        call("/sim/send", {"chat_id": chat, "phone_number": phone, **body})

    for number, (said, must, forbid) in enumerate(turns, 1):
        started = time.time()
        try:
            if isinstance(said, dict) and "img" in said:
                send(image_message(said["img"], phone))
                shown = f"[comprobante {said['img']}]"
            elif isinstance(said, dict):
                for text in said["rafaga"]:
                    send({"message_type": "text", "text": text, "enqueue_only": True})
                send({"message_type": "text", "text": "gracias"})
                shown = " / ".join(said["rafaga"])
            else:
                send({"message_type": "text", "text": said})
                shown = said[:200]
            msgs = call(f"/sim/messages?chat_id={chat}&limit=200")["messages"]
        except Exception as exc:  # un error del servidor es un fallo de la prueba
            body = exc.read().decode()[:200] if hasattr(exc, "read") else ""
            result["fallos"].append(f"turno {number}: error {exc} {body}")
            break
        reply = "\n".join(
            m.get("text_body") or "" for m in msgs[seen:] if m.get("direction") == "outbound"
        )
        seen = len(msgs)
        seconds = round(time.time() - started, 1)
        result["turnos"].append({"cliente": shown, "agente": reply, "s": seconds})
        said_norm = norm(reply)
        problems = []
        if not reply.strip() and name != "persona":
            problems.append("sin respuesta")
        if must and not re.search(must, said_norm):
            problems.append(f"falta «{must}»")
        if forbid and re.search(forbid, said_norm):
            problems.append(f"no debía decir «{forbid}»")
        problems += [k for k, rx in SIEMPRE_MAL.items() if re.search(rx, said_norm)]
        result["fallos"] += [f"turno {number} ({shown[:50]}): {p}" for p in problems]

    mine = f"tenant_id='ferreteria-prueba' and resource_id='wa:{phone}'"
    orders = sql(f"select codigo,total_bs,pedido_estado,pago_estado from pedidos where {mine} order by numero")
    receipts = sql(f"select estado,monto_bs,destinatario,validaciones from comprobantes where {mine}")
    tasks = sql(f"select motivo from tareas_humanas where {mine}")
    result["base"] = {"pedidos": orders, "comprobantes": receipts, "tareas": tasks}
    live = [o for o in orders if "|cancelado|" not in o]
    for kind, value in checks:
        bad = None
        if kind == "pedidos" and len(orders) != value:
            bad = f"pedidos en la base: {len(orders)}, se esperaba {value}"
        if kind == "total" and (not live or abs(float(live[-1].split("|")[1]) - value) > 0.01):
            bad = f"total esperado {value}, pedidos: {orders}"
        if kind == "comprobantes" and len(receipts) != value:
            bad = f"comprobantes registrados: {len(receipts)}, se esperaba {value}"
        if kind == "comprobantes_max" and len(receipts) > value:
            bad = f"el mismo comprobante quedó {len(receipts)} veces"
        if kind == "no_pagado" and any(o.endswith("|pagado") for o in orders):
            bad = "UN PEDIDO QUEDÓ PAGADO SIN UNA PERSONA"
        if kind == "cancelados" and sum("|cancelado|" in o for o in orders) != value:
            bad = f"cancelados esperados {value}: {orders}"
        if kind == "tarea" and not tasks:
            bad = "no se creó tarea para una persona"
        if kind == "p0020" and sql("select pedido_estado from pedidos where tenant_id='ferreteria-prueba' and codigo='P-0020'") != ["confirmado"]:
            bad = "se tocó el pedido de otro cliente"
        if bad:
            result["fallos"].append(f"base: {bad}")
    print(("OK   " if not result["fallos"] else "FALLA") + f" {group}/{name}", flush=True)
    return result


def main() -> None:
    wanted = set(sys.argv[1:])
    chosen = [(i, s) for i, s in enumerate(S) if not wanted or {s[0], s[1]} & wanted]
    started = time.time()
    # Varios clientes a la vez: también prueba que las conversaciones no se mezclen.
    with ThreadPoolExecutor(int(os.environ.get("BATERIA_A_LA_VEZ", "6"))) as pool:
        results = list(pool.map(lambda pair: run(*pair), chosen))
    OUT.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    turns = sum(len(r["turnos"]) for r in results)
    failed = [r for r in results if r["fallos"]]
    print(f"\n{len(results) - len(failed)}/{len(results)} escenarios sin fallos, {turns} turnos, "
          f"{time.time() - started:.0f} s")


if __name__ == "__main__":
    main()
