#!/usr/bin/env python3
"""Conecta Nova con el ARM en esta máquina: variables de entorno, bases, claves y arranque.

    python3 scripts/conectar.py                    configura, enciende los dos y comprueba
    python3 scripts/conectar.py --solo-configurar  deja listas las variables, sin encender nada
    python3 scripts/conectar.py --comprobar        revisa una conexión que ya está encendida

La primera vez, `--desde <otro .env>` trae las claves de Claude, el negocio y las del ARM.
Usa el simulador de WhatsApp: nunca copia las credenciales de Kapso. Para WhatsApp de prueba está
`scripts/levantar_todo.sh`. No imprime secretos y no cambia un valor que ya funcione.
Solo usa la biblioteca estándar.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

NOVA = Path(__file__).resolve().parent.parent
ENV_NOVA = NOVA / ".env"
REGISTROS = Path(tempfile.gettempdir()) / "nova-conectar"
# Lo único que se trae de otro .env. Kapso queda fuera a propósito.
HEREDABLES = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_MODEL_RESPALDO",
    "ANTHROPIC_API_KEY_RESPALDO",
    "ANTHROPIC_BASE_URL_RESPALDO",
    "ANTHROPIC_MODEL_FOTOS",
    "ANTHROPIC_API_KEY_FOTOS",
    "ANTHROPIC_BASE_URL_FOTOS",
    "TURN_TIMEOUT_SECONDS",
    "NOVA_DEFAULT_TENANT_ID",
    "ARM_API_KEY",
    "ARM_EVENTS_SECRET",
)


class Problema(Exception):
    """Algo que la persona tiene que resolver; se muestra sin traza."""


def bien(texto: str) -> None:
    print(f"  ✓ {texto}", flush=True)


def leer(ruta: Path) -> dict[str, str]:
    """Variables de un archivo .env; si una se repite, gana la última."""
    datos: dict[str, str] = {}
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        if m := re.match(r"\s*([A-Z][A-Z0-9_]*)\s*=(.*)", linea):
            datos[m[1]] = m[2].strip().strip("\"'")
    return datos


def escribir(ruta: Path, cambios: dict[str, str]) -> None:
    """Cambia o agrega variables sin tocar comentarios ni el resto, con permisos solo del dueño."""
    lineas = ruta.read_text(encoding="utf-8").splitlines()
    for clave, valor in cambios.items():
        sitios = [i for i, x in enumerate(lineas) if re.match(rf"\s*{clave}\s*=", x)]
        if sitios:
            lineas[sitios[-1]] = f"{clave}={valor}"
        else:
            lineas.append(f"{clave}={valor}")
    nuevo = ruta.with_name(ruta.name + ".nuevo")
    with os.fdopen(os.open(nuevo, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write("\n".join(lineas) + "\n")
    nuevo.replace(ruta)


def entorno(ruta: Path) -> dict[str, str]:
    """El entorno del sistema sin lo que pisaría al archivo .env."""
    propias = leer(ruta)
    return {
        k: v
        for k, v in os.environ.items()
        if k not in propias and not k.startswith(("ANTHROPIC_", "KAPSO_", "ARM_", "NOVA_"))
    }


def correr(orden: list[str], donde: Path, ambiente: dict[str, str] | None = None) -> str:
    r = subprocess.run(orden, cwd=donde, env=ambiente, capture_output=True, text=True, timeout=180)
    if r.returncode:
        # Sin los argumentos: pueden llevar el secreto.
        detalle = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
        raise Problema(f"Falló «{' '.join(orden[:2])}» en {donde.name}: {detalle[0][:300]}")
    return r.stdout


def sql(url: str, consulta: str, **valores: str) -> list[str]:
    """Una consulta con psql; los valores van escapados por psql, no pegados al texto."""
    orden = ["psql", url, "-XAtq", "-v", "ON_ERROR_STOP=1"]
    for k, v in valores.items():
        orden += ["-v", f"{k}={v}"]
    r = subprocess.run(orden, input=consulta, capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise Problema(f"PostgreSQL: {r.stderr.strip()[:300]}")
    return r.stdout.split("\n")[:-1]


def pedir(
    url: str,
    cuerpo: bytes | None = None,
    cabeceras: dict[str, str] | None = None,
    plazo: float = 15,
) -> tuple[int, bytes]:
    """(código HTTP, cuerpo); 0 si no hubo conexión."""
    try:
        r = urllib.request.Request(url, data=cuerpo, headers=cabeceras or {})
        with urllib.request.urlopen(r, timeout=plazo) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except OSError:
        return 0, b""


# --- Configurar -----------------------------------------------------------------------------------


def preparar_arm(arm: Path) -> dict[str, str]:
    print("▶ ARM")
    if not (arm / "scripts" / "crear-credencial-api.ts").is_file():
        raise Problema(f"No encuentro el ARM en {arm}. Indícalo con --arm /ruta o ARM_DIR.")
    ruta = arm / ".env.local"
    if not ruta.exists():
        shutil.copy(arm / ".env.example", ruta)
        escribir(
            ruta,
            {
                "DATABASE_URL": "postgresql://localhost:5432/nova",
                "PANEL_USUARIO": "admin",
                "PANEL_CLAVE": secrets.token_urlsafe(12),
            },
        )
        bien(f"Creé {ruta} (ahí está la clave del panel)")
    datos = leer(ruta)
    faltan = {
        k: secrets.token_hex(24) for k in ("PANEL_SECRET", "ARM_DEV_TOKEN") if not datos.get(k)
    }
    if faltan:
        escribir(ruta, faltan)
        bien(f"Completé {', '.join(faltan)}")
    if not (arm / "arm" / ".env.local").exists():
        (arm / "arm" / ".env.local").symlink_to("../.env.local")
    if not (arm / "node_modules").is_dir():
        correr(["npm", "install"], arm)
    datos = leer(ruta)
    if not datos.get("DATABASE_URL"):
        raise Problema(f"Falta DATABASE_URL en {ruta}")
    crear_base(datos["DATABASE_URL"])
    correr(["npm", "run", "-s", "db:migrate"], arm, {**entorno(ruta), **datos})
    bien("Variables y migraciones del ARM al día")
    return datos


def crear_base(url: str) -> None:
    nombre = urlsplit(url).path.lstrip("/")
    servidor = url.replace(f"/{nombre}", "/postgres", 1) if nombre else url
    if not sql(servidor, "SELECT 1 FROM pg_database WHERE datname = :'n';", n=nombre):
        sql(servidor, "CREATE DATABASE :\"n\" TEMPLATE template0 ENCODING 'UTF8';", n=nombre)
        bien(f"Creé la base {nombre}")


def preparar_nova(a: argparse.Namespace, arm: Path, datos_arm: dict[str, str]) -> dict[str, str]:
    print("▶ Nova")
    nuevo = not ENV_NOVA.exists()
    if nuevo:
        shutil.copy(NOVA / ".env.example", ENV_NOVA)
        escribir(
            ENV_NOVA,
            {
                "DATABASE_URL": "postgresql://localhost:5432/nova_agente",
                "NOVA_ENV": "development",
                "NOVA_DEFAULT_TENANT_ID": "",
            },
        )
        bien("Creé .env a partir de .env.example")
    if a.desde:
        otro = Path(a.desde).expanduser()
        if not otro.is_file():
            raise Problema(f"No existe {otro}")
        ajeno, propio = leer(otro), leer(ENV_NOVA)
        # En un .env recién creado, los valores de ejemplo también se reemplazan.
        trae = {k: ajeno[k] for k in HEREDABLES if ajeno.get(k) and (nuevo or not propio.get(k))}
        if trae:
            escribir(ENV_NOVA, trae)
            bien(f"Traje de {otro.parent.name}/{otro.name}: {', '.join(trae)}")
    v = leer(ENV_NOVA)
    if v.get("NOVA_ENV", "development") != "development":
        raise Problema("NOVA_ENV no es development: este script solo sirve para desarrollo.")

    negocio = a.negocio or v.get("NOVA_DEFAULT_TENANT_ID", "")
    fila = sql(
        datos_arm["DATABASE_URL"], "SELECT nombre FROM negocios WHERE tenant_id = :'t';", t=negocio
    )
    if not fila:
        hay = sql(datos_arm["DATABASE_URL"], "SELECT tenant_id FROM negocios ORDER BY 1 LIMIT 30;")
        raise Problema(
            f"Elige un negocio del ARM con --negocio. Hay: {', '.join(hay) or 'ninguno'}"
        )

    cambios = {
        "NOVA_DEFAULT_TENANT_ID": negocio,
        "ARM_API_BASE_URL": f"http://localhost:{a.puerto_arm}",
        "ARM_DEV_TOKEN": datos_arm["ARM_DEV_TOKEN"],
    }
    kapso = f"http://localhost:{a.puerto}/sim/kapso"
    if not v.get("KAPSO_API_KEY") or "/sim/kapso" in v.get("KAPSO_API_BASE_URL", ""):
        cambios["KAPSO_API_BASE_URL"] = kapso
        cambios["KAPSO_API_KEY"] = v.get("KAPSO_API_KEY") or "simulador"
        cambios["KAPSO_PHONE_NUMBER_ID"] = v.get("KAPSO_PHONE_NUMBER_ID") or "simulador"
    else:
        raise Problema(
            "Este .env apunta a WhatsApp real. Usa levantar_todo.sh o vacía KAPSO_API_KEY."
        )
    if not v.get("KAPSO_WEBHOOK_SECRET"):
        cambios["KAPSO_WEBHOOK_SECRET"] = secrets.token_hex(32)
    if len(v.get("ARM_EVENTS_SECRET", "")) < 16:
        cambios["ARM_EVENTS_SECRET"] = secrets.token_hex(32)
    if not credencial_vale(datos_arm["DATABASE_URL"], v.get("ARM_API_KEY", ""), negocio):
        salida = correr(
            [
                "npx",
                "tsx",
                "--env-file=.env.local",
                "scripts/crear-credencial-api.ts",
                negocio,
                "Nova (conectar.py)",
            ],
            arm,
            entorno(arm / ".env.local"),
        )
        cambios["ARM_API_KEY"] = json.loads(salida.strip().splitlines()[-1])["clave"]
        bien("Creé una clave del ARM para Nova")
    escribir(ENV_NOVA, {k: x for k, x in cambios.items() if v.get(k) != x})
    v = leer(ENV_NOVA)
    if not v.get("ANTHROPIC_API_KEY"):
        raise Problema("Falta ANTHROPIC_API_KEY en .env. Escríbela ahí o usa --desde <otro .env>.")

    crear_base(v["DATABASE_URL"])
    correr(["uv", "run", "alembic", "upgrade", "head"], NOVA, entorno(ENV_NOVA))
    sql(
        v["DATABASE_URL"],
        "INSERT INTO tenants (tenant_id, name) VALUES (:'t', :'n') "
        "ON CONFLICT (tenant_id) DO NOTHING;",
        t=negocio,
        n=fila[0],
    )
    bien(f"Variables y base de Nova al día · negocio: {fila[0]} ({negocio})")

    correr(
        [
            "npx",
            "tsx",
            "--env-file=.env.local",
            "scripts/crear-destino-eventos.ts",
            negocio,
            f"http://127.0.0.1:{a.puerto}/arm/events",
            v["ARM_EVENTS_SECRET"],
        ],
        arm,
        entorno(arm / ".env.local"),
    )
    bien("El ARM ya sabe a dónde mandar sus avisos")
    return v


def credencial_vale(base: str, clave: str, negocio: str) -> bool:
    if not clave:
        return False
    huella = hashlib.sha256(clave.encode()).hexdigest()
    return bool(
        sql(
            base,
            "SELECT 1 FROM credenciales_api_arm WHERE clave_hash = :'h' "
            "AND tenant_id = :'t' AND revocada_en IS NULL;",
            h=huella,
            t=negocio,
        )
    )


# --- Encender y comprobar -------------------------------------------------------------------------


def ocupado(puerto: int) -> bool:
    return pedir(f"http://localhost:{puerto}/", plazo=3)[0] != 0


def encender(
    nombre: str, orden: list[str], donde: Path, ambiente: dict[str, str]
) -> subprocess.Popen:
    with open(REGISTROS / f"{nombre}.log", "w") as salida:
        # Grupo propio: npm y uv dejan hijos que también hay que apagar.
        return subprocess.Popen(
            orden,
            cwd=donde,
            env=ambiente,
            stdout=salida,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def esperar(nombre: str, url: str, proceso: subprocess.Popen, segundos: int = 90) -> None:
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        if proceso.poll() is not None:
            break
        if pedir(url, plazo=30)[0] == 200:
            return bien(f"{nombre} encendido")
        time.sleep(0.5)
    raise Problema(f"{nombre} no arrancó. Mira {REGISTROS / nombre}.log")


def comprobar(a: argparse.Namespace, v: dict[str, str]) -> bool:
    """Prueba los tres caminos con las claves reales. No usa Claude ni crea nada."""
    print("▶ Conexión")
    negocio, secreto = v["NOVA_DEFAULT_TENANT_ID"], v["ARM_EVENTS_SECRET"]
    nova, arm = f"http://localhost:{a.puerto}", f"http://localhost:{a.puerto_arm}"
    todo = True

    def anota(texto: str, codigo: int, ok: bool) -> None:
        nonlocal todo
        todo = todo and ok
        print(
            f"  {'✓' if ok else '✗'} {texto}"
            + ("" if ok else f" (HTTP {codigo or 'sin conexión'})")
        )

    def firma(texto: bytes) -> str:
        return "sha256=" + hmac.new(secreto.encode(), texto, hashlib.sha256).hexdigest()

    c, r = pedir(
        f"{arm}/api/arm/v1/informacionNegocio",
        b"{}",
        {
            "Authorization": f"Bearer {v['ARM_API_KEY']}",
            "X-Tenant-Id": negocio,
            "Content-Type": "application/json",
        },
        60,
    )
    anota("Nova → ARM: consulta los datos del negocio", c, c == 200)

    ts, ruta = str(int(time.time())), "/arm/bandeja/conversaciones"
    c, _ = pedir(
        nova + ruta,
        None,
        {
            "X-Tenant-Id": negocio,
            "X-Arm-Timestamp": ts,
            "X-Arm-Signature": firma(f"{ts}.GET {ruta}\n{negocio}\n".encode()),
        },
    )
    anota("ARM → Nova: el panel lee las conversaciones", c, c == 200)

    # Este aviso solo hace que Nova olvide su copia del catálogo: es inofensivo.
    ident = f"evt_conectar_{secrets.token_hex(8)}"
    cuerpo = json.dumps({"id": ident, "tipo": "tienda_actualizada", "tenantId": negocio}).encode()
    c, r = pedir(
        f"{nova}/arm/events",
        cuerpo,
        {
            "Content-Type": "application/json",
            "X-Arm-Delivery-Id": ident,
            "X-Arm-Timestamp": ts,
            "X-Arm-Signature": firma(f"{ts}.".encode() + cuerpo),
        },
    )
    anota("ARM → Nova: llegan los avisos firmados", c, c == 200 and b"cache_invalidated" in r)
    return todo


def main() -> int:
    p = argparse.ArgumentParser(description="Conecta Nova con el ARM en este equipo.")
    p.add_argument(
        "--arm",
        default=os.environ.get("ARM_DIR") or str(NOVA.parent / "Agente + ARM"),
        help="carpeta del ARM (o la variable ARM_DIR)",
    )
    p.add_argument("--desde", help="otro .env del que traer las claves que falten")
    p.add_argument("--negocio", help="tenant_id del ARM que atiende Nova")
    p.add_argument("--puerto", type=int, default=8000, help="puerto de Nova")
    p.add_argument("--puerto-arm", type=int, default=3000, help="puerto de un ARM ya encendido")
    modo = p.add_mutually_exclusive_group()
    modo.add_argument("--solo-configurar", action="store_true")
    modo.add_argument("--comprobar", action="store_true")
    a = p.parse_args()

    if a.comprobar:
        if not ENV_NOVA.exists():
            raise Problema("Nova no tiene .env. Ejecuta primero este script sin opciones.")
        return 0 if comprobar(a, leer(ENV_NOVA)) else 1
    for programa in ("uv", "npm", "npx", "psql"):
        if not shutil.which(programa):
            raise Problema(f"Falta instalar {programa}.")
    if not a.solo_configurar:
        if ocupado(a.puerto):
            raise Problema(f"El puerto {a.puerto} está ocupado. Apaga ese Nova o usa --puerto.")
        if a.puerto_arm != 3000 and not ocupado(a.puerto_arm):
            raise Problema(
                "El ARM solo se enciende en el 3000; --puerto-arm es para uno en marcha."
            )

    arm = Path(a.arm).expanduser().resolve()
    datos_arm = preparar_arm(arm)
    v = preparar_nova(a, arm, datos_arm)
    if a.solo_configurar:
        print("\nListo. Para encenderlos: python3 scripts/conectar.py")
        return 0

    print("▶ Encendiendo")
    REGISTROS.mkdir(mode=0o700, exist_ok=True)
    procesos: dict[str, subprocess.Popen] = {}
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        if ocupado(a.puerto_arm):
            bien("El ARM ya estaba encendido: lo dejo como está")
        else:
            procesos["arm"] = encender(
                "arm", ["npm", "run", "dev:arm"], arm, entorno(arm / ".env.local")
            )
            esperar("arm", f"http://localhost:{a.puerto_arm}/", procesos["arm"])
        procesos["nova"] = encender(
            "nova",
            ["uv", "run", "uvicorn", "nova.main:app", "--app-dir", "src", "--port", str(a.puerto)],
            NOVA,
            entorno(ENV_NOVA),
        )
        esperar("nova", f"http://localhost:{a.puerto}/health", procesos["nova"])
        procesos["avisos"] = encender(
            "avisos", ["npm", "run", "-s", "eventos:enviar"], arm, entorno(arm / ".env.local")
        )
        if not comprobar(a, v):
            raise Problema(f"La conexión no quedó completa. Registros en {REGISTROS}")
        print(
            f"\nTODO CONECTADO\n  Chat de prueba  http://localhost:{a.puerto}/sim"
            f"\n  Panel del ARM   http://localhost:{a.puerto_arm}/panel"
            f"\n  Registros       {REGISTROS}\nCtrl+C apaga lo que encendí.",
            flush=True,
        )
        while True:
            time.sleep(2)
            for nombre, proceso in procesos.items():
                if proceso.poll() is not None:
                    raise Problema(f"Se apagó {nombre}. Mira {REGISTROS / nombre}.log")
    finally:
        for proceso in procesos.values():
            try:
                os.killpg(proceso.pid, signal.SIGTERM)
                proceso.wait(10)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                os.killpg(proceso.pid, signal.SIGKILL)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Problema as exc:
        print(f"\n✗ {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nApagado.")
