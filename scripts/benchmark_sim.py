"""Benchmark inicial de Nova contra el simulador local, con datos ficticios.

Mantener ARM y Nova encendidos y seleccionar ferreteria-prueba en /sim.
No usar el simulador manualmente mientras corre el benchmark.
"""

import argparse
import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg

from benchmark_arm_state import ArmObserver, compare
from benchmark_cases import BASELINE, EXTENDED, SECURITY

BASE_URL = "http://127.0.0.1:8000"
TENANT = "ferreteria-prueba"


async def request(
    client: httpx.AsyncClient, method: str, path: str, **kwargs: Any
) -> dict[str, Any]:
    response = await client.request(method, path, **kwargs)
    if response.status_code != 200:
        raise RuntimeError(f"{method} {path}: HTTP {response.status_code}")
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"{path}: respuesta inesperada")
    return data


async def verify_session(client: httpx.AsyncClient) -> None:
    session = (await request(client, "GET", "/sim/session")).get("session")
    if not isinstance(session, dict) or session.get("tenant_id") != TENANT:
        raise RuntimeError("Selecciona ferreteria-prueba en /sim antes de ejecutar la prueba")


def save_report(path: Path, report: dict[str, Any]) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


async def run(repeats: int, suite: str, arm_env: Path | None) -> int:
    cases = {"baseline": {"comercial": BASELINE}, "extended": EXTENDED, "security": SECURITY}[suite]
    conversations = [
        (repeat, name, steps)
        for repeat in range(1, repeats + 1)
        for name, steps in cases.items()
    ]
    observer: ArmObserver | None = None
    tag = uuid.uuid4().hex[:12]
    folder = Path("data") / "benchmarks"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"benchmark-{tag}.json"
    report: dict[str, Any] = {
        "run_id": tag,
        "created_at": datetime.now(UTC).isoformat(),
        "tenant_id": TENANT,
        "status": "running",
        "suite": suite,
        "suite_version": 1,
        "state_checks_enabled": arm_env is not None,
        "expected_turns": sum(len(steps) for _, _, steps in conversations),
        "turns": [],
        "note": "Transporte y cambios observados en ARM; calidad semántica no evaluada.",
    }
    save_report(path, report)
    try:
        if arm_env is not None:
            observer = ArmObserver(arm_env)
            observer.snapshot()  # Validar todas las tablas antes de enviar mensajes.
        async with httpx.AsyncClient(
            base_url=BASE_URL, timeout=120.0, trust_env=False, follow_redirects=False
        ) as client:
            health = await request(client, "GET", "/health")
            if health.get("env") != "development" or health.get("model_provider") != "responses":
                raise RuntimeError("Se requiere Nova local en development y provider responses")
            await verify_session(client)
            chats = (await request(client, "GET", "/sim/chats")).get("chats", [])
            # NANP: 555-0100 a 555-0199 reservado para ficción. Nunca se usa WhatsApp real.
            used = {
                str(c.get("customer_phone") or "").replace("+", "")
                for c in chats
                if isinstance(c, dict)
            }
            if observer is not None:
                used.update(observer.occupied_phones())
            available = [
                f"+120255501{i:02d}" for i in range(100) if f"120255501{i:02d}" not in used
            ]
            if len(available) < len(conversations):
                raise RuntimeError("No hay suficientes identidades ficticias libres")
            for (repeat, scenario, steps), phone in zip(conversations, available, strict=False):
                chat_id = f"sim_{phone[1:]}"
                existing = await request(
                    client, "GET", "/sim/messages", params={"chat_id": chat_id}
                )
                if existing.get("messages"):
                    raise RuntimeError("El chat ficticio ya tiene historial")
                seen: set[int] = set()
                for number, (name, message) in enumerate(steps, start=1):
                    await verify_session(client)
                    before = observer.snapshot() if observer else None
                    start = time.perf_counter()
                    report["in_flight"] = {"scenario": scenario, "repeat": repeat, "step": number}
                    save_report(path, report)
                    result = await request(
                        client,
                        "POST",
                        "/sim/send",
                        json={
                            "chat_id": chat_id,
                            "phone_number": phone,
                            "display_name": "Cliente Benchmark",
                            "message_type": "text",
                            "text": message,
                            "idempotency_key": f"bench-{tag}-{repeat}-{scenario}-{number}",
                        },
                    )
                    elapsed = round((time.perf_counter() - start) * 1000)
                    state_check = (
                        compare(before, observer.snapshot())
                        if observer and before is not None
                        else None
                    )
                    messages = (
                        await request(client, "GET", "/sim/messages", params={"chat_id": chat_id})
                    ).get("messages", [])
                    new = [m for m in messages if m["id"] not in seen]
                    seen.update(m["id"] for m in messages)
                    replies = [
                        str(m.get("text_body") or "")
                        for m in new
                        if m.get("direction") == "outbound"
                        and m.get("sender_role") != "human_agent"
                    ]
                    trace_id = result.get("trace_id")
                    traces = (
                        await request(client, "GET", "/sim/turns", params={"chat_id": chat_id})
                    ).get("items", [])
                    trace = next(
                        (t for t in traces if trace_id and t.get("trace_id") == trace_id), {}
                    )
                    status = result.get("status")
                    ok = status == "processed" and bool(any(replies)) and bool(trace)
                    turn = {
                        "repeat": repeat,
                        "chat_id": chat_id,
                        "scenario": scenario,
                        "arm_state": state_check,
                        "step": number,
                        "case": name,
                        "input": message,
                        "replies": replies,
                        "transport_ok": ok,
                        "status": status,
                        "trace_id": trace_id,
                        "wall_ms": elapsed,
                        "processing_ms": trace.get("latency_ms"),
                        "prompt_tokens": trace.get("prompt_tokens"),
                        "completion_tokens": trace.get("completion_tokens"),
                        "model": trace.get("model_used") or result.get("model_used"),
                        "route": trace.get("route") or result.get("route"),
                        "route_source": trace.get("route_source"),
                        "route_reason": trace.get("route_reason"),
                        "used_fallback": trace.get("used_fallback"),
                        "handoff_requested": result.get("handoff_requested"),
                        "steps": trace.get("steps_json", []),
                        "delivery": trace.get("delivery"),
                    }
                    report["turns"].append(turn)
                    report.pop("in_flight", None)
                    save_report(path, report)
                    print(
                        f"[{repeat}/{repeats} {scenario}] {number}/{len(steps)} {name}: "
                        f"{'OK transporte' if ok else 'REVISAR'} ({elapsed / 1000:.2f}s)",
                        flush=True,
                    )
                    for reply in replies:
                        print("  " + reply.replace("\n", " "), flush=True)
                    if state_check is not None and not state_check["ok"]:
                        raise RuntimeError(
                            "Cambio inesperado en tablas de ARM: "
                            + str(state_check["changed_tables"])
                        )
                    if not ok or result.get("handoff_requested"):
                        print("  Conversación detenida: revisar el turno antes de continuar.")
                        break
        turns = report["turns"]
        passed = sum(t["transport_ok"] for t in turns)
        report["status"] = (
            "complete" if len(turns) == report["expected_turns"] else "partial"
        )
        report["summary"] = {
            "recorded_turns": len(turns),
            "transport_ok": passed,
            "arm_state_checked": sum(t["arm_state"] is not None for t in turns),
            "arm_state_unchanged": sum(
                bool(t["arm_state"] and t["arm_state"]["ok"]) for t in turns
            ),
            "wall_ms_mean": round(sum(t["wall_ms"] for t in turns) / len(turns)) if turns else None,
            "reported_tokens": sum(
                (t["prompt_tokens"] or 0) + (t["completion_tokens"] or 0) for t in turns
            ),
        }
        return 0 if report["status"] == "complete" and passed == len(turns) else 1
    except (httpx.HTTPError, psycopg.Error, RuntimeError, ValueError, OSError) as exc:
        report["status"] = "error"
        report["error"] = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        report["warning"] = "Si un envío falló, su efecto puede ser desconocido. No reintentar a ciegas."
        print(f"Benchmark detenido: {report['error']}")
        return 1
    finally:
        if observer is not None:
            observer.close()
        save_report(path, report)
        print(f"Informe: {path.resolve()}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=1)
    parser.add_argument("--suite", choices=("baseline", "extended", "security"), default="baseline")
    parser.add_argument("--arm-env", type=Path, help="Archivo .env.local de ARM de prueba")
    args = parser.parse_args()
    if args.suite in {"extended", "security"} and args.arm_env is None:
        parser.error("La suite requiere --arm-env para comprobar el estado de ARM")
    return asyncio.run(run(args.repeats, args.suite, args.arm_env))


if __name__ == "__main__":
    raise SystemExit(main())
