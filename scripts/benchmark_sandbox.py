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
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
SANDBOXES = ROOT / "data" / "benchmarks" / "sandboxes"
SOURCE_TREE = "7630e1ab3fcdb64e8e162fea046332462e6a01bd"
ARM_COMMIT = "4baa5aaf6b50b82e8c63d217b75a104cda0c5906"
HOST, PORT = "127.0.0.1", 5433
TENANT = "ferreteria-prueba"
ENV_ALLOW = {
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
    "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "ALLUSERSPROFILE",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "HOMEDRIVE", "HOMEPATH",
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
        ["git", "-C", str(path), *args], text=True, stderr=subprocess.DEVNULL, timeout=15,
    ).strip()


def check_checkout(arm: Path) -> dict[str, str]:
    if git(ROOT, "rev-parse", "HEAD:src") != SOURCE_TREE:
        raise ValueError("Nova no coincide con el runtime congelado")
    if git(ROOT, "status", "--porcelain", "--", "src", "migrations", "uv.lock", "pyproject.toml"):
        raise ValueError("Hay cambios locales en runtime, dependencias o migraciones de Nova")
    if git(arm, "rev-parse", "HEAD") != ARM_COMMIT:
        raise ValueError("ARM no coincide con la revisión del laboratorio")
    if git(arm, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Hay cambios locales en archivos versionados de ARM")
    return {"nova_commit": git(ROOT, "rev-parse", "HEAD"), "arm_commit": ARM_COMMIT}


def node_bin(arm: Path, package: str) -> Path:
    directory = (arm / "node_modules" / package).resolve()
    metadata = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    entry = metadata["bin"]
    if isinstance(entry, dict):
        entry = entry[package]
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
        host=HOST, port=PORT, dbname="postgres", user="postgres",
        password=admin_password, autocommit=True, connect_timeout=5, gssencmode="disable",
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
            admin.execute(sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
            ).format(sql.Identifier(role), sql.Literal(passwords[kind])))
            admin.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(
                sql.Identifier(db), sql.Identifier(role)
            ))
            admin.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(db)
            ))
            print(f"Creada base aislada: {db}", flush=True)

    with psycopg.connect(
        host=HOST, port=PORT, dbname=names["agent_db"], user="postgres",
        password=admin_password, autocommit=True, connect_timeout=5, gssencmode="disable",
    ) as conn:
        if conn.execute("SELECT current_database()").fetchone() != (names["agent_db"],):
            raise RuntimeError("Destino de extensión inesperado")
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")


def verify_connection(url: str, db: str, role: str, *, empty: bool = False) -> None:
    with psycopg.connect(
        url, autocommit=True, connect_timeout=5, gssencmode="disable",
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


def verify_fixture(urls: dict[str, str], names: dict[str, str]) -> dict[str, Any]:
    for kind in ("arm", "agent"):
        verify_connection(urls[kind], names[kind + "_db"], names[kind + "_role"])
    options = "-c default_transaction_read_only=on"
    with psycopg.connect(
        urls["arm"], connect_timeout=5, gssencmode="disable", options=options,
    ) as conn:
        tenants = conn.execute("SELECT tenant_id FROM public.negocios ORDER BY tenant_id").fetchall()
        if tenants != [(TENANT,)]:
            raise RuntimeError("Fixture ARM inesperado")
        counts = {}
        for table in ("productos", "pedidos", "clientes", "comprobantes", "ventas"):
            counts[table] = conn.execute(sql.SQL(
                "SELECT count(*) FROM public.{} WHERE tenant_id=%s"
            ).format(sql.Identifier(table)), (TENANT,)).fetchone()[0]
        if counts["productos"] != 20 or counts["pedidos"] != 6:
            raise RuntimeError("Fixture ARM incompleto")
    with psycopg.connect(
        urls["agent"], connect_timeout=5, gssencmode="disable", options=options,
    ) as conn:
        revision = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        vector = conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()
        inbox = conn.execute("SELECT count(*) FROM public.inbox_messages").fetchone()[0]
        if revision != "015_turn_steps" or not vector or inbox != 0:
            raise RuntimeError("Migraciones o estado inicial de Nova inesperados")
    return {"arm_counts": counts, "nova_revision": revision, "pgvector": vector[0],
            "nova_inbox_messages": inbox}


def stage(command: list[str], cwd: Path, env: dict[str, str], folder: Path, name: str) -> None:
    print(f"Ejecutando: {name}", flush=True)
    with (folder / f"{name}.log").open("w", encoding="utf-8") as output:
        result = subprocess.run(
            command, cwd=cwd, env=safe_env(env), stdout=output, stderr=subprocess.STDOUT,
            timeout=300, check=False,
        )
    if result.returncode != 0:
        raise RuntimeError(f"Falló {name} (código {result.returncode}); log privado en el sandbox")


def prepare(arm: Path) -> int:
    arm = arm.resolve()
    metadata = check_checkout(arm)
    drizzle = node_bin(arm, "drizzle-kit")
    tsx = node_bin(arm, "tsx")
    run_id = secrets.token_hex(6)
    names = sandbox_names(run_id)
    folder = SANDBOXES / run_id
    folder.mkdir(parents=True, mode=0o700, exist_ok=False)
    passwords = {kind: secrets.token_hex(32) for kind in ("arm", "agent")}
    urls = {kind: connection_url(names[kind + "_role"], passwords[kind], names[kind + "_db"])
            for kind in passwords}
    manifest = {"sandbox_id": run_id, **names, **metadata, "status": "preparing",
                "host": HOST, "port": PORT, "tenant": TENANT}
    write_json(folder / "manifest.json", manifest, exclusive=True)
    write_json(folder / "connections.json", urls, exclusive=True)
    print(f"Sandbox: {run_id}", flush=True)
    try:
        password = getpass.getpass("Contraseña del usuario postgres local (no se guarda): ")
        if not password:
            raise ValueError("Se requiere la contraseña del administrador local")
        create_databases(run_id, passwords, password)
        del password
        for kind in urls:
            verify_connection(urls[kind], names[kind + "_db"], names[kind + "_role"], empty=True)
        arm_env = {"DATABASE_URL": urls["arm"], "ARM_AI_ENABLED": "0", "HOSTED_API_KEY": "",
                   "REGISTRO_ABIERTO": "0"}
        nova_env = {"DATABASE_URL": urls["agent"], "NOVA_ENV": "development",
                    "HOSTED_API_KEY": "", "MODEL_PROVIDER": "responses"}
        stage(["node", str(drizzle), "migrate"], arm / "arm", arm_env, folder, "arm-migrate")
        stage(["node", str(tsx), "scripts/ferreteria-prueba.ts"], arm, arm_env, folder, "arm-seed")
        stage([sys.executable, "-m", "alembic", "upgrade", "head"], ROOT, nova_env,
              folder, "nova-migrate")
        manifest["verification"] = verify_fixture(urls, names)
        manifest["status"] = "databases_ready"
        print(json.dumps(manifest["verification"], ensure_ascii=False, indent=2))
        return 0
    except (RuntimeError, ValueError, OSError, psycopg.Error, subprocess.SubprocessError) as exc:
        manifest["status"] = "failed"
        manifest["error_type"] = type(exc).__name__
        # Only our fixed RuntimeError/ValueError messages are printed, no database URL.
        print(str(exc) if type(exc) is RuntimeError else f"Preparación detenida: {type(exc).__name__}")
        print("No se eliminó ninguna base; conserva el ID para diagnosticar.")
        return 1
    finally:
        write_json(folder / "manifest.json", manifest)
        print(f"Manifiesto: {folder / 'manifest.json'}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm-dir", type=Path, default=ROOT.parent / "ARM")
    args = parser.parse_args()
    try:
        return prepare(args.arm_dir)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print("No se inició la preparación: verifica las revisiones y dependencias locales.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
