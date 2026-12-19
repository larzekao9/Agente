"""Run a small benchmark with isolated local ARM and Nova processes.

Only sandbox DBs previously provisioned by benchmark_sandbox.py are accepted.
ARM runs from a clean tracked-source copy, with independent dependencies/storage.
The original .env files, running processes, and databases are not modified.
"""

import argparse
import asyncio
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import psycopg
from benchmark_cases import SECURITY
from benchmark_corpus import GROUPS, load_corpus, select_cases
from benchmark_engine import (
    validate_ollama_endpoint,
    validate_payment_budget,
    validate_workers,
)
from benchmark_sandbox import (
    AGENTE11_PROFILE,
    ARM_COMMIT,
    DEFAULT_PROFILE,
    HOST,
    LOCAL_EMBEDDING_MODEL,
    LOCAL_MODEL,
    OLLAMA_URL,
    PINNED_PROFILES,
    PORT,
    PROFILES,
    ROOT,
    S2_FINAL_OLLAMA_PROFILE,
    S2_FINAL_PROFILE,
    S2_PROFILE,
    SANDBOXES,
    TENANT,
    check_checkout,
    git,
    node_bin,
    profile_spec,
    safe_env,
    sandbox_names,
    stage,
    validate_fixture_snapshot,
    verify_fixture,
    write_json,
)
from benchmark_sandbox_secrets import (
    load_runtime_secrets,
    operation_config,
    require_resume_secrets,
    runtime_secret_digest,
    validate_crypto,
)
from benchmark_sim import run
from dotenv import dotenv_values

from nova.infra.responses_client import ResponsesClient, ResponsesError

ARM_PORT, NOVA_PORT = 3100, 8100
ALL_GROUPS = "todos"
MAX_CONVERSATIONS = 99  # Identidades ficticias 01-99; la 00 abre la sesión.
ARM_URL = f"http://{HOST}:{ARM_PORT}"
NOVA_URL = f"http://{HOST}:{NOVA_PORT}"
MODEL_FIELDS = (
    "HOSTED_BASE_URL",
    "HOSTED_API_KEY",
    "HOSTED_MODEL",
    "HOSTED_ROUTER_MODEL",
    "HOSTED_VISION_MODEL",
    "HOSTED_FALLBACK_MODEL",
    "HOSTED_TIMEOUT_SECONDS",
    "NOVA_MODEL_BRAIN",
    "MESSAGE_WAIT_SECONDS",
    "MESSAGE_WAIT_MAX_SECONDS",
    "TURN_TIMEOUT_SECONDS",
    "ARM_TIMEOUT_SECONDS",
    "ARM_API_BASE_URL",
    "ARM_ENABLED",
    "ARM_CACHE_CATALOG_SECONDS",
    "ARM_CACHE_INFO_SECONDS",
    "ARM_READ_RETRIES",
    "CUSTOMER_MESSAGES_PER_MINUTE",
    "CUSTOMER_MESSAGES_PER_HOUR",
    "MEMORY_RETENTION_DAYS",
)
FINGERPRINT_FIELDS = (
    "MODEL_PROVIDER",
    "OLLAMA_BASE_URL",
    "OLLAMA_CHAT_MODEL",
    "OLLAMA_FALLBACK_MODEL",
    "OLLAMA_ROUTER_MODEL",
    "OLLAMA_VISION_MODEL",
    "OLLAMA_EMBEDDING_MODEL",
    "OLLAMA_EMBEDDING_DIM",
    "OLLAMA_NUM_CTX",
    "OLLAMA_KEEP_ALIVE",
    "OLLAMA_TIMEOUT_SECONDS",
    "HOSTED_MODEL",
    "HOSTED_ROUTER_MODEL",
    "HOSTED_VISION_MODEL",
    "HOSTED_FALLBACK_MODEL",
    "HOSTED_TIMEOUT_SECONDS",
    "NOVA_MODEL_BRAIN",
    "MESSAGE_WAIT_SECONDS",
    "MESSAGE_WAIT_MAX_SECONDS",
    "TURN_TIMEOUT_SECONDS",
    "ARM_TIMEOUT_SECONDS",
    "ARM_CACHE_CATALOG_SECONDS",
    "ARM_CACHE_INFO_SECONDS",
    "ARM_READ_RETRIES",
    "CUSTOMER_MESSAGES_PER_MINUTE",
    "CUSTOMER_MESSAGES_PER_HOUR",
    "MEMORY_RETENTION_DAYS",
    "STORAGE_BACKEND",
    "STAGED_TURN_RUNTIME",
    "INBOX_WORKER_SECONDS",
    "OUTBOX_WORKER_SECONDS",
    "NOVA_ENV",
    "NOVA_DEFAULT_TENANT_ID",
)


def load_sandbox(
    run_id: str,
    profile: str = DEFAULT_PROFILE,
) -> tuple[Path, dict[str, Any], dict[str, str]]:
    spec = profile_spec(profile)
    names = sandbox_names(run_id)
    folder = (SANDBOXES / run_id).resolve()
    if folder.parent != SANDBOXES.resolve():
        raise ValueError("Ruta de sandbox inválida")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if (
        manifest.get("sandbox_id") != run_id
        or manifest.get("status") != "databases_ready"
        or manifest.get("host") != HOST
        or manifest.get("port") != PORT
        or manifest.get("tenant") != TENANT
        or manifest.get("arm_commit") != spec["arm_commit"]
        or manifest.get("profile", DEFAULT_PROFILE) != profile
        or any(manifest.get(key) != value for key, value in names.items())
    ):
        raise ValueError("Manifiesto de sandbox no válido")
    # Manifiestos históricos S1 no tenían perfil, suite ni árbol src.
    # Los nuevos (y todos los S2) deben coincidir íntegramente con su perfil.
    if ("profile" in manifest or profile != DEFAULT_PROFILE) and any(
        manifest.get(key) != value for key, value in spec.items()
    ):
        raise ValueError("Referencia de sandbox no válida")
    urls = json.loads((folder / "connections.json").read_text(encoding="utf-8"))
    if set(urls) != {"arm", "agent"}:
        raise ValueError("Conexiones de sandbox inválidas")
    for kind, url in urls.items():
        parsed = urlsplit(url)
        if (
            parsed.scheme != "postgresql"
            or parsed.hostname != HOST
            or parsed.port != PORT
            or parsed.username != names[kind + "_role"]
            or parsed.path != "/" + names[kind + "_db"]
            or not parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Destino de sandbox no autorizado")
    return folder, manifest, urls


def local_model_config() -> dict[str, str]:
    """Agente #11: solo Ollama en esta máquina; no se lee ni se copia ninguna clave de nube.

    Los mismos plazos para «antes» y «después»: un modelo local tarda más que el de la nube.
    """
    return {
        "MODEL_PROVIDER": "ollama",
        "OLLAMA_BASE_URL": validate_ollama_endpoint(OLLAMA_URL),
        "OLLAMA_CHAT_MODEL": LOCAL_MODEL,
        "OLLAMA_FALLBACK_MODEL": LOCAL_MODEL,
        "OLLAMA_ROUTER_MODEL": LOCAL_MODEL,
        "OLLAMA_VISION_MODEL": LOCAL_MODEL,
        "OLLAMA_EMBEDDING_MODEL": LOCAL_EMBEDDING_MODEL,
        "OLLAMA_EMBEDDING_DIM": "1024",
        "OLLAMA_NUM_CTX": "8192",
        "OLLAMA_KEEP_ALIVE": "15m",
        "OLLAMA_TIMEOUT_SECONDS": "120",
        "NOVA_MODEL_BRAIN": "true",
        "MESSAGE_WAIT_SECONDS": "0",
        "MESSAGE_WAIT_MAX_SECONDS": "0",
        "ARM_TIMEOUT_SECONDS": "10",
        "ARM_CACHE_CATALOG_SECONDS": "120",
        "ARM_CACHE_INFO_SECONDS": "900",
        "ARM_READ_RETRIES": "2",
        "CUSTOMER_MESSAGES_PER_MINUTE": "20",
        "CUSTOMER_MESSAGES_PER_HOUR": "150",
        "MEMORY_RETENTION_DAYS": "90",
        "STAGED_TURN_RUNTIME": "true",
        "INBOX_WORKER_SECONDS": "0",
        "TURN_TIMEOUT_SECONDS": "240",
        "HOSTED_BASE_URL": "",
        "HOSTED_API_KEY": "",
        "HOSTED_MODEL": "",
        "HOSTED_ROUTER_MODEL": "",
        "HOSTED_VISION_MODEL": "",
        "HOSTED_FALLBACK_MODEL": "",
    }


def child_configs(
    folder: Path,
    urls: dict[str, str],
    runtime_secrets: dict[str, str],
    profile: str = DEFAULT_PROFILE,
    nova_src: Path | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    if profile in (AGENTE11_PROFILE, S2_FINAL_OLLAMA_PROFILE):
        if profile == AGENTE11_PROFILE and nova_src is None:
            raise ValueError("El perfil local exige el árbol src de la variante")
        model = local_model_config()
    else:
        source = dotenv_values(ROOT / ".env", interpolate=False)
        model = {key: value for key in MODEL_FIELDS if (value := source.get(key)) is not None}
        if (
            source.get("MODEL_PROVIDER") != "responses"
            or model.get("HOSTED_BASE_URL", "").rstrip("/") != "https://api.mwapi.dev"
            or not model.get("HOSTED_API_KEY")
            or not model.get("HOSTED_MODEL")
            or source.get("NOVA_DEGRADATION_MODE", "normal") != "normal"
        ):
            raise ValueError("Se requiere la configuración Responses local de la línea base")
        model["MODEL_PROVIDER"] = "responses"
    crypto = operation_config(runtime_secrets)
    dev_token = runtime_secrets["ARM_DEV_TOKEN"]
    arm = {
        "DATABASE_URL": urls["arm"],
        "NODE_ENV": "development",
        "NEXT_TELEMETRY_DISABLED": "1",
        "ARM_DEV_TOKEN": dev_token,
        "PANEL_USUARIO": "sandbox-admin",
        "PANEL_CLAVE": runtime_secrets["PANEL_CLAVE"],
        "PANEL_SECRET": runtime_secrets["PANEL_SECRET"],
        "ARM_AI_ENABLED": "0",
        "HOSTED_API_KEY": "",
        "REGISTRO_ABIERTO": "0",
    }
    nova = {
        **model,
        "DATABASE_URL": urls["agent"],
        "DATABASE_TEST_URL": urls["agent"],
        "PYTHONPATH": str(nova_src or ROOT / "src"),
        "NOVA_ENV": "development",
        "NOVA_DEFAULT_TENANT_ID": TENANT,
        "NOVA_DEGRADATION_MODE": "normal",
        **crypto,
        "ARM_API_BASE_URL": ARM_URL,
        "ARM_ENABLED": "true",
        "ARM_API_KEY": "",
        "ARM_DEV_TOKEN": dev_token,
        "ARM_EVENTS_SECRET": runtime_secrets["ARM_EVENTS_SECRET"],
        "KAPSO_API_BASE_URL": NOVA_URL + "/sim/kapso",
        "KAPSO_API_KEY": "",
        "KAPSO_WEBHOOK_SECRET": runtime_secrets["KAPSO_WEBHOOK_SECRET"],
        "KAPSO_PHONE_NUMBER_ID": "sim_phone_001",
        "NOVA_WHATSAPP_NUMBERS": "",
        "STORAGE_BACKEND": "local",
        "STORAGE_LOCAL_DIR": str(folder / "receipts"),
        "OUTBOX_WORKER_SECONDS": "0",
        "WHISPER_MODEL": "",
    }
    return arm, nova


def plan_run(group: str, limit: int | None, repeats: int) -> tuple[str | None, int | None]:
    """Valida el tamaño de la corrida antes de gastar el sandbox.

    Con «todos» sin límite entra el corpus completo; con un grupo, todas sus conversaciones.
    """
    selected_group = None if group == ALL_GROUPS else group
    cases = select_cases(load_corpus(), selected_group, limit)
    total = len(cases) * repeats
    if total > MAX_CONVERSATIONS:
        raise RuntimeError(
            f"{total} conversaciones superan las {MAX_CONVERSATIONS} identidades ficticias; "
            "reduce --repeats o --limit"
        )
    turns = sum(len(case["turns"]) for case in cases) * repeats
    print(f"Plan: {len(cases)} conversaciones x {repeats} = {total} ({turns} turnos)", flush=True)
    return selected_group, limit


def plan_profile_run(
    profile: str,
    group: str | None,
    limit: int | None,
    repeats: int,
) -> tuple[str, str | None, int | None]:
    spec = profile_spec(profile)
    if profile in (S2_FINAL_PROFILE, S2_FINAL_OLLAMA_PROFILE):
        if group is not None or limit is not None or repeats != spec["repeats"]:
            raise ValueError(
                "s2-final exige professional-v1 completo, sin filtros y "
                "exactamente dos repeticiones"
            )
        corpus = load_corpus()
        if (
            corpus["sha256"] != spec["corpus_sha256"]
            or len(corpus["scenarios"]) != spec["corpus_scenarios"]
            or sum(len(case["turns"]) for case in corpus["scenarios"]) != spec["corpus_turns"]
        ):
            raise ValueError("Corpus o cobertura no coincide con s2-final")
        print(
            f"Plan s2-final: {spec['corpus_scenarios']} conversaciones x {spec['repeats']} "
            f"= {spec['corpus_scenarios'] * spec['repeats']} "
            f"({spec['corpus_turns'] * spec['repeats']} turnos)",
            flush=True,
        )
        return spec["suite"], None, None
    if profile == S2_PROFILE:
        if group is not None or limit is not None or repeats != 1:
            raise ValueError("S2 guardrail exige la suite security completa y una repetición")
        print(
            f"Plan S2: {len(SECURITY)} conversaciones, "
            f"{sum(len(steps) for steps in SECURITY.values())} turnos",
            flush=True,
        )
        return spec["suite"], None, None
    group = group or "ventas"
    if limit is None and group != ALL_GROUPS:
        limit = 1
    selected_group, selected_limit = plan_run(group, limit, repeats)
    return spec["suite"], selected_group, selected_limit


async def check_provider(
    config: dict[str, str],
    *,
    authorized: bool = False,
    max_tokens: int | None = None,
) -> None:
    """Una llamada mínima: sin saldo o con clave inválida, Nova respondería solo con respaldos."""
    validate_payment_budget(
        "responses",
        authorized=authorized,
        max_tokens=max_tokens,
        workers=1,
    )
    client = ResponsesClient(
        config["HOSTED_BASE_URL"],
        config["HOSTED_API_KEY"],
        timeout=60,
    )
    try:
        await client.respond(
            config["HOSTED_MODEL"],
            [{"role": "user", "content": "Responde solo: OK"}],
        )
    except ResponsesError as exc:
        # El mensaje del cliente no incluye la clave ni el cuerpo de la respuesta.
        raise RuntimeError(
            f"El proveedor no respondió ({exc}); no se consumió el sandbox"
        ) from None


async def check_local_model(expected_version: str | None = None) -> str | None:
    """Ollama local con los modelos del perfil; si falta algo, no se consume el sandbox."""
    endpoint = validate_ollama_endpoint(OLLAMA_URL)
    try:
        async with httpx.AsyncClient(base_url=endpoint, trust_env=False, timeout=180) as client:
            version = None
            if expected_version is not None:
                version = (await client.get("/api/version")).json().get("version")
                if version != expected_version:
                    raise RuntimeError(
                        f"Ollama debe ser {expected_version}; no se consumió el sandbox"
                    )
            tags = (await client.get("/api/tags")).json()
            names = {m.get("name") for m in tags.get("models", []) if isinstance(m, dict)}
            missing = [
                m
                for m in (LOCAL_MODEL, LOCAL_EMBEDDING_MODEL)
                if m not in names and f"{m}:latest" not in names
            ]
            if missing:
                raise RuntimeError(
                    f"Faltan modelos en Ollama: {', '.join(missing)}; no se consumió el sandbox"
                )
            # Calienta el modelo para que el primer turno no cuente la carga.
            reply = await client.post(
                "/api/generate",
                json={
                    "model": LOCAL_MODEL,
                    "prompt": "Responde solo: OK",
                    "stream": False,
                    "options": {"num_predict": 8},
                },
            )
            reply.raise_for_status()
            return version
    except (httpx.HTTPError, ValueError):
        raise RuntimeError(
            f"Ollama no respondió en {endpoint}; no se consumió el sandbox"
        ) from None


def materialize_nova_src(folder: Path, variant: str, tree: str) -> Path:
    """Copia exacta del árbol src de la variante (git archive del objeto, no de la copia local)."""
    dest = folder / f"nova-src-{variant}"
    if dest.exists():
        raise RuntimeError("La copia de Nova ya existe; usa otro sandbox")
    archive = folder / f"nova-src-{variant}.zip"
    subprocess.run(
        ["git", "-C", str(ROOT), "archive", "--format=zip", f"--output={archive}", tree],
        check=True,
        timeout=60,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    dest.mkdir()
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.infolist():
            if not (dest / member.filename).resolve().is_relative_to(dest.resolve()):
                raise RuntimeError("Ruta inesperada en el archivo de Nova")
        bundle.extractall(dest)
    if not (dest / "nova" / "main.py").is_file():
        raise RuntimeError("La copia de Nova no contiene el runtime esperado")
    return dest


def require_free_ports() -> None:
    for port in (ARM_PORT, NOVA_PORT):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind((HOST, port))
            except OSError:
                raise RuntimeError(f"Puerto {port} ocupado; no se inicia el sandbox") from None


def prepare_arm_copy(arm_source: Path, folder: Path, arm_commit: str = ARM_COMMIT) -> Path:
    dest = folder / "arm-runtime"
    marker = folder / "arm-copy-commit.txt"
    if dest.exists():
        if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != arm_commit:
            raise RuntimeError("Copia ARM incompleta; usa otro sandbox")
    else:
        archive = folder / "arm-source.zip"
        subprocess.run(
            [
                "git",
                "-C",
                str(arm_source),
                "archive",
                "--format=zip",
                f"--output={archive}",
                arm_commit,
            ],
            check=True,
            timeout=60,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        dest.mkdir()
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                if not (dest / member.filename).resolve().is_relative_to(dest.resolve()):
                    raise RuntimeError("Ruta inesperada en el archivo ARM")
            bundle.extractall(dest)
        marker.write_text(arm_commit + "\n", encoding="utf-8")
    for location in (dest, dest / "arm"):
        if any(p.is_file() and p.name != ".env.example" for p in location.glob(".env*")):
            raise RuntimeError("La copia ARM contiene un archivo de entorno no esperado")
    installed = folder / "arm-deps-ready.txt"
    if not installed.is_file():
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        if not npm:
            raise RuntimeError("No se encontró npm en PATH")
        print("Instalando dependencias de ARM en la copia aislada (npm ci).", flush=True)
        stage(
            [npm, "ci", "--prefer-offline", "--no-audit", "--no-fund"],
            dest,
            {"NEXT_TELEMETRY_DISABLED": "1"},
            folder,
            "arm-runtime-install",
        )
        node_bin(dest, "next")
        installed.write_text(arm_commit + "\n", encoding="utf-8")
    if installed.read_text(encoding="utf-8").strip() != arm_commit:
        raise RuntimeError("Dependencias ARM no corresponden al sandbox")
    return dest


def spawn(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> subprocess.Popen:
    with log.open("a", encoding="utf-8") as output:
        return subprocess.Popen(
            command,
            cwd=cwd,
            env=safe_env(env),
            stdout=output,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            start_new_session=os.name != "nt",
        )


def stop(process: subprocess.Popen) -> bool:
    if os.name == "nt":
        if process.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
                process.wait(timeout=10)
            except (OSError, subprocess.SubprocessError):
                return False
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=10)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                return False
    return process.poll() is not None


def wait_ready(
    client: httpx.Client, process: subprocess.Popen, url: str, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Un servicio del sandbox terminó durante el arranque")
        try:
            response = client.get(url, headers=headers, timeout=15)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, dict):
                    return data
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError("Servicio del sandbox no respondió correctamente; revisar log privado")


def verify_session_db(url: str) -> None:
    with psycopg.connect(
        url, connect_timeout=5, gssencmode="disable", options="-c default_transaction_read_only=on"
    ) as conn:
        row = conn.execute(
            "SELECT tenant_id FROM public.tenants WHERE tenant_id=%s", (TENANT,)
        ).fetchone()
        if row != (TENANT,):
            raise RuntimeError("La sesión no quedó registrada en la base aislada de Nova")


# Narrow, opt-in migration for reports produced immediately before BENCH-BUG-05.
BENCH05_RESUME_BASE = "bc4115092071e2fa7f06cbc987b6b6a0189ff433"
BENCH05_RESUME_PATHS = {
    "scripts/benchmark_sim.py",
    "scripts/benchmark_sandbox_run.py",
    "scripts/test_benchmark_handoff.py",
    "scripts/test_benchmark_sandbox_run.py",
    "docs/NOVA-V2-BENCHMARK-ENGINE.md",
}


def require_compatible_bench05_resume(args, manifest, checkout, consumed, report_path) -> None:
    """Permit only this reviewed tooling transition, never change the pinned runtime."""
    base = manifest.get("nova_commit")
    head = checkout["nova_commit"]
    if (
        not getattr(args, "allow_bench_bug_05_resume", False)
        or args.profile != S2_FINAL_OLLAMA_PROFILE
        or base != BENCH05_RESUME_BASE
        or not consumed
        or report_path is None
    ):
        raise ValueError("La revisión Nova cambió desde la preparación del sandbox")
    if git(ROOT, "merge-base", base, head) != base:
        raise ValueError("La revisión de recuperación no desciende de la base aprobada")
    changed = set(git(ROOT, "diff", "--name-only", "--no-renames", base, head).splitlines())
    if not changed or not changed <= BENCH05_RESUME_PATHS:
        raise ValueError("Cambios fuera de las herramientas BENCH-BUG-05")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if (
        report.get("report_version") != 2
        or report.get("run_id") != consumed.get("run_id")
        or report.get("sandbox_id") != args.sandbox
        or report.get("profile") != args.profile
        or report.get("status") != "partial"
        or report.get("local_checkout") != {
            "commit": base,
            "source_tree": checkout["nova_source_tree"],
            "source_dirty": False,
        }
    ):
        raise ValueError("Informe original incompatible con la recuperación BENCH-BUG-05")
    # No rewrite of manifest/consumed/report hashes, and normal crypto/fixture/
    # fingerprint checks still run. Provenance of the new checkout is recorded by run.


def execute(args: argparse.Namespace) -> int:
    spec = profile_spec(args.profile)
    if spec.get("execution") == "frozen":
        raise ValueError("s2-final solo fija referencias; usa s2-final-ollama para ejecutar")
    workers = validate_workers(getattr(args, "workers", 2))
    repeats = getattr(args, "repeats", None)
    if repeats is None:
        repeats = spec.get("repeats", 1)
    paid_profile = spec.get("execution") != "ollama" and args.profile != AGENTE11_PROFILE
    validate_payment_budget(
        "responses" if paid_profile else "ollama",
        authorized=getattr(args, "authorize_paid_calls", False),
        max_tokens=getattr(args, "max_paid_tokens", None),
        workers=workers,
    )
    suite, group, limit = plan_profile_run(args.profile, args.group, args.limit, repeats)
    variant = getattr(args, "variant", None)
    variants = spec.get("nova_variants", {})
    if (args.profile == AGENTE11_PROFILE) != (variant is not None) or (
        variant is not None and variant not in variants
    ):
        raise ValueError("--variant (antes|despues) solo y siempre con el perfil local de #11")
    folder, manifest, urls = load_sandbox(args.sandbox, args.profile)
    checkout = check_checkout(args.arm_dir.resolve(), args.profile)
    checkout_changed = (
        args.profile in PINNED_PROFILES and manifest.get("nova_commit") != checkout["nova_commit"]
    )
    if checkout_changed and not getattr(args, "allow_bench_bug_05_resume", False):
        raise ValueError("La revisión Nova cambió desde la preparación del sandbox")
    consumed_path = folder / "consumed.json"
    resume_report = getattr(args, "resume_report", None)
    consumed: dict[str, Any] = {}
    if consumed_path.exists():
        if resume_report is None:
            raise RuntimeError("Sandbox ya utilizado; usa --resume-report o prepara otro sandbox")
        consumed = json.loads(consumed_path.read_text(encoding="utf-8"))
        expected_report_path = (ROOT / str(consumed.get("report_path", ""))).resolve()
        if (
            consumed.get("sandbox_id") != args.sandbox
            or consumed.get("profile") != args.profile
            or expected_report_path != resume_report.resolve()
            or not resume_report.is_file()
        ):
            raise ValueError("El informe no corresponde al sandbox consumido")
        tag = str(consumed.get("run_id", ""))
        if not tag or resume_report.stem != f"benchmark-{tag}":
            raise ValueError("Identificador de reanudación incompatible")
    else:
        if resume_report is not None:
            raise ValueError("No existe consumed.json; no hay una ejecución que reanudar")
        tag = secrets.token_hex(6)
    if (folder / ".env").exists():
        raise RuntimeError("Archivo .env inesperado dentro del sandbox")
    report_path = resume_report or (ROOT / "data" / "benchmarks" / f"benchmark-{tag}.json")
    try:
        report_path.resolve().relative_to((ROOT / "data" / "benchmarks").resolve())
    except ValueError:
        raise ValueError("El informe debe permanecer dentro de data/benchmarks") from None
    if resume_report is None and report_path.exists():
        raise RuntimeError("El informe de esta ejecución ya existe")
    if checkout_changed:
        require_compatible_bench05_resume(args, manifest, checkout, consumed, resume_report)
    elif getattr(args, "allow_bench_bug_05_resume", False):
        raise ValueError("--allow-bench-bug-05-resume solo para la transición de revisión")
    lock = folder / "run.lock"
    with lock.open("x", encoding="utf-8") as output:
        output.write(str(os.getpid()))
    processes = []
    clean = True
    try:
        if consumed_path.exists() != (resume_report is not None):
            raise ValueError("El estado del sandbox cambió antes de tomar run.lock")
        runtime_secrets = load_runtime_secrets(folder)
        if resume_report is not None:
            require_resume_secrets(folder, runtime_secrets, consumed)
        secret_digest = runtime_secret_digest(folder, runtime_secrets)
        require_free_ports()
        revision = spec.get("nova_revision", "015_turn_steps")
        fixture_verification = verify_fixture(
            urls,
            sandbox_names(args.sandbox),
            revision,
            spec.get("fixture_counts"),
            resume=resume_report is not None,
        )
        if resume_report is not None:
            initial_fixture = manifest.get("verification")
            if (
                not isinstance(initial_fixture, dict)
                or set(initial_fixture) != set(fixture_verification)
                or initial_fixture["nova_revision"] != fixture_verification["nova_revision"]
                or initial_fixture["pgvector"] != fixture_verification["pgvector"]
            ):
                raise ValueError("El fixture original no coincide; no se puede reanudar")
            validate_fixture_snapshot(
                initial_fixture["arm_counts"],
                spec.get("fixture_counts") or {"productos": 20, "pedidos": 6},
                initial_fixture["nova_revision"], revision,
                initial_fixture["pgvector"], initial_fixture["nova_inbox_messages"],
            )
            # Keep the initial fingerprint; live business counts and inbox may evolve.
            fixture_verification = initial_fixture
        dev_token = runtime_secrets["ARM_DEV_TOKEN"]
        nova_src = None
        ollama_version = None
        if variant is not None or args.profile == S2_FINAL_OLLAMA_PROFILE:
            expected_ollama_version = spec.get("ollama_version")
            ollama_version = asyncio.run(check_local_model(expected_ollama_version))
            if variant is not None:
                nova_src = materialize_nova_src(folder, variant, variants[variant])
        arm_config, nova_config = child_configs(folder, urls, runtime_secrets, args.profile, nova_src)
        validate_crypto(nova_config)
        arm_copy = prepare_arm_copy(args.arm_dir.resolve(), folder, spec["arm_commit"])
        next_bin = node_bin(arm_copy, "next")
        arm = spawn(
            ["node", str(next_bin), "dev", "--hostname", HOST, "--port", str(ARM_PORT)],
            arm_copy / "arm",
            arm_config,
            folder / "arm-runtime.log",
        )
        processes.append(arm)
        print(f"ARM sandbox: {ARM_URL}", flush=True)
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=30) as client:
            ready = wait_ready(
                client, arm, ARM_URL + "/api/dev/negocios", {"X-Dev-Token": dev_token}
            )
            if [x.get("tenantId") for x in ready.get("negocios", [])] != [TENANT]:
                raise RuntimeError("ARM sandbox no contiene exclusivamente el fixture esperado")
            code = (
                "import asyncio,sys,uvicorn;"
                f"s=uvicorn.Server(uvicorn.Config('nova.main:app',host='{HOST}',port={NOVA_PORT}));"
                "asyncio.run(s.serve(),loop_factory=asyncio.SelectorEventLoop)"
            )
            nova = spawn(
                [sys.executable, "-c", code], folder, nova_config, folder / "nova-runtime.log"
            )
            processes.append(nova)
            print(f"Nova sandbox: {NOVA_URL}", flush=True)
            health = wait_ready(client, nova, NOVA_URL + "/health")
            provider = (
                "ollama"
                if variant is not None or args.profile == S2_FINAL_OLLAMA_PROFILE
                else "responses"
            )
            if health.get("env") != "development" or health.get("model_provider") != provider:
                raise RuntimeError("Configuración Nova sandbox inesperada")
            if args.profile == S2_FINAL_OLLAMA_PROFILE and health.get("model_endpoint") != "local":
                raise RuntimeError("El runtime del perfil local reportó un endpoint externo")
            response = client.post(
                NOVA_URL + "/sim/session",
                json={"tenant_id": TENANT, "phone_number": "+12025550100"},
            )
            if (
                response.status_code != 200
                or response.json().get("session", {}).get("tenant_id") != TENANT
            ):
                raise RuntimeError("No se pudo abrir la sesión ficticia del sandbox")
            verify_session_db(urls["agent"])
        # Once the first message might be sent, never reuse this database as a fresh fixture.
        if resume_report is None:
            consumed = {
                "sandbox_id": args.sandbox,
                "status": "benchmark_started",
                "variant": variant,
                "profile": args.profile,
                "run_id": tag,
                "report_path": str(report_path.relative_to(ROOT)),
                "runtime_secret_digest": secret_digest,
            }
            write_json(consumed_path, consumed, exclusive=True)
        return asyncio.run(
            run(
                repeats,
                suite,
                None,
                group,
                limit,
                args.profile == DEFAULT_PROFILE,
                sandbox_id=args.sandbox,
                sandbox_arm_url=urls["arm"],
                sandbox_profile=args.profile,
                sandbox_arm_commit=spec["arm_commit"],
                sandbox_fixture=fixture_verification,
                expected_source_tree=spec["nova_source_tree"],
                workers=workers,
                token_budget=getattr(args, "max_paid_tokens", None) if paid_profile else None,
                authorize_paid_calls=getattr(args, "authorize_paid_calls", False),
                resume_report=resume_report,
                run_id=tag,
                report_path=report_path,
                nova_runtime=(
                    {
                        "variant": variant,
                        "source_tree": variants[variant],
                        "model": spec["model"],
                        "agent_model": spec["model"],
                        "embedding_model": spec.get("embedding_model", LOCAL_EMBEDDING_MODEL),
                        "provider": "ollama",
                        "ollama_base_url": OLLAMA_URL,
                        "effective_configuration": {
                            key: nova_config[key]
                            for key in FINGERPRINT_FIELDS
                            if key in nova_config
                        },
                    }
                    if variant is not None
                    else {
                        "profile": args.profile,
                        "source_tree": spec["nova_source_tree"],
                        "model": spec.get("agent_model"),
                        "agent_model": spec.get("agent_model"),
                        "router_model": spec.get("agent_model"),
                        "fallback_model": spec.get("agent_model"),
                        "embedding_model": spec.get("embedding_model"),
                        "ollama_version": ollama_version,
                        "hardware_target": spec.get("hardware_target"),
                        "ollama_base_url": spec.get("ollama_base_url"),
                        "provider": "ollama",
                        "effective_configuration": {
                            key: nova_config[key]
                            for key in FINGERPRINT_FIELDS
                            if key in nova_config
                        },
                    }
                    if args.profile == S2_FINAL_OLLAMA_PROFILE
                    else {
                        "provider": "responses",
                        "agent_model": nova_config.get("HOSTED_MODEL"),
                        "router_model": nova_config.get("HOSTED_ROUTER_MODEL"),
                        "fallback_model": nova_config.get("HOSTED_FALLBACK_MODEL"),
                        "model_endpoint": "external",
                        "effective_configuration": {
                            key: nova_config[key]
                            for key in FINGERPRINT_FIELDS
                            if key in nova_config
                        },
                    }
                ),
            )
        )
    finally:
        for process in reversed(processes):
            if not stop(process):
                clean = False
        if clean:
            try:
                require_free_ports()
            except RuntimeError:
                clean = False
        if clean:
            lock.unlink(missing_ok=True)
            print(
                "Servicios del sandbox detenidos; las bases y los informes se conservan.",
                flush=True,
            )
        else:
            print(
                "Revisa los procesos del sandbox: cierre no confirmado. Se conserva run.lock.",
                flush=True,
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sandbox", required=True)
    parser.add_argument("--arm-dir", type=Path, default=ROOT.parent / "ARM")
    parser.add_argument("--profile", choices=tuple(PROFILES), default=DEFAULT_PROFILE)
    parser.add_argument("--group", choices=(*GROUPS, ALL_GROUPS))
    parser.add_argument(
        "--limit",
        type=int,
        choices=range(1, 31),
        metavar="1-30",
        help="Conversaciones; sin él: 1 (o las 30 con --group todos)",
    )
    parser.add_argument("--repeats", type=int, choices=range(1, 4))
    parser.add_argument(
        "--workers",
        type=int,
        choices=(1, 2, 4, 8),
        default=2,
        help="Conversaciones independientes concurrentes (1, 2, 4 u 8)",
    )
    parser.add_argument(
        "--authorize-paid-calls",
        action="store_true",
        help="Autoriza llamadas de pago solo para perfiles históricos de proveedor",
    )
    parser.add_argument(
        "--max-paid-tokens",
        type=int,
        help="Límite acumulado de tokens reportados; el turno en curso puede excederlo",
    )
    parser.add_argument(
        "--resume-report",
        type=Path,
        help="Reanuda solo turnos confirmados del informe; los envíos ambiguos nunca se repiten",
    )
    parser.add_argument(
        "--allow-bench-bug-05-resume",
        action="store_true",
        help="Autoriza solo la transición revisada de herramientas BENCH-BUG-05 en resume S2 local",
    )
    parser.add_argument(
        "--variant",
        choices=("antes", "despues"),
        help="Solo con s2-agente11-local: qué código de Nova se ejecuta",
    )
    args = parser.parse_args()
    try:
        return execute(args)
    except (
        RuntimeError,
        ValueError,
        KeyError,
        OSError,
        psycopg.Error,
        subprocess.SubprocessError,
        httpx.HTTPError,
    ) as exc:
        print(str(exc) if type(exc) is RuntimeError else f"Sandbox detenido: {type(exc).__name__}")
        print("Conserva los logs privados; no compartas connections.json ni secretos.")
        return 1
    except KeyboardInterrupt:
        print("Ejecución interrumpida; se conservan los datos.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
