"""Agente #9 — pruebas de caos del inbox durable contra la base del agente de un sandbox.

Usa un sandbox NUEVO del perfil s2-guardrail (lo consume): migra su base del agente a la
última revisión de ESTE checkout y corre `tests/test_inbox_chaos.py` y
`tests/test_handoff_chaos.py`. Nunca toca la base de
desarrollo, el ARM, Kapso ni un modelo.

    python scripts/chaos_inbox.py --sandbox <carpeta del sandbox>

EXIT: el de pytest; 2 si la preparación se rechaza.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
_KEEP = {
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
    "PROGRAMDATA",
}


class Rechazo(RuntimeError):
    pass


def require(cond: bool, message: str) -> None:
    if not cond:
        raise Rechazo(message)


def isolated_url(folder: Path) -> tuple[str, str]:
    """Valida el manifiesto y la conexión del sandbox; devuelve (id, url de la base del agente)."""
    sid = folder.name
    require(re.fullmatch(r"[a-f0-9]{12}", sid) is not None, "ID de sandbox inválido")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    database, role = f"nova_eval_agent_{sid}", f"nova_eval_n_{sid}"
    require(
        manifest.get("sandbox_id") == sid
        and manifest.get("profile") == "s2-guardrail"
        and manifest.get("status") == "databases_ready"
        and manifest.get("host") == "127.0.0.1"
        and manifest.get("port") == 5433
        and manifest.get("agent_db") == database
        and manifest.get("agent_role") == role,
        "Manifiesto fuera del laboratorio",
    )
    require(not (folder / "consumed.json").exists(), "Sandbox ya consumido")
    url = json.loads((folder / "connections.json").read_text(encoding="utf-8")).get("agent")
    require(isinstance(url, str), "Falta la conexión aislada")
    u = urlsplit(url)
    require(
        u.scheme == "postgresql"
        and u.hostname == "127.0.0.1"
        and u.port == 5433
        and u.username == role
        and re.fullmatch(r"[a-f0-9]{64}", u.password or "") is not None
        and u.path == f"/{database}"
        and not u.query
        and not u.fragment,
        "Destino no permitido",
    )
    return sid, url


def run(cmd: list[str], env: dict[str, str], log: Path) -> int:
    with log.open("wb") as out:
        proc = subprocess.run(cmd, cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
    return proc.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sandbox", type=Path, required=True)
    folder = ap.parse_args().sandbox.resolve()
    try:
        sid, url = isolated_url(folder)
    except (Rechazo, OSError, ValueError) as exc:
        print(f"Rechazado: {exc if isinstance(exc, Rechazo) else type(exc).__name__}")
        return 2
    with (folder / "consumed.json").open("x", encoding="utf-8") as fh:
        json.dump({"sandbox_id": sid, "status": "chaos_inbox_started", "pid": os.getpid()}, fh)

    env = {k: v for k, v in os.environ.items() if k.upper() in _KEEP}
    env.update(
        {
            "DATABASE_URL": url,
            "NOVA_CHAOS_SANDBOX": sid,
            "NOVA_ENV": "development",
            "ARM_API_KEY": "",
            "KAPSO_API_KEY": "",
            "HOSTED_API_KEY": "",
            "MODEL_PROVIDER": "responses",
            "PYTHONUTF8": "1",
        }
    )
    if run([sys.executable, "-m", "alembic", "upgrade", "head"], env, folder / "chaos-migrate.log"):
        print(f"La migración falló; ver {folder / 'chaos-migrate.log'}")
        return 2
    print(f"Base del agente del sandbox {sid} migrada; corriendo las pruebas de caos…", flush=True)
    log = folder / "chaos-pytest.log"
    code = run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_inbox_chaos.py",
            "tests/test_handoff_chaos.py",
            "-m",
            "chaos",
            "-p",
            "no:cacheprovider",
            "-rA",
            "-q",
        ],
        env,
        log,
    )
    print(log.read_text(encoding="utf-8", errors="replace")[-6000:])
    return code


if __name__ == "__main__":
    sys.exit(main())
