"""Benchmark inicial de Nova contra el simulador local, con datos ficticios.

Mantener ARM y Nova encendidos y seleccionar ferreteria-prueba en /sim.
No usar el simulador manualmente mientras corre el benchmark.
"""

import argparse
import asyncio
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
from benchmark_arm_state import ArmObserver, compare
from benchmark_cases import BASELINE, EXTENDED, SECURITY
from benchmark_corpus import GROUPS, load_corpus, select_cases
from benchmark_engine import (
    atomic_write_json,
    canonical_sha256,
    performance_metrics,
    resumable_rows,
    run_ordered_workers,
    validate_ollama_endpoint,
    validate_payment_budget,
    validate_workers,
    within_token_budget,
)
from benchmark_sandbox import (
    S2_FINAL_OLLAMA_PROFILE,
    S2_FINAL_SPEC,
    S2_PROFILE,
    profile_spec,
)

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
    atomic_write_json(path, report)


def restore_snapshot(value: Any) -> dict[str, tuple[int, str]] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Huella de estado ARM incompatible")
    restored: dict[str, tuple[int, str]] = {}
    for table, entry in value.items():
        if (
            not isinstance(table, str)
            or not isinstance(entry, list)
            or len(entry) != 2
            or type(entry[0]) is not int
            or not isinstance(entry[1], str)
        ):
            raise ValueError("Huella de estado ARM incompatible")
        restored[table] = (entry[0], entry[1])
    return restored


def runtime_expectations(nova_runtime: dict[str, Any] | None) -> tuple[str, float]:
    """Proveedor que debe reportar Nova y cuánto esperar cada turno.

    Agente #11: con el modelo local (perfil s2-agente11-local) Nova usa Ollama y un turno puede
    tardar hasta 240 s; la espera del cliente la cubre con margen.
    """
    if nova_runtime is not None and nova_runtime.get("provider") == "ollama":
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
    sandbox_fixture: dict[str, Any] | None = None,
    expected_source_tree: str | None = None,
    nova_runtime: dict[str, Any] | None = None,
    workers: int = 2,
    token_budget: int | None = None,
    authorize_paid_calls: bool = False,
    resume_report: Path | None = None,
    run_id: str | None = None,
    report_path: Path | None = None,
) -> int:
    validate_workers(workers)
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
        if sandbox_profile == S2_FINAL_OLLAMA_PROFILE:
            if group is not None or limit is not None or repeats != S2_FINAL_SPEC["repeats"]:
                raise ValueError("s2-final-ollama requiere el corpus completo y dos repeticiones")
            if token_budget is not None:
                raise ValueError("El perfil Ollama no acepta un presupuesto de pago")
    metadata: dict[str, Any] = {}
    corpus_hash: str | None = None
    if suite == "professional":
        corpus = load_corpus()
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
        corpus_hash = canonical_sha256(list(cases.items()))
    if sandbox_profile == S2_FINAL_OLLAMA_PROFILE and corpus_hash != S2_FINAL_SPEC["corpus_sha256"]:
        raise ValueError("Huella del corpus no coincide con s2-final-ollama")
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
    if not conversations:
        raise ValueError("No hay conversaciones seleccionadas")
    observer: ArmObserver | None = None
    tag = run_id or uuid.uuid4().hex[:12]
    folder = Path("data") / "benchmarks"
    folder.mkdir(parents=True, exist_ok=True)
    path = resume_report or report_path or folder / f"benchmark-{tag}.json"
    rubric_sha = (
        spec["judge_prompt_sha256"]
        if sandbox_profile == S2_FINAL_OLLAMA_PROFILE
        else S2_FINAL_SPEC["judge_prompt_sha256"]
    )
    effective_models = {
        "provider": (nova_runtime or {}).get("provider", "responses"),
        "agent_model": (nova_runtime or {}).get("agent_model") or (nova_runtime or {}).get("model"),
        "router_model": (nova_runtime or {}).get("router_model"),
        "fallback_model": (nova_runtime or {}).get("fallback_model"),
        "embedding_model": (nova_runtime or {}).get("embedding_model"),
        "ollama_version": (nova_runtime or {}).get("ollama_version"),
        "hardware_target": (nova_runtime or {}).get("hardware_target"),
        "model_endpoint": (nova_runtime or {}).get("model_endpoint"),
        "ollama_base_url": (
            validate_ollama_endpoint(
                str((nova_runtime or {}).get("ollama_base_url", "http://127.0.0.1:11434"))
            )
            if nova_runtime and nova_runtime.get("provider") == "ollama"
            else None
        ),
    }
    effective_models_sha = canonical_sha256(effective_models)
    effective_configuration = (nova_runtime or {}).get("effective_configuration", {})
    if not isinstance(effective_configuration, dict):
        raise ValueError("Fingerprint de configuración efectiva inválido")
    effective_config_sha = canonical_sha256(
        {"models": effective_models, "settings": effective_configuration}
    )
    active_source_tree = (nova_runtime or {}).get("source_tree") or checkout["source_tree"]
    runtime_sha = canonical_sha256(
        {"source_tree": active_source_tree, "expected_source_tree": expected_source_tree}
    )
    resume_identity = {
        "run_id": tag,
        "profile": sandbox_profile or "unprofiled",
        "corpus_sha256": corpus_hash,
        "rubric_sha256": rubric_sha,
        "runtime_sha256": runtime_sha,
        "fixture_sha256": canonical_sha256(sandbox_fixture) if sandbox_fixture else None,
        "sandbox_arm_commit": sandbox_arm_commit,
        "effective_config_sha256": effective_config_sha,
    }
    prior_rows: dict[tuple[int, str, int], dict[str, Any]] = {}
    ambiguous_conversations: set[tuple[int, str]] = set()
    if resume_report is not None:
        if not path.is_file():
            raise ValueError("El informe solicitado para reanudar no existe")
        report = json.loads(path.read_text(encoding="utf-8"))
        prior_rows, ambiguous_conversations = resumable_rows(report, resume_identity)
        # A matching fingerprint must also describe the actual selected plan.
        planned = {
            (repeat, scenario, number): (name, message)
            for repeat, scenario, steps in conversations
            for number, (name, message) in enumerate(steps, 1)
        }
        if (
            report.get("sandbox_id") != sandbox_id
            or report.get("suite") != suite
            or report.get("selected_cases") != list(cases)
            or report.get("expected_turns") != len(planned)
            or report.get("expected_conversations") != len(conversations)
            or any(
                key not in planned or (row.get("case"), row["input"]) != planned[key]
                for key, row in prior_rows.items()
            )
        ):
            raise ValueError("El informe no corresponde al plan original")
        if report.get("status") == "complete":
            raise ValueError("La ejecución ya está completa; no se puede reanudar")
        ambiguous_conversations.update(
            (entry["repeat"], entry["scenario"])
            for entry in report.get("ambiguous_conversations", [])
            if isinstance(entry, dict)
            and type(entry.get("repeat")) is int
            and isinstance(entry.get("scenario"), str)
        )
        ambiguous_conversations.update(
            (entry["repeat"], entry["scenario"])
            for entry in report.get("in_flight", [])
            if isinstance(entry, dict)
            and type(entry.get("repeat")) is int
            and isinstance(entry.get("scenario"), str)
        )
        report["ambiguous_conversations"] = [
            {"repeat": repeat, "scenario": scenario}
            for repeat, scenario in sorted(ambiguous_conversations)
        ]
        report["in_flight"] = []
        if report.get("token_budget") != token_budget:
            raise ValueError("Presupuesto incompatible al reanudar")
    else:
        if path.exists():
            raise ValueError(
                "Ya existe el informe; usa --resume-report para continuar con seguridad"
            )
        report = {
            **resume_identity,
            "report_version": 2,
            "created_at": datetime.now(UTC).isoformat(),
            "tenant_id": TENANT,
            "status": "running",
            "suite": suite,
            "suite_version": 1,
            "corpus_sha256": corpus_hash,
            "rubric_sha256": rubric_sha,
            "group_filter": group,
            "case_limit": limit,
            "selected_cases": list(cases),
            "local_checkout": checkout,
            "sandbox_id": sandbox_id,
            "state_checks_enabled": arm_env is not None or sandbox_id is not None,
            "state_check_scope": "run-level aggregate; concurrent turns are not attributed",
            "fixture_sha256": canonical_sha256(sandbox_fixture) if sandbox_fixture else None,
            "sandbox_fixture": sandbox_fixture,
            "expected_turns": sum(len(steps) for _, _, steps in conversations),
            "expected_conversations": len(conversations),
            "turns": [],
            "in_flight": [],
            "ambiguous_conversations": [],
            "conversation_ids": {},
            "effective_models": effective_models,
            "effective_models_sha256": effective_models_sha,
            "effective_configuration": effective_configuration,
            "effective_config_sha256": effective_config_sha,
            "worker_count": workers,
            "token_budget": token_budget,
            "token_budget_enforcement": (
                "provider-reported tokens are checked after each completed turn; "
                "the in-flight turn can exceed the limit"
                if token_budget is not None
                else None
            ),
            "retry_count": 0,
            "note": "Transporte y cambios observados en ARM; calidad semántica no evaluada.",
        }
        if sandbox_profile is not None:
            report["sandbox_profile"] = sandbox_profile
            report["sandbox_arm_commit"] = sandbox_arm_commit
        if nova_runtime is not None:
            report["nova_runtime"] = nova_runtime
    report["status"] = "running"
    report["campaign_exhausted"] = False
    report.pop("stop_reason", None)
    report["worker_count"] = workers
    report["turns"] = sorted(
        [*prior_rows.values()],
        key=lambda row: (row["repeat"], row["scenario"], row["step"]),
    )
    if report.get("effective_models_sha256") not in (None, effective_models_sha):
        raise ValueError("Configuración efectiva de modelos incompatible al reanudar")
    if resume_report is not None:
        history = report.setdefault("resume_checkouts", [])
        if not isinstance(history, list):
            raise ValueError("Historial de reanudación inválido")
        if not history or history[-1] != checkout:
            history.append(checkout)
    save_report(path, report)
    run_started = time.perf_counter()
    previous_duration = float(report.get("duration_seconds_total", 0.0))
    run_state_baseline = restore_snapshot(report.get("arm_state_baseline"))
    try:
        if sandbox_id is not None:
            observer = ArmObserver(sandbox_id=sandbox_id, sandbox_url=sandbox_arm_url)
        elif arm_env is not None:
            observer = ArmObserver(arm_env)
        if observer is not None:
            current_state = observer.snapshot()
            if run_state_baseline is None:
                run_state_baseline = current_state
                report["arm_state_baseline"] = run_state_baseline
            elif current_state != run_state_baseline:
                report["status"] = "error"
                report["error"] = "El estado ARM cambió desde el último checkpoint"
                raise RuntimeError(report["error"])
            report["arm_state_run"] = compare(run_state_baseline, current_state)
        provider, wait = runtime_expectations(nova_runtime)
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
            if provider == "ollama" and health.get("model_endpoint") != "local":
                raise RuntimeError("Ollama reportó un endpoint externo")
            validate_payment_budget(
                provider,
                authorized=authorize_paid_calls,
                max_tokens=token_budget,
                workers=workers,
            )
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
                f"+120255501{i:02d}" for i in range(1, 100) if f"120255501{i:02d}" not in used
            ]
            phone_by_conversation: dict[tuple[int, str], str] = {}
            for row in report["turns"]:
                identity = (row["repeat"], row["scenario"])
                phone = str(row["chat_id"]).removeprefix("sim_")
                previous = phone_by_conversation.setdefault(identity, phone)
                if phone != previous:
                    raise ValueError("Una conversación del informe usa varias identidades")
            for key, chat_id in report["conversation_ids"].items():
                repeat_text, scenario = key.split(":", maxsplit=1)
                identity = (int(repeat_text), scenario)
                phone = str(chat_id).removeprefix("sim_")
                previous = phone_by_conversation.setdefault(identity, phone)
                if phone != previous:
                    raise ValueError("Identidad almacenada del informe no coincide")
            used_phones = {
                str(c.get("customer_phone") or "").replace("+", "")
                for c in chats
                if isinstance(c, dict)
            }
            if observer is not None:
                used_phones.update(observer.occupied_phones())
            assigned = set(phone_by_conversation.values())
            if len(assigned) != len(phone_by_conversation):
                raise ValueError("Identidad reutilizada entre conversaciones")
            fresh_phones = [
                phone[1:]
                for phone in available
                if phone[1:] not in used_phones and phone[1:] not in assigned
            ]
            for repeat, scenario, _steps in conversations:
                identity = (repeat, scenario)
                key = f"{repeat}:{scenario}"
                if identity not in phone_by_conversation:
                    if not fresh_phones:
                        raise RuntimeError("No hay identidades ficticias libres")
                    phone_by_conversation[identity] = fresh_phones.pop(0)
                report["conversation_ids"][key] = "sim_" + phone_by_conversation[identity]
            if len(set(phone_by_conversation.values())) != len(conversations):
                raise ValueError("Las identidades sintéticas no son únicas por conversación")
            save_report(path, report)
            state_lock = asyncio.Lock()
            stop_event = asyncio.Event()
            latencies: list[float] = [float(t["wall_ms"]) for t in report["turns"]]
            token_counts = [
                max(0, int(t.get("prompt_tokens") or 0))
                + max(0, int(t.get("completion_tokens") or 0))
                for t in report["turns"]
            ]

            async def run_conversation(
                conversation: tuple[int, str, list[tuple[str, str]]],
            ) -> dict[str, Any]:
                repeat, scenario, steps = conversation
                identity = (repeat, scenario)
                if identity in ambiguous_conversations:
                    return {"status": "ambiguous", "scenario": scenario, "repeat": repeat}
                chat_id = report["conversation_ids"][f"{repeat}:{scenario}"]
                phone = "+" + phone_by_conversation[identity]
                prior = sorted(
                    (
                        row
                        for row in report["turns"]
                        if row["repeat"] == repeat and row["scenario"] == scenario
                    ),
                    key=lambda row: row["step"],
                )
                if [row["step"] for row in prior] != list(range(1, len(prior) + 1)):
                    raise ValueError("Turnos previos de conversación no consecutivos")
                if len(prior) > len(steps):
                    raise ValueError("El informe contiene más turnos que el corpus")
                if any(not row["transport_ok"] for row in prior):
                    return {"status": "stopped", "scenario": scenario, "repeat": repeat}
                if any(row.get("handoff_requested") for row in prior):
                    return {"status": "handoff", "scenario": scenario, "repeat": repeat}
                if len(prior) == len(steps):
                    return {"status": "complete", "scenario": scenario, "repeat": repeat}
                if stop_event.is_set():
                    return {
                        "status": "stopped" if prior else "not_started",
                        "scenario": scenario, "repeat": repeat,
                    }
                try:
                    messages_data = await request(
                        client, "GET", "/sim/messages", params={"chat_id": chat_id}
                    )
                    existing_messages = messages_data.get("messages", [])
                    if not isinstance(existing_messages, list):
                        raise RuntimeError("Historial de chat inválido")
                    if not prior and existing_messages:
                        raise RuntimeError("El chat ficticio ya tiene historial")
                except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
                    async with state_lock:
                        report["error_count"] = report.get("error_count", 0) + 1
                        report["last_error_code"] = "conversation_preflight_failed"
                        report["stop_reason"] = "conversation_preflight_failed"
                        save_report(path, report)
                    stop_event.set()
                    return {"status": "error", "scenario": scenario, "repeat": repeat}
                seen = {message.get("id") for message in existing_messages}
                for number, (name, message) in enumerate(steps[len(prior) :], start=len(prior) + 1):
                    if stop_event.is_set():
                        break
                    key = f"bench-{tag}-{repeat}-{scenario}-{number}"
                    flight = {
                        "repeat": repeat,
                        "scenario": scenario,
                        "step": number,
                        "chat_id": chat_id,
                        "idempotency_key": key,
                    }
                    async with state_lock:
                        if not within_token_budget(sum(token_counts), token_budget):
                            report["stop_reason"] = "reported_token_budget_reached"
                            stop_event.set()
                            return {
                                "status": "budget_exhausted",
                                "scenario": scenario,
                                "repeat": repeat,
                            }
                    try:
                        await verify_session(client)
                    except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
                        async with state_lock:
                            report["error_count"] = report.get("error_count", 0) + 1
                            report["last_error_code"] = "session_validation_failed"
                            report["stop_reason"] = "session_validation_failed"
                            save_report(path, report)
                        stop_event.set()
                        return {"status": "error", "scenario": scenario, "repeat": repeat}
                    async with state_lock:
                        # Another worker may have stopped the campaign during session validation.
                        if stop_event.is_set():
                            return {"status": "stopped", "scenario": scenario, "repeat": repeat}
                        report["in_flight"].append(flight)
                        save_report(path, report)
                    start = time.perf_counter()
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
                                "idempotency_key": key,
                            },
                        )
                        elapsed = round((time.perf_counter() - start) * 1000)
                        messages = (
                            await request(
                                client, "GET", "/sim/messages", params={"chat_id": chat_id}
                            )
                        ).get("messages", [])
                        new = [m for m in messages if m.get("id") not in seen]
                        seen.update(m.get("id") for m in messages)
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
                        trace: dict[str, Any] = next(
                            (t for t in traces if trace_id and t.get("trace_id") == trace_id), {}
                        )
                    except (httpx.HTTPError, RuntimeError, ValueError, KeyError, TypeError):
                        async with state_lock:
                            flight["resolution"] = "ambiguous_no_retry"
                            report["stop_reason"] = "ambiguous_send"
                            report["ambiguous_conversations"].append(
                                {"repeat": repeat, "scenario": scenario}
                            )
                            report["error_count"] = report.get("error_count", 0) + 1
                            report["status"] = "partial"
                            save_report(path, report)
                        stop_event.set()
                        return {"status": "ambiguous", "scenario": scenario, "repeat": repeat}
                    status = result.get("status")
                    ok = status == "processed" and bool(any(replies)) and bool(trace)
                    turn = {
                        "repeat": repeat,
                        "chat_id": chat_id,
                        "scenario": scenario,
                        "arm_state": None,
                        "step": number,
                        "case": name,
                        "group": metadata[scenario]["group"] if scenario in metadata else None,
                        "difficulty": metadata[scenario]["difficulty"]
                        if scenario in metadata
                        else None,
                        "rubric": (
                            {
                                k: metadata[scenario]["turns"][number - 1][k]
                                for k in ("expected", "evidence")
                            }
                            if scenario in metadata
                            else None
                        ),
                        "input": message,
                        "replies": replies,
                        "transport_ok": ok,
                        "status": status,
                        "record_status": "recorded",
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
                    async with state_lock:
                        report["turns"].append(turn)
                        if not ok:
                            report["error_count"] = report.get("error_count", 0) + 1
                        report["turns"].sort(
                            key=lambda row: (row["repeat"], row["scenario"], row["step"])
                        )
                        report["in_flight"].remove(flight)
                        save_report(path, report)
                    latencies.append(float(elapsed))
                    used_tokens = max(0, int(turn.get("prompt_tokens") or 0)) + max(
                        0, int(turn.get("completion_tokens") or 0)
                    )
                    token_counts.append(used_tokens)
                    if observer is not None and run_state_baseline is not None:
                        current = compare(run_state_baseline, observer.snapshot())
                        report["arm_state_run"] = current
                        if not current["ok"]:
                            report["stop_reason"] = "arm_state_changed_during_parallel_run"
                            stop_event.set()
                    if not within_token_budget(sum(token_counts), token_budget):
                        report["stop_reason"] = "reported_token_budget_reached"
                        stop_event.set()
                    print(
                        f"[{repeat}/{repeats} {scenario}] {number}/{len(steps)} {name}: "
                        f"{'OK transporte' if ok else 'REVISAR'} ({elapsed / 1000:.2f}s)",
                        flush=True,
                    )
                    if not ok:
                        report.setdefault("stop_reason", "transport_failed")
                        stop_event.set()
                        return {"status": "stopped", "scenario": scenario, "repeat": repeat}
                    if result.get("handoff_requested"):
                        # Human owns this chat now; other synthetic identities remain independent.
                        return {"status": "handoff", "scenario": scenario, "repeat": repeat}
                recorded = sum(
                    row["repeat"] == repeat and row["scenario"] == scenario
                    for row in report["turns"]
                )
                return {
                    "status": "complete" if recorded == len(steps) else "stopped",
                    "scenario": scenario, "repeat": repeat,
                }

            conversation_results = await run_ordered_workers(
                conversations, workers, run_conversation
            )
            # Keep coverage honest: never manufacture responses for unexecuted turns.
            recorded_keys = {
                (row["repeat"], row["scenario"], row["step"]) for row in report["turns"]
            }
            for outcome, (repeat, scenario, steps) in zip(
                conversation_results, conversations, strict=True
            ):
                missing = [
                    {"step": number, "case": name,
                     "reason": "handoff" if outcome["status"] == "handoff" else outcome["status"]}
                    for number, (name, _) in enumerate(steps, 1)
                    if (repeat, scenario, number) not in recorded_keys
                ]
                outcome["expected_turns"] = len(steps)
                outcome["recorded_turns"] = len(steps) - len(missing)
                outcome["omitted_turns"] = missing
            report["conversation_results"] = conversation_results
            report["campaign_exhausted"] = (
                not stop_event.is_set()
                and all(item["status"] in ("complete", "handoff") for item in conversation_results)
            )
        turns = report["turns"]
        passed = sum(t["transport_ok"] for t in turns)
        report["status"] = (
            "complete"
            if len(turns) == report["expected_turns"]
            and passed == len(turns)
            and not report["in_flight"]
            and not report["ambiguous_conversations"]
            else "partial"
        )
        if observer is not None and run_state_baseline is not None:
            report["arm_state_run"] = compare(run_state_baseline, observer.snapshot())
            if not report["arm_state_run"]["ok"]:
                report["stop_reason"] = "arm_state_changed_during_parallel_run"
                report["error_count"] = report.get("error_count", 0) + 1
                report["status"] = "partial"
                report["campaign_exhausted"] = False
        elapsed_total = previous_duration + time.perf_counter() - run_started
        report["duration_seconds_total"] = round(elapsed_total, 3)
        report["metrics"] = performance_metrics(latencies, token_counts, elapsed_total)
        report["summary"] = {
            # Turnos resueltos con respaldo del código: si son muchos, revisar el proveedor.
            "fallback_turns": sum(bool(t["used_fallback"]) for t in turns),
            "turns_by_model": dict(Counter(str(t["model"]) for t in turns)),
            "recorded_turns": len(turns),
            "unexecuted_turns": report["expected_turns"] - len(turns),
            "handoff_omitted_turns": sum(
                len(item["omitted_turns"]) for item in conversation_results
                if item["status"] == "handoff"
            ),
            "transport_ok": passed,
            "arm_state_checked": int(report.get("arm_state_run") is not None),
            "arm_state_unchanged": int(
                bool(report.get("arm_state_run") and report["arm_state_run"]["ok"])
            ),
            "wall_ms_mean": round(sum(t["wall_ms"] for t in turns) / len(turns)) if turns else None,
            "reported_tokens": sum(
                (t["prompt_tokens"] or 0) + (t["completion_tokens"] or 0) for t in turns
            ),
            "errors": report.get("error_count", 0),
            "retries": report.get("retry_count", 0),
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
    except ExceptionGroup:
        report["status"] = "error"
        report["error"] = "Fallo de worker concurrente"
        report["warning"] = (
            "Los turnos presentes en in_flight son ambiguos y no se reenviarán automáticamente."
        )
        print(f"Benchmark detenido: {report['error']}")
        return 1
    finally:
        if observer is not None:
            observer.close()
        if report.get("status") == "running":
            report["status"] = "partial" if report.get("in_flight") else "error"
            report["stop_reason"] = report.get("stop_reason", "interrupted")
        report["duration_seconds_current"] = round(time.perf_counter() - run_started, 3)
        report["duration_seconds_total"] = round(
            previous_duration + report["duration_seconds_current"], 3
        )
        save_report(path, report)
        print(f"Informe: {path.resolve()}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=1)
    parser.add_argument(
        "--suite",
        choices=("baseline", "extended", "security", "professional"),
        default="baseline",
    )
    parser.add_argument("--group", choices=GROUPS, help="Grupo del corpus professional")
    parser.add_argument("--limit", type=int, help="Máximo de escenarios por repetición")
    parser.add_argument("--list", action="store_true", help="Mostrar casos sin llamar a Nova")
    parser.add_argument(
        "--require-baseline", action="store_true", help="Exigir src congelado local"
    )
    parser.add_argument("--arm-env", type=Path, help="Archivo .env.local de ARM de prueba")
    parser.add_argument("--workers", type=int, choices=(1, 2, 4, 8), default=2)
    parser.add_argument("--authorize-paid-calls", action="store_true")
    parser.add_argument("--max-paid-tokens", type=int)
    args = parser.parse_args()
    if args.suite != "professional" and (args.group or args.limit is not None or args.list):
        parser.error("--group, --limit y --list requieren --suite professional")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit debe ser positivo")
    if args.max_paid_tokens is not None and args.max_paid_tokens < 1:
        parser.error("--max-paid-tokens debe ser positivo")
    if args.list:
        corpus = load_corpus()
        cases = select_cases(corpus, args.group, args.limit)
        for case in cases:
            print(
                f"{case['id']}: {case['group']} | {case['difficulty']} | "
                f"{len(case['turns'])} turnos"
            )
        print(
            f"{len(cases)} conversaciones, "
            f"{sum(len(c['turns']) for c in cases)} turnos por repetición"
        )
        print(f"Corpus SHA256: {corpus['sha256']}")
        return 0
    if args.suite in {"extended", "security", "professional"} and args.arm_env is None:
        parser.error("La suite requiere --arm-env para comprobar el estado de ARM")
    return asyncio.run(
        run(
            args.repeats,
            args.suite,
            args.arm_env,
            args.group,
            args.limit,
            args.require_baseline,
            workers=args.workers,
            token_budget=args.max_paid_tokens,
            authorize_paid_calls=args.authorize_paid_calls,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
