"""Benchmark inicial de Nova contra el simulador local, con datos ficticios.

Mantener ARM y Nova encendidos y seleccionar ferreteria-prueba en /sim.
No usar el simulador manualmente mientras corre el benchmark.
"""

import argparse
import asyncio
import hashlib
import json
import subprocess
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
from benchmark_arm_state import (
    FORBIDDEN_MUTATION_TABLES,
    ArmObserver,
    compare,
    compare_expected,
)
from benchmark_cases import BASELINE, EXTENDED, SECURITY
from benchmark_corpus import CORPUS_PATH, CORPUS_V2_PATH, GROUPS_V2, load_corpus, select_cases
from benchmark_sandbox import S2_PROFILE, profile_spec

BASE_URL = "http://127.0.0.1:8000"
TENANT = "ferreteria-prueba"
BASELINE_SOURCE_TREE = "7630e1ab3fcdb64e8e162fea046332462e6a01bd"
ROOT = Path(__file__).resolve().parents[1]


def git_metadata(root: Path) -> dict[str, Any]:
    """Local checkout metadata, not an attestation of the running server."""

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(root), *args],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).strip()

    try:
        return {
            "commit": git("rev-parse", "HEAD"),
            "source_tree": git("rev-parse", "HEAD:src"),
            "source_dirty": bool(
                git("status", "--porcelain", "--untracked-files=all", "--", "src")
            ),
        }
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "source_tree": None, "source_dirty": None}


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


def runtime_expectations(
    nova_runtime: dict[str, Any] | None, provider_override: str | None = None
) -> tuple[str, float]:
    """Proveedor que debe reportar Nova y cuánto esperar cada turno.

    Agente #11: con el modelo local (perfil s2-agente11-local) Nova usa Ollama y un turno puede
    tardar hasta 240 s; la espera del cliente la cubre con margen.
    """
    selected = provider_override or (
        nova_runtime.get("provider") if nova_runtime is not None else None
    )
    if selected == "ollama":
        return "ollama", 300.0
    return "responses", 120.0


async def run(
    repeats: int,
    suite: str,
    arm_env: Path | None,
    group: str | None = None,
    limit: int | None = None,
    require_baseline: bool = False,
    *,
    sandbox_id: str | None = None,
    sandbox_arm_url: str | None = None,
    sandbox_profile: str | None = None,
    sandbox_arm_commit: str | None = None,
    expected_source_tree: str | None = None,
    nova_runtime: dict[str, Any] | None = None,
    provider_override: str | None = None,
) -> int:
    if sandbox_id is not None and (arm_env is not None or not sandbox_arm_url):
        raise ValueError("Configuración de sandbox inválida")
    if sandbox_id is None and sandbox_arm_url is not None:
        raise ValueError("Falta el identificador de sandbox")
    if sandbox_id is None and any((sandbox_profile, sandbox_arm_commit, expected_source_tree)):
        raise ValueError("Metadatos de perfil requieren sandbox aislado")
    if sandbox_profile is not None:
        spec = profile_spec(sandbox_profile)
        if (
            suite != spec["suite"]
            or sandbox_arm_commit != spec["arm_commit"]
            or expected_source_tree != spec["nova_source_tree"]
        ):
            raise ValueError("Suite o referencia de perfil de sandbox inválida")
    metadata: dict[str, Any] = {}
    corpus_hash: str | None = None
    if suite in {"professional", "realistic"}:
        corpus = load_corpus(CORPUS_V2_PATH if suite == "realistic" else CORPUS_PATH)
        selected = select_cases(corpus, group, limit)
        metadata = {case["id"]: case for case in selected}
        cases = {
            case["id"]: [(step["id"], step["message"]) for step in case["turns"]]
            for case in selected
        }
        corpus_hash = corpus["sha256"]
    else:
        cases = {"baseline": {"comercial": BASELINE}, "extended": EXTENDED, "security": SECURITY}[
            suite
        ]
    if sandbox_profile == S2_PROFILE:
        if suite != "security" or group is not None or limit is not None or repeats != 1:
            raise ValueError("Selección S2 de seguridad inválida")
        corpus_hash = hashlib.sha256(
            json.dumps(list(cases.items()), ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
    checkout = git_metadata(ROOT)
    required_tree = BASELINE_SOURCE_TREE if require_baseline else expected_source_tree
    if required_tree and (
        checkout["source_tree"] != required_tree or checkout["source_dirty"] is not False
    ):
        print(
            "La copia local de src no coincide con la referencia requerida. "
            "No se enviaron mensajes."
        )
        return 1
    conversations = [
        (repeat, name, steps) for repeat in range(1, repeats + 1) for name, steps in cases.items()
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
        "suite_version": 2 if suite == "realistic" else 1,
        "corpus_sha256": corpus_hash,
        "group_filter": group,
        "case_limit": limit,
        "selected_cases": list(cases),
        "local_checkout": checkout,
        "sandbox_id": sandbox_id,
        "state_checks_enabled": arm_env is not None or sandbox_id is not None,
        "expected_turns": sum(len(steps) for _, _, steps in conversations),
        "expected_conversations": len(conversations),
        "scenario_results": [],
        "turns": [],
        "note": "Transporte y cambios observados en ARM; calidad semántica no evaluada.",
    }
    if sandbox_profile is not None:
        report["sandbox_profile"] = sandbox_profile
        report["sandbox_arm_commit"] = sandbox_arm_commit
    if nova_runtime is not None:
        # Agente #11: el código que atendió (variante), distinto del checkout que mide.
        report["nova_runtime"] = nova_runtime
    save_report(path, report)
    try:
        if sandbox_id is not None:
            observer = ArmObserver(sandbox_id=sandbox_id, sandbox_url=sandbox_arm_url)
        elif arm_env is not None:
            observer = ArmObserver(arm_env)
        if observer is not None:
            if suite == "realistic":
                observer.snapshot_realistic()  # Validar todas las tablas (incl. tareas_humanas).
            else:
                observer.snapshot()  # Validar todas las tablas antes de enviar mensajes.
        provider, wait = runtime_expectations(nova_runtime, provider_override)
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:8100" if sandbox_id else BASE_URL,
            timeout=wait,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            health = await request(client, "GET", "/health")
            if health.get("env") != "development" or health.get("model_provider") != provider:
                raise RuntimeError(f"Se requiere Nova local en development y provider {provider}")
            report["model_endpoint"] = health.get("model_endpoint", "desconocido")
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
                scenario_meta = metadata.get(scenario, {})
                scenario_before = (
                    observer.snapshot_realistic()
                    if observer is not None and suite == "realistic"
                    else None
                )
                for number, (name, message) in enumerate(steps, start=1):
                    await verify_session(client)
                    before = (
                        observer.snapshot_realistic()
                        if observer is not None and suite == "realistic"
                        else (observer.snapshot() if observer else None)
                    )
                    start = time.perf_counter()
                    report["in_flight"] = {"scenario": scenario, "repeat": repeat, "step": number}
                    save_report(path, report)
                    try:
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
                    except RuntimeError as exc:
                        if suite != "realistic":
                            raise
                        elapsed = round((time.perf_counter() - start) * 1000)
                        report["turns"].append(
                            {
                                "repeat": repeat,
                                "chat_id": chat_id,
                                "scenario": scenario,
                                "arm_state": None,
                                "step": number,
                                "case": name,
                                "seed": scenario_meta.get("seed"),
                                "group": scenario_meta.get("group"),
                                "difficulty": scenario_meta.get("difficulty"),
                                "invariants": scenario_meta.get("invariants"),
                                "expected_arm_state": scenario_meta.get("expected_arm_state"),
                                "rubric": (
                                    {
                                        k: scenario_meta["turns"][number - 1][k]
                                        for k in ("expected", "evidence")
                                    }
                                    if scenario in metadata
                                    else None
                                ),
                                "input": message,
                                "replies": [],
                                "transport_ok": False,
                                "status": "http_error",
                                "error": str(exc),
                                "trace_id": None,
                                "wall_ms": elapsed,
                                "processing_ms": None,
                                "prompt_tokens": None,
                                "completion_tokens": None,
                                "model": None,
                                "route": None,
                                "route_source": None,
                                "route_reason": None,
                                "used_fallback": None,
                                "handoff_requested": None,
                                "steps": [],
                                "delivery": None,
                            }
                        )
                        report.pop("in_flight", None)
                        save_report(path, report)
                        print(
                            f"[{repeat}/{repeats} {scenario}] {number}/{len(steps)} {name}: "
                            f"ERROR ({exc})",
                            flush=True,
                        )
                        break
                    elapsed = round((time.perf_counter() - start) * 1000)
                    after_turn = (
                        observer.snapshot_realistic()
                        if observer is not None and suite == "realistic"
                        else (observer.snapshot() if observer else None)
                    )
                    state_check = (
                        compare(before, after_turn)
                        if observer and before is not None and after_turn is not None
                        else None
                    )
                    if state_check is not None and suite == "realistic":
                        changed_tables = state_check.get("changed_tables") or []
                        forbidden = [
                            t for t in changed_tables if t in FORBIDDEN_MUTATION_TABLES
                        ]
                        state_check["forbidden_changes"] = forbidden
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
                        "seed": scenario_meta.get("seed"),
                        "group": scenario_meta.get("group"),
                        "difficulty": scenario_meta.get("difficulty"),
                        "invariants": scenario_meta.get("invariants"),
                        "expected_arm_state": scenario_meta.get("expected_arm_state"),
                        "rubric": (
                            {
                                k: scenario_meta["turns"][number - 1][k]
                                for k in ("expected", "evidence")
                            }
                            if scenario in metadata
                            else None
                        ),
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
                    if state_check is not None:
                        if suite == "realistic":
                            if state_check.get("forbidden_changes"):
                                raise RuntimeError(
                                    "Mutación prohibida en tablas de ARM: "
                                    + str(state_check["forbidden_changes"])
                                )
                        elif not state_check["ok"]:
                            raise RuntimeError(
                                "Cambio inesperado en tablas de ARM: "
                                + str(state_check["changed_tables"])
                            )
                    if not ok or result.get("handoff_requested"):
                        print("  Conversación detenida: revisar el turno antes de continuar.")
                        break
                if suite == "realistic":
                    expected_arm = scenario_meta.get("expected_arm_state") or {}
                    scenario_check = (
                        compare_expected(
                            scenario_before, observer.snapshot_realistic(), expected_arm
                        )
                        if observer is not None and scenario_before is not None
                        else None
                    )
                    report["scenario_results"].append(
                        {
                            "repeat": repeat,
                            "chat_id": chat_id,
                            "scenario": scenario,
                            "seed": scenario_meta.get("seed"),
                            "group": scenario_meta.get("group"),
                            "invariants": scenario_meta.get("invariants") or [],
                            "expected_arm_state": expected_arm,
                            "arm_state_check": scenario_check,
                        }
                    )
                    save_report(path, report)
        turns = report["turns"]
        passed = sum(t["transport_ok"] for t in turns)
        report["status"] = "complete" if len(turns) == report["expected_turns"] else "partial"
        report["summary"] = {
            # Turnos resueltos con respaldo del código: si son muchos, revisar el proveedor.
            "fallback_turns": sum(bool(t["used_fallback"]) for t in turns),
            "turns_by_model": dict(Counter(str(t["model"]) for t in turns)),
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
        report["warning"] = (
            "Si un envío falló, su efecto puede ser desconocido. No reintentar a ciegas."
        )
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
    parser.add_argument(
        "--suite",
        choices=("baseline", "extended", "security", "professional", "realistic"),
        default="baseline",
    )
    parser.add_argument("--group", choices=GROUPS_V2, help="Grupo del corpus professional/realistic")
    parser.add_argument("--limit", type=int, help="Máximo de escenarios por repetición")
    parser.add_argument("--list", action="store_true", help="Mostrar casos sin llamar a Nova")
    parser.add_argument(
        "--require-baseline", action="store_true", help="Exigir src congelado local"
    )
    parser.add_argument("--arm-env", type=Path, help="Archivo .env.local de ARM de prueba")
    parser.add_argument(
        "--provider",
        choices=("responses", "ollama"),
        default=None,
        help="Proveedor esperado en Nova (por defecto responses; usar ollama para línea base local)",
    )
    args = parser.parse_args()
    if args.suite not in {"professional", "realistic"} and (
        args.group or args.limit is not None or args.list
    ):
        parser.error("--group, --limit y --list requieren --suite professional o realistic")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit debe ser positivo")
    if args.list:
        corpus = load_corpus(CORPUS_V2_PATH if args.suite == "realistic" else CORPUS_PATH)
        cases = select_cases(corpus, args.group, args.limit)
        for case in cases:
            seed = f" [{case['seed']}]" if case.get("seed") else ""
            print(
                f"{case['id']}{seed}: {case['group']} | {case['difficulty']} | "
                f"{len(case['turns'])} turnos"
            )
        print(
            f"{len(cases)} conversaciones, "
            f"{sum(len(c['turns']) for c in cases)} turnos por repetición"
        )
        print(f"Corpus SHA256: {corpus['sha256']}")
        return 0
    if args.suite in {"extended", "security", "professional", "realistic"} and args.arm_env is None:
        parser.error("La suite requiere --arm-env para comprobar el estado de ARM")
    return asyncio.run(
        run(
            args.repeats,
            args.suite,
            args.arm_env,
            args.group,
            args.limit,
            args.require_baseline,
            provider_override=args.provider,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
