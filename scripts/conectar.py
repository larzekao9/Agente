#!/usr/bin/env python3
"""Levanta y conecta todo en esta máquina: PostgreSQL, bases, variables, ARM y Nova.

    python3 scripts/conectar.py                    configura, enciende los dos y comprueba
    python3 scripts/conectar.py --solo-configurar  deja listas las variables, sin encender nada
    python3 scripts/conectar.py --comprobar        revisa una conexión que ya está encendida

La primera vez, `--desde <otro .env>` trae las claves de Claude, Kapso y del ARM y el negocio.
Con clave de Kapso atiende el número de PRUEBA (sandbox) de WhatsApp; nunca el de producción. No
hace falta un túnel: los mensajes se leen de Kapso cada pocos segundos. Sin clave, o con
`--sin-whatsapp`, solo funciona el simulador.
No imprime secretos y no cambia un valor que ya funcione. Solo usa la biblioteca estándar.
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
from typing import Any
from urllib.parse import urlencode, urlsplit

NOVA = Path(__file__).resolve().parent.parent
ENV_NOVA = NOVA / ".env"
REGISTROS = Path(tempfile.gettempdir()) / "nova-conectar"
KAPSO = "https://api.kapso.ai"
NUMERO_PRUEBA, TELEFONO_PRUEBA = "597907523413541", "+56 9 2040 3095"
CADA = 4  # segundos entre lecturas: 15 por minuto, y Kapso permite 100 en el plan gratuito
# Lo único que se trae de otro .env. El número de Kapso no: siempre es el de prueba.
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
        r = urllib.request.Request(
            url, cuerpo, {"User-Agent": "nova-conectar", **(cabeceras or {})}
        )
        with urllib.request.urlopen(r, timeout=plazo) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except OSError:
        return 0, b""


# --- Base de datos --------------------------------------------------------------------------------


def encender_postgres(segundos: int = 30) -> None:
    """Enciende el PostgreSQL de Homebrew si está apagado. Al salir no se apaga: es compartido."""
    print("▶ Base de datos")

    def responde() -> bool:
        return subprocess.run(["pg_isready", "-q"], timeout=15).returncode == 0

    if responde():
        return bien("PostgreSQL ya estaba encendido")
    if not shutil.which("brew"):
        raise Problema("PostgreSQL está apagado. Enciéndelo y vuelve a ejecutar.")
    instalados = correr(["brew", "list", "--formula", "-1"], NOVA).split()
    versiones = [x for x in instalados if re.fullmatch(r"postgresql(@\d+)?", x)]
    if not versiones:
        raise Problema(
            "No encuentro PostgreSQL. Instálalo con: brew install postgresql@16 pgvector"
        )
    # Con varias versiones se usa la del psql que está en el PATH: es la que tiene las bases.
    propia = re.search(r"postgresql(@\d+)?", str(Path(shutil.which("psql") or "").resolve()))
    elegida = propia[0] if propia and propia[0] in versiones else versiones[-1]
    correr(["brew", "services", "start", elegida], NOVA)
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        if responde():
            return bien(f"PostgreSQL encendido ({elegida})")
        time.sleep(0.5)
    raise Problema(f"PostgreSQL no arrancó. Mira el estado con: brew services info {elegida}")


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
    if a.desde and not kapso_real(v) and kapso_real(ajeno := leer(Path(a.desde).expanduser())):
        # La clave y el secreto van juntos: con el secreto de otro, Nova rechazaría los mensajes.
        v |= {k: ajeno.get(k, "") for k in ("KAPSO_API_KEY", "KAPSO_WEBHOOK_SECRET")}
        cambios |= {k: v[k] for k in ("KAPSO_API_KEY", "KAPSO_WEBHOOK_SECRET")}
        escribir(ENV_NOVA, cambios)
        bien("Traje las claves de Kapso")
    if kapso_real(v):
        cambios["KAPSO_API_BASE_URL"] = KAPSO
        cambios["KAPSO_PHONE_NUMBER_ID"] = NUMERO_PRUEBA
        # En desarrollo los reintentos de envío vienen apagados.
        cambios["OUTBOX_WORKER_SECONDS"] = v.get("OUTBOX_WORKER_SECONDS") or "3"
    else:
        cambios |= SIMULADOR | {"KAPSO_API_BASE_URL": f"http://localhost:{a.puerto}/sim/kapso"}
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
    escribir(ENV_NOVA, cambios)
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


SIMULADOR = {"KAPSO_API_KEY": "simulador", "KAPSO_PHONE_NUMBER_ID": "simulador"}


def kapso_real(v: dict[str, str]) -> bool:
    return v.get("KAPSO_API_KEY", "") not in ("", SIMULADOR["KAPSO_API_KEY"])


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


def apagar(proceso: subprocess.Popen) -> None:
    try:
        os.killpg(proceso.pid, signal.SIGTERM)
        proceso.wait(10)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        os.killpg(proceso.pid, signal.SIGKILL)


def esperar(nombre: str, url: str, proceso: subprocess.Popen, segundos: int = 90) -> None:
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        if proceso.poll() is not None:
            break
        if pedir(url, plazo=30)[0] == 200:
            return bien(f"{nombre} encendido")
        time.sleep(0.5)
    raise Problema(f"{nombre} no arrancó. Mira {REGISTROS / nombre}.log")


class Puente:
    """Lleva a Nova los mensajes que llegan al número de prueba, firmados igual que un webhook.

    Nova descarta los repetidos por su id, así que volver a entregar uno no lo contesta dos veces.
    """

    def __init__(self, puerto: int, v: dict[str, str]) -> None:
        self.nova = f"http://localhost:{puerto}/webhooks/kapso"
        self.clave, self.secreto = v["KAPSO_API_KEY"], v["KAPSO_WEBHOOK_SECRET"]
        self.inicio = time.time()  # lo anterior ya no se contesta
        self.vistos: set[str] = set()
        self.falla = ""

    def leer(self) -> tuple[int, list[dict[str, Any]]]:
        """(código HTTP, mensajes recibidos), del más viejo al más nuevo."""
        # Se relee un tramo corto: Kapso puede publicar un mensaje algo después de su hora.
        desde = time.gmtime(max(self.inicio, time.time() - 600))
        filtro = urlencode(
            {
                "direction": "inbound",
                "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", desde),
                "limit": "100",
                "fields": "kapso(default)",
            }
        )
        codigo, crudo = pedir(
            f"{KAPSO}/meta/whatsapp/v24.0/{NUMERO_PRUEBA}/messages?{filtro}",
            None,
            {"X-API-Key": self.clave},
        )
        try:
            datos = json.loads(crudo).get("data") or [] if codigo == 200 else []
        except ValueError:
            return 0, []
        return codigo, sorted(datos, key=lambda m: float(m.get("timestamp") or 0))

    def entregar(self, mensaje: dict[str, Any]) -> bool:
        kapso = mensaje.get("kapso") or {}
        cuerpo = json.dumps(
            {
                "message": mensaje,
                "conversation": {
                    "id": kapso.get("whatsapp_conversation_id"),
                    "phone_number": kapso.get("phone_number"),
                    "contact_name": kapso.get("contact_name"),
                    "business_scoped_user_id": mensaje.get("from_user_id"),
                },
                "phone_number_id": NUMERO_PRUEBA,
            }
        ).encode()
        firma = hmac.new(self.secreto.encode(), cuerpo, hashlib.sha256).hexdigest()
        cabeceras = {
            "Content-Type": "application/json",
            "X-Webhook-Event": "whatsapp.message.received",
            "X-Webhook-Signature": firma,
            "X-Idempotency-Key": mensaje["id"],
        }
        return pedir(self.nova, cuerpo, cabeceras)[0] == 200

    def pasar(self) -> None:
        """Una vuelta. Lo que falle se reintenta en la siguiente."""
        codigo, mensajes = self.leer()
        falla = "" if codigo == 200 else f"Kapso no responde (HTTP {codigo or 'sin conexión'})"
        for m in mensajes:
            if not m.get("id") or m["id"] in self.vistos:
                continue
            if self.entregar(m):
                self.vistos.add(m["id"])
                final = str((m.get("kapso") or {}).get("phone_number") or "")[-4:]
                print(f"  ✉ {time.strftime('%H:%M:%S')} mensaje de …{final} → Nova", flush=True)
            else:
                falla = "Nova no aceptó un mensaje; lo reintento"
        if falla != self.falla:
            print(f"  ⚠ {falla}" if falla else "  ✓ WhatsApp funciona de nuevo", flush=True)
        self.falla = falla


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
    p.add_argument("--sin-whatsapp", action="store_true", help="solo el simulador")
    modo = p.add_mutually_exclusive_group()
    modo.add_argument("--solo-configurar", action="store_true")
    modo.add_argument("--comprobar", action="store_true")
    a = p.parse_args()

    if a.comprobar:
        if not ENV_NOVA.exists():
            raise Problema("Nova no tiene .env. Ejecuta primero este script sin opciones.")
        return 0 if comprobar(a, leer(ENV_NOVA)) else 1
    for programa in ("uv", "npm", "npx", "psql", "pg_isready"):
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
    encender_postgres()
    datos_arm = preparar_arm(arm)
    v = preparar_nova(a, arm, datos_arm)
    if a.solo_configurar:
        print("\nListo. Para encenderlos: python3 scripts/conectar.py")
        return 0

    whatsapp = kapso_real(v) and not a.sin_whatsapp
    simulado = SIMULADOR | {"KAPSO_API_BASE_URL": f"http://localhost:{a.puerto}/sim/kapso"}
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
            entorno(ENV_NOVA) | ({} if whatsapp else simulado),
        )
        esperar("nova", f"http://localhost:{a.puerto}/health", procesos["nova"])
        procesos["avisos"] = encender(
            "avisos", ["npm", "run", "-s", "eventos:enviar"], arm, entorno(arm / ".env.local")
        )
        if not comprobar(a, v):
            raise Problema(f"La conexión no quedó completa. Registros en {REGISTROS}")
        puente = Puente(a.puerto, v) if whatsapp else None
        if puente:
            print("▶ WhatsApp de prueba")
            codigo, _ = puente.leer()
            if codigo in (401, 403):
                raise Problema("Kapso rechazó KAPSO_API_KEY. Corrígela en .env o --sin-whatsapp.")
            if codigo == 200:
                bien("Kapso responde: leo los mensajes del número de prueba")
        elif not a.sin_whatsapp:
            print("▶ WhatsApp de prueba\n  · Sin clave de Kapso en .env: solo simulador.")
        print(
            "\nTODO CONECTADO"
            + (
                f"\n\n  ESCRIBE POR WHATSAPP AL  {TELEFONO_PRUEBA}"
                f"\n  o abre  https://wa.me/{re.sub(r'[^0-9]', '', TELEFONO_PRUEBA)}\n"
                if whatsapp
                else ""
            )
            + f"\n  Chat de prueba  http://localhost:{a.puerto}/sim"
            + f"\n  Panel del ARM   http://localhost:{a.puerto_arm}/panel"
            + f"\n  Registros       {REGISTROS}\nCtrl+C apaga lo que encendí.",
            flush=True,
        )
        while True:
            time.sleep(CADA)
            if puente:
                puente.pasar()
            for nombre, proceso in procesos.items():
                if proceso.poll() is not None:
                    raise Problema(f"Se apagó {nombre}. Mira {REGISTROS / nombre}.log")
    finally:
        for proceso in procesos.values():
            apagar(proceso)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Problema as exc:
        print(f"\n✗ {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nApagado.")
