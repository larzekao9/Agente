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
from benchmark_corpus import CORPUS_PATH, CORPUS_V2_PATH, GROUPS_V2, load_corpus, select_cases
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
    S2_PROFILE,
    S3_FASE0_PROFILE,
    SANDBOXES,
    TENANT,
    check_checkout,
    node_bin,
    profile_spec,
    safe_env,
    sandbox_names,
    stage,
    verify_fixture,
    write_json,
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
    "ARM_CACHE_CATALOG_SECONDS",
    "ARM_CACHE_INFO_SECONDS",
    "ARM_READ_RETRIES",
    "CUSTOMER_MESSAGES_PER_MINUTE",
    "CUSTOMER_MESSAGES_PER_HOUR",
    "MEMORY_RETENTION_DAYS",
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
        "OLLAMA_BASE_URL": OLLAMA_URL,
        "OLLAMA_CHAT_MODEL": LOCAL_MODEL,
        "OLLAMA_FALLBACK_MODEL": LOCAL_MODEL,
        "OLLAMA_ROUTER_MODEL": LOCAL_MODEL,
        "OLLAMA_EMBEDDING_MODEL": LOCAL_EMBEDDING_MODEL,
        "OLLAMA_TIMEOUT_SECONDS": "120",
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
    dev_token: str,
    profile: str = DEFAULT_PROFILE,
    nova_src: Path | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    if profile in {AGENTE11_PROFILE, S3_FASE0_PROFILE}:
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
    arm = {
        "DATABASE_URL": urls["arm"],
        "NODE_ENV": "development",
        "NEXT_TELEMETRY_DISABLED": "1",
        "ARM_DEV_TOKEN": dev_token,
        "PANEL_USUARIO": "sandbox-admin",
        "PANEL_CLAVE": secrets.token_hex(32),
        "PANEL_SECRET": secrets.token_hex(32),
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
        "ARM_API_BASE_URL": ARM_URL,
        "ARM_API_KEY": "",
        "ARM_DEV_TOKEN": dev_token,
        "ARM_EVENTS_SECRET": secrets.token_hex(32),
        "KAPSO_API_BASE_URL": NOVA_URL + "/sim/kapso",
        "KAPSO_API_KEY": "",
        "KAPSO_WEBHOOK_SECRET": secrets.token_hex(32),
        "KAPSO_PHONE_NUMBER_ID": "sim_phone_001",
        "NOVA_WHATSAPP_NUMBERS": "",
        "STORAGE_BACKEND": "local",
        "STORAGE_LOCAL_DIR": str(folder / "receipts"),
        "OUTBOX_WORKER_SECONDS": "0",
        "WHISPER_MODEL": "",
        **(
            {
                "OPERATION_KEYS": json.dumps({"sandbox": secrets.token_hex(32)}),
                "OPERATION_ACTIVE_KEY": "sandbox",
            }
            if profile == S3_FASE0_PROFILE
            else {}
        ),
    }
    return arm, nova


def plan_run(
    group: str, limit: int | None, repeats: int, suite: str = "professional"
) -> tuple[str | None, int | None]:
    """Valida el tamaño de la corrida antes de gastar el sandbox.

    Con «todos» sin límite entra el corpus completo; con un grupo, todas sus conversaciones.
    """
    selected_group = None if group == ALL_GROUPS else group
    corpus_path = CORPUS_V2_PATH if suite == "realistic" else CORPUS_PATH
    cases = select_cases(load_corpus(corpus_path), selected_group, limit)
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
    if profile == S2_PROFILE:
        if group is not None or limit is not None or repeats != 1:
            raise ValueError("S2 guardrail exige la suite security completa y una repetición")
        print(
            f"Plan S2: {len(SECURITY)} conversaciones, "
            f"{sum(len(steps) for steps in SECURITY.values())} turnos",
            flush=True,
        )
        return spec["suite"], None, None
    if profile == S3_FASE0_PROFILE:
        group = group or ALL_GROUPS
        selected_group, selected_limit = plan_run(group, limit, repeats, suite=spec["suite"])
        return spec["suite"], selected_group, selected_limit
    group = group or "ventas"
    if limit is None and group != ALL_GROUPS:
        limit = 1
    selected_group, selected_limit = plan_run(group, limit, repeats, suite=spec["suite"])
    return spec["suite"], selected_group, selected_limit


async def check_provider(config: dict[str, str]) -> None:
    """Una llamada mínima: sin saldo o con clave inválida, Nova respondería solo con respaldos."""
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


async def check_local_model() -> None:
    """Ollama local con los modelos del perfil; si falta algo, no se consume el sandbox."""
    try:
        async with httpx.AsyncClient(base_url=OLLAMA_URL, trust_env=False, timeout=180) as client:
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
    except (httpx.HTTPError, ValueError):
        raise RuntimeError(
            f"Ollama no respondió en {OLLAMA_URL}; no se consumió el sandbox"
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


def execute(args: argparse.Namespace) -> int:
    spec = profile_spec(args.profile)
    suite, group, limit = plan_profile_run(args.profile, args.group, args.limit, args.repeats)
    variant = getattr(args, "variant", None)
    variants = spec.get("nova_variants", {})
    if (args.profile == AGENTE11_PROFILE) != (variant is not None) or (
        variant is not None and variant not in variants
    ):
        raise ValueError("--variant (antes|despues) solo y siempre con el perfil local de #11")
    folder, manifest, urls = load_sandbox(args.sandbox, args.profile)
    checkout = check_checkout(args.arm_dir.resolve(), args.profile)
    if args.profile in PINNED_PROFILES and manifest.get("nova_commit") != checkout["nova_commit"]:
        raise ValueError("La revisión Nova cambió desde la preparación del sandbox")
    if (folder / "consumed.json").exists():
        raise RuntimeError("Sandbox ya utilizado; prepara otro para conservar el estado inicial")
    if (folder / ".env").exists():
        raise RuntimeError("Archivo .env inesperado dentro del sandbox")
    lock = folder / "run.lock"
    with lock.open("x", encoding="utf-8") as output:
        output.write(str(os.getpid()))
    processes = []
    clean = True
    try:
        require_free_ports()
        revision = spec.get("nova_revision", "015_turn_steps")
        verify_fixture(urls, sandbox_names(args.sandbox), revision)
        dev_token = secrets.token_hex(32)
        nova_src = None
        is_local = args.profile in {AGENTE11_PROFILE, S3_FASE0_PROFILE}
        if is_local:
            asyncio.run(check_local_model())
        if variant is not None:
            nova_src = materialize_nova_src(folder, variant, variants[variant])
        arm_config, nova_config = child_configs(folder, urls, dev_token, args.profile, nova_src)
        if not is_local:
            asyncio.run(check_provider(nova_config))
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
            provider = "ollama" if is_local else "responses"
            if health.get("env") != "development" or health.get("model_provider") != provider:
                raise RuntimeError("Configuración Nova sandbox inesperada")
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
        consumed = {"sandbox_id": args.sandbox, "status": "benchmark_started", "variant": variant}
        write_json(folder / "consumed.json", consumed, exclusive=True)
        return asyncio.run(
            run(
                args.repeats,
                suite,
                None,
                group,
                limit,
                args.profile == DEFAULT_PROFILE,
                sandbox_id=args.sandbox,
                sandbox_arm_url=urls["arm"],
                sandbox_profile=args.profile,
                sandbox_arm_commit=spec["arm_commit"],
                expected_source_tree=spec["nova_source_tree"],
                nova_runtime=(
                    {
                        "variant": variant,
                        "source_tree": variants[variant],
                        "model": spec["model"],
                        "provider": "ollama",
                    }
                    if variant is not None
                    else (
                        {
                            "source_tree": spec["nova_source_tree"],
                            "model": spec["model"],
                            "provider": "ollama",
                        }
                        if args.profile == S3_FASE0_PROFILE
                        else None
                    )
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
    parser.add_argument("--group", choices=(*GROUPS_V2, ALL_GROUPS))
    parser.add_argument(
        "--limit",
        type=int,
        choices=range(1, 61),
        metavar="1-60",
        help="Conversaciones; sin él: 1 (o todas con --group todos)",
    )
    parser.add_argument("--repeats", type=int, choices=range(1, 4), default=1)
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
