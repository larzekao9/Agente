"""Provision fresh local benchmark databases without touching existing business data.

Creates only new roles/databases on the existing local PostgreSQL 5433 instance.
Never drops, truncates, resets or clones an existing database. No model calls.
Private connection information stays inside the gitignored sandbox directory.
"""

import argparse
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

import psycopg
from benchmark_corpus import load_corpus
from benchmark_sandbox_secrets import create_runtime_secrets, write_private_json
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
SANDBOXES = ROOT / "data" / "benchmarks" / "sandboxes"
SOURCE_TREE = "7630e1ab3fcdb64e8e162fea046332462e6a01bd"
ARM_COMMIT = "4baa5aaf6b50b82e8c63d217b75a104cda0c5906"
DEFAULT_PROFILE = "s1-baseline"
S2_PROFILE = "s2-guardrail"
S2_FINAL_PROFILE = "s2-final"
S2_FINAL_OLLAMA_PROFILE = "s2-final-ollama"
NOVA_V2_COMMIT = "f2675c0c6e7da4189b4f7a10181e520df14b1f3e"
NOVA_V2_SOURCE_TREE = "9c7009eb74baba715796eab951ad9e54378eeb6c"
NOVA_V2_ARM_COMMIT = "48b71b1b5910005165e9cc974bbccfe2855ae84e"
PROFESSIONAL_V1_SHA256 = "f70104f7cf97f409b9857912dd952cbf929814716313b7090778b390e2c088d5"
SEMANTIC_V1_PROMPT_SHA256 = "4030837822feaaecfc8939150bbe5c57a2f5b64759d99b6e91aeed53d9d66436"
# Agente #11: informe antes/después con un modelo local. Misma base de laboratorio que S2.
AGENTE11_PROFILE = "s2-agente11-local"
LOCAL_MODEL = "qwen3:8b"
LOCAL_EMBEDDING_MODEL = "bge-m3"
OLLAMA_URL = "http://127.0.0.1:11434"
S2_FINAL_SPEC = {
    "nova_reference": NOVA_V2_COMMIT,
    "nova_source_tree": NOVA_V2_SOURCE_TREE,
    "arm_commit": NOVA_V2_ARM_COMMIT,
    "suite": "professional",
    "nova_revision": "026_provisional_media",
    "corpus_sha256": PROFESSIONAL_V1_SHA256,
    "corpus_scenarios": 30,
    "corpus_turns": 61,
    "repeats": 2,
    "agent_model": LOCAL_MODEL,
    "embedding_model": LOCAL_EMBEDDING_MODEL,
    "ollama_version": "0.40.24",
    "hardware_target": {
        "gpu": "RTX 4060 8 GB",
        "cpu": "i5-13400",
        "ram_gb": 16,
    },
    "judge_version": "semantic-v1",
    "judge_prompt_sha256": SEMANTIC_V1_PROMPT_SHA256,
    "fixture_counts": {
        "productos": 20,
        "pedidos": 6,
        "clientes": 5,
        "comprobantes": 4,
        "ventas": 3,
    },
}
PROFILES: dict[str, dict[str, Any]] = {
    DEFAULT_PROFILE: {
        "nova_source_tree": SOURCE_TREE,
        "arm_commit": ARM_COMMIT,
        "suite": "professional",
    },
    S2_PROFILE: {
        "nova_source_tree": "a0063f3bfc83f3445c1047a5fbfff9d045264c22",
        "nova_reference": "7b20f3bee40a9761ccd7513c97ab7d693c102353",
        "arm_commit": "c5223724267814b3216baedeec86a1463d873c67",
        "suite": "security",
    },
    AGENTE11_PROFILE: {
        # Árbol src del checkout que prepara y ejecuta (el «después», 0a320c2: 9534dfc más las
        # correcciones que mostró la primera corrida local).
        "nova_source_tree": "14b2452c7d0d066a43e85c96257d9ff9280344c1",
        # Commit «antes» (8918662): migraciones y dependencias idénticas al checkout.
        "nova_reference": "8918662fed77f9801a938de5c159c68648a39daf",
        "nova_variants": {
            "antes": "a8feab9f8542d3d49a9f26e388c995ebd9cae12c",
            "despues": "14b2452c7d0d066a43e85c96257d9ff9280344c1",
        },
        "nova_revision": "017_handoff_clock",
        "model": LOCAL_MODEL,
        "arm_commit": "c5223724267814b3216baedeec86a1463d873c67",
        "suite": "professional",
    },
    S2_FINAL_PROFILE: {
        **S2_FINAL_SPEC,
        "execution": "frozen",
    },
    S2_FINAL_OLLAMA_PROFILE: {
        **S2_FINAL_SPEC,
        "execution": "ollama",
        "model_provider": "ollama",
        "ollama_base_url": OLLAMA_URL,
    },
}
# Perfiles que exigen herramientas de evaluación sin cambios y migraciones de referencia.
PINNED_PROFILES = (S2_PROFILE, AGENTE11_PROFILE, S2_FINAL_PROFILE, S2_FINAL_OLLAMA_PROFILE)
HOST, PORT = "127.0.0.1", 5433
TENANT = "ferreteria-prueba"
ENV_ALLOW = {
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "COMSPEC",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS",
    "HOMEDRIVE",
    "HOMEPATH",
}


def sandbox_names(run_id: str) -> dict[str, str]:
    if not re.fullmatch(r"[a-f0-9]{12}", run_id):
        raise ValueError("Identificador de sandbox inválido")
    return {
        "arm_db": f"nova_eval_arm_{run_id}",
        "agent_db": f"nova_eval_agent_{run_id}",
        "arm_role": f"nova_eval_a_{run_id}",
        "agent_role": f"nova_eval_n_{run_id}",
    }


def safe_env(overrides: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in ENV_ALLOW}
    env["PGGSSENCMODE"] = "disable"
    env.update(overrides)
    return env


def git(path: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(path), *args],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=15,
    ).strip()


def profile_spec(profile: str) -> dict[str, Any]:
    if profile not in PROFILES:
        raise ValueError("Perfil de sandbox desconocido")
    return PROFILES[profile].copy()


def verify_profile_corpus(profile: str) -> dict[str, Any] | None:
    spec = profile_spec(profile)
    if "corpus_sha256" not in spec:
        return None
    corpus = load_corpus()
    scenarios = corpus["scenarios"]
    turns = sum(len(case["turns"]) for case in scenarios)
    if (
        corpus["sha256"] != spec["corpus_sha256"]
        or len(scenarios) != spec["corpus_scenarios"]
        or turns != spec["corpus_turns"]
    ):
        raise ValueError("Corpus o cobertura no coincide con el perfil congelado")
    return {
        "corpus_sha256": corpus["sha256"],
        "scenarios": len(scenarios),
        "turns": turns,
    }


def validate_fixture_snapshot(
    counts: dict[str, int],
    expected_counts: dict[str, int],
    revision: str,
    expected_revision: str,
    pgvector: str | None,
    inbox_count: int,
    *,
    resume: bool = False,
) -> None:
    if any(
        type(counts.get(table)) is not int or counts[table] < 0
        or (not resume and counts[table] != expected)
        for table, expected in expected_counts.items()
    ):
        raise RuntimeError("Fixture ARM incompleto")
    if (
        revision != expected_revision or not pgvector or inbox_count < 0
        or (not resume and inbox_count != 0)
    ):
        raise RuntimeError("Migraciones o estado inicial de Nova inesperados")


def check_checkout(arm: Path, profile: str = DEFAULT_PROFILE) -> dict[str, Any]:
    spec = profile_spec(profile)
    if git(ROOT, "rev-parse", "HEAD:src") != spec["nova_source_tree"]:
        raise ValueError("Nova no coincide con el runtime congelado")
    if git(ROOT, "status", "--porcelain", "--", "src", "migrations", "uv.lock", "pyproject.toml"):
        raise ValueError("Hay cambios locales en runtime, dependencias o migraciones de Nova")
    if profile in PINNED_PROFILES:
        if git(
            ROOT,
            "diff",
            "--name-only",
            spec["nova_reference"],
            "HEAD",
            "--",
            "migrations",
            "uv.lock",
            "pyproject.toml",
            "scripts/benchmark_cases.py",
        ):
            raise ValueError("Dependencias, migraciones o suite S2 no coinciden con la referencia")
        if git(ROOT, "status", "--porcelain", "--", "scripts"):
            raise ValueError("Hay cambios locales en herramientas de evaluación")
    if git(arm, "rev-parse", "HEAD") != spec["arm_commit"]:
        raise ValueError("ARM no coincide con la revisión del laboratorio")
    if git(arm, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Hay cambios locales en archivos versionados de ARM")
    return {"nova_commit": git(ROOT, "rev-parse", "HEAD"), **spec, "profile": profile}


def node_bin(arm: Path, package: str) -> Path:
    directory = (arm / "node_modules" / package).resolve()
    metadata = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise ValueError(f"Metadatos de paquete inválidos: {package}")
    entry = metadata.get("bin")
    if isinstance(entry, dict):
        entry = entry.get(package)
    if not isinstance(entry, str):
        raise ValueError(f"Metadatos de ejecutable inválidos: {package}")
    executable = (directory / entry).resolve()
    if not executable.is_relative_to(directory) or not executable.is_file():
        raise ValueError(f"Ejecutable local no disponible: {package}")
    return executable


def connection_url(role: str, password: str, database: str) -> str:
    # Passwords are locally generated hex; no quoting ambiguity in connection URLs.
    if not re.fullmatch(r"[a-z0-9_]+", role) or not re.fullmatch(r"[a-z0-9_]+", database):
        raise ValueError("Nombre de conexión inválido")
    if not re.fullmatch(r"[a-f0-9]{64}", password):
        raise ValueError("Contraseña de sandbox inválida")
    return f"postgresql://{role}:{password}@{HOST}:{PORT}/{database}"


def write_json(path: Path, value: dict[str, Any], *, exclusive: bool = False) -> None:
    with path.open("x" if exclusive else "w", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=False, indent=2)
    if os.name != "nt":
        path.chmod(0o600)


def create_databases(run_id: str, passwords: dict[str, str], admin_password: str) -> None:
    names = sandbox_names(run_id)
    with psycopg.connect(
        host=HOST,
        port=PORT,
        dbname="postgres",
        user="postgres",
        password=admin_password,
        autocommit=True,
        connect_timeout=5,
        gssencmode="disable",
    ) as admin:
        identity = admin.execute(
            "SELECT current_database(), current_user, inet_server_port(), "
            "(SELECT rolsuper FROM pg_roles WHERE rolname = current_user)"
        ).fetchone()
        if identity != ("postgres", "postgres", PORT, True):
            raise RuntimeError("No se verificó el administrador PostgreSQL local")
        for kind in ("arm", "agent"):
            db, role = names[kind + "_db"], names[kind + "_role"]
            if admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (db,)).fetchone():
                raise RuntimeError("La base de sandbox ya existe; no se reutiliza")
            if admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                raise RuntimeError("El rol de sandbox ya existe; no se reutiliza")
        for kind in ("arm", "agent"):
            db, role = names[kind + "_db"], names[kind + "_role"]
            admin.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                    "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
                ).format(sql.Identifier(role), sql.Literal(passwords[kind]))
            )
            admin.execute(
                sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(
                    sql.Identifier(db), sql.Identifier(role)
                )
            )
            admin.execute(
                sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db))
            )
            print(f"Creada base aislada: {db}", flush=True)

    with psycopg.connect(
        host=HOST,
        port=PORT,
        dbname=names["agent_db"],
        user="postgres",
        password=admin_password,
        autocommit=True,
        connect_timeout=5,
        gssencmode="disable",
    ) as conn:
        if conn.execute("SELECT current_database()").fetchone() != (names["agent_db"],):
            raise RuntimeError("Destino de extensión inesperado")
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")


def verify_connection(url: str, db: str, role: str, *, empty: bool = False) -> None:
    with psycopg.connect(
        url,
        autocommit=True,
        connect_timeout=5,
        gssencmode="disable",
        options="-c default_transaction_read_only=on",
    ) as conn:
        if conn.execute(
            "SELECT current_database(), current_user, inet_server_port()"
        ).fetchone() != (db, role, PORT):
            raise RuntimeError("Destino de sandbox inesperado")
        if empty and conn.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname='public'"
        ).fetchone() != (0,):
            raise RuntimeError("La base recién creada no está vacía")


def verify_fixture(
    urls: dict[str, str],
    names: dict[str, str],
    revision_expected: str = "015_turn_steps",
    fixture_counts: dict[str, int] | None = None,
    *,
    resume: bool = False,
) -> dict[str, Any]:
    for kind in ("arm", "agent"):
        verify_connection(urls[kind], names[kind + "_db"], names[kind + "_role"])
    options = "-c default_transaction_read_only=on"
    with psycopg.connect(
        urls["arm"],
        connect_timeout=5,
        gssencmode="disable",
        options=options,
    ) as conn:
        tenants = conn.execute(
            "SELECT tenant_id FROM public.negocios ORDER BY tenant_id"
        ).fetchall()
        if tenants != [(TENANT,)]:
            raise RuntimeError("Fixture ARM inesperado")
        counts: dict[str, int] = {}
        for table in ("productos", "pedidos", "clientes", "comprobantes", "ventas"):
            result = conn.execute(
                sql.SQL("SELECT count(*) FROM public.{} WHERE tenant_id=%s").format(
                    sql.Identifier(table)
                ),
                (TENANT,),
            ).fetchone()
            if result is None or type(result[0]) is not int:
                raise RuntimeError("No se pudo contar el fixture ARM")
            counts[table] = result[0]
        expected_counts = fixture_counts or {"productos": 20, "pedidos": 6}
    with psycopg.connect(
        urls["agent"],
        connect_timeout=5,
        gssencmode="disable",
        options=options,
    ) as conn:
        revision_row = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()
        if revision_row is None or not isinstance(revision_row[0], str):
            raise RuntimeError("No se pudo leer la revisión de Nova")
        revision = revision_row[0]
        vector = conn.execute(
            "SELECT extversion FROM pg_extension WHERE extname='vector'"
        ).fetchone()
        vector_version = vector[0] if vector is not None else None
        if not isinstance(vector_version, str):
            raise RuntimeError("No se pudo leer la versión de pgvector")
        inbox_row = conn.execute("SELECT count(*) FROM public.inbox_messages").fetchone()
        if inbox_row is None or type(inbox_row[0]) is not int:
            raise RuntimeError("No se pudo verificar la bandeja inicial de Nova")
        inbox = inbox_row[0]
        validate_fixture_snapshot(
            counts,
            expected_counts,
            revision,
            revision_expected,
            vector_version,
            inbox,
            resume=resume,
        )
    return {
        "arm_counts": counts,
        "nova_revision": revision,
        "pgvector": vector_version,
        "nova_inbox_messages": inbox,
    }


def stage(command: list[str], cwd: Path, env: dict[str, str], folder: Path, name: str) -> None:
    print(f"Ejecutando: {name}", flush=True)
    with (folder / f"{name}.log").open("w", encoding="utf-8") as output:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=safe_env(env),
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=300,
            check=False,
        )
    if result.returncode != 0:
        raise RuntimeError(f"Falló {name} (código {result.returncode}); log privado en el sandbox")


def prepare(arm: Path, profile: str = DEFAULT_PROFILE) -> int:
    arm = arm.resolve()
    verify_profile_corpus(profile)
    metadata = check_checkout(arm, profile)
    drizzle = node_bin(arm, "drizzle-kit")
    tsx = node_bin(arm, "tsx")
    run_id = secrets.token_hex(6)
    names = sandbox_names(run_id)
    folder = SANDBOXES / run_id
    folder.mkdir(parents=True, mode=0o700, exist_ok=False)
    create_runtime_secrets(folder)
    passwords = {kind: secrets.token_hex(32) for kind in ("arm", "agent")}
    urls = {
        kind: connection_url(names[kind + "_role"], passwords[kind], names[kind + "_db"])
        for kind in passwords
    }
    manifest = {
        "sandbox_id": run_id,
        **names,
        **metadata,
        "status": "preparing",
        "host": HOST,
        "port": PORT,
        "tenant": TENANT,
    }
    write_json(folder / "manifest.json", manifest, exclusive=True)
    write_private_json(folder / "connections.json", urls)
    print(f"Sandbox: {run_id}", flush=True)
    try:
        password = getpass.getpass("Contraseña del usuario postgres local (no se guarda): ")
        if not password:
            raise ValueError("Se requiere la contraseña del administrador local")
        create_databases(run_id, passwords, password)
        del password
        for kind in urls:
            verify_connection(urls[kind], names[kind + "_db"], names[kind + "_role"], empty=True)
        arm_env = {
            "DATABASE_URL": urls["arm"],
            "ARM_AI_ENABLED": "0",
            "HOSTED_API_KEY": "",
            "REGISTRO_ABIERTO": "0",
        }
        nova_env = {
            "DATABASE_URL": urls["agent"],
            "NOVA_ENV": "development",
            "HOSTED_API_KEY": "",
            "MODEL_PROVIDER": "responses",
        }
        stage(["node", str(drizzle), "migrate"], arm / "arm", arm_env, folder, "arm-migrate")
        stage(["node", str(tsx), "scripts/ferreteria-prueba.ts"], arm, arm_env, folder, "arm-seed")
        stage(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            ROOT,
            nova_env,
            folder,
            "nova-migrate",
        )
        manifest["verification"] = verify_fixture(
            urls,
            names,
            metadata.get("nova_revision", "015_turn_steps"),
            metadata.get("fixture_counts"),
        )
        manifest["status"] = "databases_ready"
        print(json.dumps(manifest["verification"], ensure_ascii=False, indent=2))
        return 0
    except (RuntimeError, ValueError, OSError, psycopg.Error, subprocess.SubprocessError) as exc:
        manifest["status"] = "failed"
        manifest["error_type"] = type(exc).__name__
        # Only our fixed RuntimeError/ValueError messages are printed, no database URL.
        print(
            str(exc) if type(exc) is RuntimeError else f"Preparación detenida: {type(exc).__name__}"
        )
        print("No se eliminó ninguna base; conserva el ID para diagnosticar.")
        return 1
    finally:
        write_json(folder / "manifest.json", manifest)
        print(f"Manifiesto: {folder / 'manifest.json'}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm-dir", type=Path, default=ROOT.parent / "ARM")
    parser.add_argument("--profile", choices=tuple(PROFILES), default=DEFAULT_PROFILE)
    args = parser.parse_args()
    try:
        return prepare(args.arm_dir, args.profile)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print("No se inició la preparación: verifica las revisiones y dependencias locales.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
