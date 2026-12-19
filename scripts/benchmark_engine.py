"""Offline-safe primitives shared by the local benchmark runner and tests."""

import asyncio
import hashlib
import ipaddress
import json
import os
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

WORKER_CHOICES = (1, 2, 4, 8)


def validate_workers(value: int) -> int:
    if value not in WORKER_CHOICES:
        raise ValueError("workers debe ser uno de: 1, 2, 4, 8")
    return value


def validate_payment_budget(
    provider: str,
    *,
    authorized: bool,
    max_tokens: int | None,
    workers: int,
) -> None:
    if provider == "ollama":
        if authorized:
            raise ValueError("No se permiten llamadas de pago en el perfil local")
        return
    if not authorized or max_tokens is None or max_tokens < 1:
        raise ValueError(
            "Un proveedor de pago requiere autorización explícita y un presupuesto de tokens"
        )
    if validate_workers(workers) != 1:
        raise ValueError("Los perfiles de pago exigen workers=1 para limitar el gasto en vuelo")


def within_token_budget(reported_tokens: int, max_tokens: int | None) -> bool:
    return max_tokens is None or reported_tokens < max_tokens


def validate_ollama_endpoint(value: str) -> str:
    try:
        parsed = urlsplit(value)
        address = parsed.hostname
        loopback = address is not None and ipaddress.ip_address(address).is_loopback
        port = parsed.port
    except ValueError:
        loopback, port = False, None
        parsed = urlsplit("")
    if (
        parsed.scheme != "http"
        or not loopback
        or port != 11434
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Ollama solo admite un endpoint HTTP loopback en el puerto 11434")
    return value.rstrip("/")


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
            json.dump(value, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if os.name != "nt":
            temporary.chmod(0o600)
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()


def canonical_sha256(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def run_ordered_workers[T, R](
    items: list[T],
    workers: int,
    operation: Callable[[T], Awaitable[R]],
) -> list[R]:
    """Run independent items concurrently and return results in input order."""
    validate_workers(workers)
    queue: asyncio.Queue[tuple[int, T]] = asyncio.Queue()
    for index, item in enumerate(items):
        queue.put_nowait((index, item))
    results: dict[int, R] = {}

    async def worker() -> None:
        while True:
            try:
                index, item = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                results[index] = await operation(item)
            finally:
                queue.task_done()

    async with asyncio.TaskGroup() as group:
        for _ in range(min(workers, len(items))):
            group.create_task(worker())
    return [results[index] for index in range(len(items))]


def percentile(values: list[float], percent: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, (len(ordered) * percent + 99) // 100)
    return round(ordered[rank - 1], 2)


def performance_metrics(
    latencies_ms: list[float],
    token_counts: list[int],
    elapsed_seconds: float,
) -> dict[str, Any]:
    return {
        "latency_ms": {
            "p50": percentile(latencies_ms, 50),
            "p95": percentile(latencies_ms, 95),
            "p99": percentile(latencies_ms, 99),
        },
        "throughput_turns_per_second": (
            round(len(latencies_ms) / elapsed_seconds, 4) if elapsed_seconds > 0 else None
        ),
        "turns": len(latencies_ms),
        "tokens_reported": sum(token_counts),
        "duration_seconds": round(elapsed_seconds, 3),
    }


def resumable_rows(
    report: dict[str, Any],
    expected: dict[str, Any],
) -> tuple[dict[tuple[int, str, int], dict[str, Any]], set[tuple[int, str]]]:
    """Reuse only completed rows; report any interrupted conversation as ambiguous."""
    for field in (
        "run_id",
        "profile",
        "corpus_sha256",
        "rubric_sha256",
        "runtime_sha256",
        "fixture_sha256",
        "sandbox_arm_commit",
        "effective_config_sha256",
    ):
        if report.get(field) != expected.get(field):
            raise ValueError(f"Informe incompatible para reanudar: {field}")
    rows_raw = report.get("turns", [])
    if not isinstance(rows_raw, list):
        raise ValueError("La lista turns del informe es inválida")
    rows: dict[tuple[int, str, int], dict[str, Any]] = {}
    for row in rows_raw:
        if (
            not isinstance(row, dict)
            or type(row.get("repeat")) is not int
            or row["repeat"] < 1
            or not isinstance(row.get("scenario"), str)
            or not row["scenario"]
            or type(row.get("step")) is not int
            or row["step"] < 1
            or row.get("record_status") != "recorded"
            or type(row.get("transport_ok")) is not bool
            or type(row.get("wall_ms")) is not int
            or row["wall_ms"] < 0
            or not isinstance(row.get("input"), str)
            or not isinstance(row.get("replies"), list)
            or any(not isinstance(reply, str) for reply in row["replies"])
        ):
            raise ValueError("El informe contiene un turno registrado inválido")
        for token_field in ("prompt_tokens", "completion_tokens"):
            token_count = row.get(token_field)
            if token_count is not None and (type(token_count) is not int or token_count < 0):
                raise ValueError("El informe contiene un contador de tokens inválido")
        key = (row["repeat"], row["scenario"], row["step"])
        if key in rows or row.get("record_status") != "recorded":
            raise ValueError("El informe contiene turnos duplicados o no verificables")
        rows[key] = row
    in_flight = report.get("in_flight", [])
    if not isinstance(in_flight, list):
        raise ValueError("Estado in_flight del informe inválido")
    ambiguous: set[tuple[int, str]] = set()
    ambiguous_raw = report.get("ambiguous_conversations", [])
    if not isinstance(ambiguous_raw, list):
        raise ValueError("La lista de conversaciones ambiguas es inválida")
    for entry in ambiguous_raw:
        if (
            not isinstance(entry, dict)
            or type(entry.get("repeat")) is not int
            or entry["repeat"] < 1
            or not isinstance(entry.get("scenario"), str)
            or not entry["scenario"]
        ):
            raise ValueError("Conversación ambigua malformada; no se reanudará")
        ambiguous.add((entry["repeat"], entry["scenario"]))
    flights: set[tuple[int, str, int]] = set()
    for entry in in_flight:
        if (
            not isinstance(entry, dict)
            or type(entry.get("repeat")) is not int
            or not isinstance(entry.get("scenario"), str)
            or not entry["scenario"]
            or type(entry.get("step")) is not int
            or entry["step"] < 1
            or not isinstance(entry.get("chat_id"), str)
            or not isinstance(entry.get("idempotency_key"), str)
        ):
            raise ValueError("Estado in_flight del informe inválido; no se reanudará")
        key = (entry["repeat"], entry["scenario"], entry["step"])
        if key in flights or key in rows:
            raise ValueError("Turno en vuelo duplicado o ya registrado")
        flights.add(key)
        ambiguous.add((entry["repeat"], entry["scenario"]))
    return rows, ambiguous
