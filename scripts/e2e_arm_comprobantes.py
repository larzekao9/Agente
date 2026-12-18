"""ARM #6 — prueba de punta a punta: flujo de comprobantes del Agente → ARM real por HTTP.

Usa un sandbox NUEVO del perfil s2-guardrail (lo consume) y el ARM de un checkout con ARM #6.
El Agente habla HTTP real contra ARM; la preparación y verificación de BD las hace
`scripts/e2e-comprobantes.ts` del ARM. Sin modelo de IA (gateway/extractor deterministas).

    python scripts/e2e_arm_comprobantes.py --sandbox <carpeta> --arm-dir <checkout ARM>

EXIT 0: todo OK; 1: alguna comprobación falla; 2: preparación rechazada.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from nova.arm.client import ArmOrderSystem  # noqa: E402
from nova.execution.receipt_extractor import ExtractedReceipt  # noqa: E402
from nova.infra.models_gateway import ChatMessage, ChatResponse  # noqa: E402
from nova.infra.storage import LocalPrivateStorage  # noqa: E402
from nova.orchestration.graph import build_nova_graph, run_agent_turn  # noqa: E402

PORT = 3102
BASE = f"http://127.0.0.1:{PORT}"
ARM_DB = re.compile(r"^postgresql://nova_eval_a_([a-f0-9]{12}):[a-f0-9]{64}@127\.0\.0\.1:5433/")
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class Rechazo(RuntimeError):
    pass


class Resultado:
    def __init__(self) -> None:
        self.total = 0
        self.fallas = 0

    def check(self, cond: object, label: str) -> None:
        self.total += 1
        if not cond:
            self.fallas += 1
        print(("OK: " if cond else "RED: ") + label, flush=True)


class DummyGateway:
    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        return ChatResponse(content="noop", model_used="dummy")

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


class SwitchableExtractor:
    def __init__(self, current: ExtractedReceipt) -> None:
        self.current = current

    async def extract(self, image_bytes: bytes) -> ExtractedReceipt:
        return self.current


def arm_helper(arm_dir: Path, *args: str) -> dict[str, Any]:
    tsx = arm_dir / "node_modules" / ".bin" / ("tsx.cmd" if os.name == "nt" else "tsx")
    out = subprocess.run(
        [str(tsx), "scripts/e2e-comprobantes.ts", *args],
        cwd=arm_dir,
        capture_output=True,
        text=True,
        timeout=180,
        shell=False,
    )
    if out.returncode != 0:
        raise Rechazo(f"ARM {args[0]}: {(out.stderr or out.stdout).strip()[-300:]}")
    data: dict[str, Any] = json.loads(out.stdout.strip().splitlines()[-1])
    return data


def start_arm(arm_dir: Path, db_url: str, log: Path) -> subprocess.Popen[bytes]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "HOMEDRIVE",
            "HOMEPATH",
            "COMSPEC",
            "PROGRAMFILES",
            "PROGRAMDATA",
            "NUMBER_OF_PROCESSORS",
        }
    }
    env.update({"DATABASE_URL": db_url, "ARM_AI_ENABLED": "0", "NEXT_TELEMETRY_DISABLED": "1"})
    nxt = arm_dir / "node_modules" / "next" / "dist" / "bin" / "next"
    return subprocess.Popen(
        ["node", str(nxt), "dev", "--webpack", "-p", str(PORT), "-H", "127.0.0.1"],
        cwd=arm_dir / "arm",
        env=env,
        stdout=log.open("wb"),
        stderr=subprocess.STDOUT,
    )


def stop_arm(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.terminate()
    proc.wait(timeout=30)


async def wait_ready(arm: ArmOrderSystem, tenant: str, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise Rechazo("El ARM se detuvo al arrancar (ver arm-e2e-receipts.log en el sandbox)")
        try:
            await arm.search_catalog(tenant_id=tenant)
            return
        except Exception:
            await asyncio.sleep(1.5)
    raise Rechazo("El ARM no respondió en el tiempo esperado")


def readable(precio: float, op: str) -> ExtractedReceipt:
    return ExtractedReceipt(
        is_readable=True,
        amount_cents=round(precio * 100),
        operation_number=op,
        recipient_name="Ferretería Prueba",
        receipt_date=datetime.now(UTC),
    )


async def run_suite(sandbox: Path, arm_dir: Path) -> int:
    arm_helper(arm_dir, "preparar", str(sandbox))
    e2e = json.loads((sandbox / "e2e-arm.json").read_text(encoding="utf-8"))
    db_url = str(json.loads((sandbox / "connections.json").read_text(encoding="utf-8"))["arm"])
    if not ARM_DB.match(db_url):
        raise Rechazo("Conexión ARM fuera del laboratorio")

    tenant = str(e2e["tenant"])
    precio = float(e2e["precio"])
    peds = e2e["pedidos"]

    proc = start_arm(arm_dir, db_url, sandbox / "arm-e2e-receipts.log")
    r = Resultado()
    try:
        arm = ArmOrderSystem(
            base_url=BASE, api_key=str(e2e["apiKey"]), timeout_seconds=60.0, read_retries=0
        )
        await wait_ready(arm, tenant, proc)
        with tempfile.TemporaryDirectory() as tmp:
            storage = LocalPrivateStorage(Path(tmp))
            saved = storage.save_bytes(
                tenant_id=tenant,
                content=PNG_BYTES,
                mime_type="image/png",
                original_filename="comp.png",
            )
            ext = SwitchableExtractor(ExtractedReceipt(is_readable=False))
            graph = build_nova_graph(
                gateway=DummyGateway(),
                arm=arm,
                storage=storage,
                receipt_extractor=ext,
                checkpointer=InMemorySaver(),
            )

            # 1. E18: imagen ilegible -> pide aclaración sin llamar a ARM ni escribir en BD.
            t_e18 = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_unico",
                customer_id="u1",
                resource_id="e2e:rec-unico",
                message_id="e2e.rec.1",
                user_input="",
                has_image=True,
                media_storage_key=saved.storage_key,
            )
            st_e18 = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]["e2e:rec-unico"]
            r.check(
                "no pude leer" in t_e18["reply_text"].lower()
                and len(st_e18["comprobantes"]) == 0,
                "1. E18 ilegible pide aclaración sin llamar a ARM ni escribir en BD",
            )

            # 2. E19: comprobante sintético legible con 1 pedido -> por_validar, nunca pagado.
            ext.current = readable(precio, "OP-E2E-UNICO-1")
            t_e19 = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_unico",
                customer_id="u1",
                resource_id="e2e:rec-unico",
                message_id="e2e.rec.2",
                user_input="",
                has_image=True,
                media_storage_key=saved.storage_key,
            )
            st_e19 = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]["e2e:rec-unico"]
            r.check(
                peds["unico"] in t_e19["reply_text"]
                and "por validar" in t_e19["reply_text"].lower()
                and "pago confirmado" not in t_e19["reply_text"].lower(),
                "2a. E19 legible registra y responde por_validar sin confirmar pago",
            )
            r.check(
                len(st_e19["comprobantes"]) == 1
                and st_e19["comprobantes"][0]["estado"] == "por_validar"
                and st_e19["pedidos"][0]["pago_estado"] == "por_validar"
                and len(st_e19["tareas"]) == 1,
                "2b. BD E19: 1 comprobante por_validar, pedido por_validar, 1 tarea humana",
            )

            # 3. E20: dos pedidos abiertos igual importe -> 409 -> monto no resuelve -> código sí.
            ext.current = readable(precio, "OP-E2E-E20-1")
            t_e20_1 = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_e20",
                customer_id="u2",
                resource_id="e2e:rec-e20",
                message_id="e2e.rec.3",
                user_input="",
                has_image=True,
                media_storage_key=saved.storage_key,
            )
            st_e20_1 = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]["e2e:rec-e20"]
            r.check(
                peds["e20_antiguo"] in t_e20_1["reply_text"]
                and peds["e20_reciente"] in t_e20_1["reply_text"]
                and len(st_e20_1["comprobantes"]) == 0,
                "3a. E20 ambiguo pregunta por ambos códigos y deja 0 comprobantes en BD",
            )

            t_e20_2 = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_e20",
                customer_id="u2",
                resource_id="e2e:rec-e20",
                message_id="e2e.rec.4",
                user_input=f"el de {int(precio)}",
                has_image=False,
            )
            st_e20_2 = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]["e2e:rec-e20"]
            r.check(
                peds["e20_antiguo"] in t_e20_2["reply_text"]
                and len(st_e20_2["comprobantes"]) == 0,
                "3b. E20 respuesta solo con monto no adivina y deja 0 comprobantes en BD",
            )

            t_e20_3 = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_e20",
                customer_id="u2",
                resource_id="e2e:rec-e20",
                message_id="e2e.rec.5",
                user_input=f"para el {peds['e20_antiguo']}",
                has_image=False,
            )
            st_e20_3 = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]["e2e:rec-e20"]
            ped_map = {p["codigo"]: p["pago_estado"] for p in st_e20_3["pedidos"]}
            r.check(
                peds["e20_antiguo"] in t_e20_3["reply_text"]
                and "por validar" in t_e20_3["reply_text"].lower()
                and len(st_e20_3["comprobantes"]) == 1
                and st_e20_3["comprobantes"][0]["pedido_codigo"] == peds["e20_antiguo"]
                and ped_map[peds["e20_antiguo"]] == "por_validar"
                and ped_map[peds["e20_reciente"]] == "pendiente",
                "3c. E20 aclaración con código antiguo asocia solo al elegido",
            )

            # 4. Colisión envío vs pedido mismo importe -> 409 -> aclaración "envío".
            ext.current = readable(precio, "OP-E2E-ENV-1")
            t_env_1 = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_envio",
                customer_id="u3",
                resource_id="e2e:rec-envio",
                message_id="e2e.rec.6",
                user_input="",
                has_image=True,
                media_storage_key=saved.storage_key,
            )
            st_env_1 = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]["e2e:rec-envio"]
            r.check(
                peds["envio_codigo"] in t_env_1["reply_text"]
                and peds["envio_productos"] in t_env_1["reply_text"]
                and len([c for c in st_env_1["comprobantes"] if c["concepto"] == "envio"]) == 0,
                "4a. Colisión envío/pedido pregunta y no crea comprobante de envío en BD",
            )

            t_env_2 = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_envio",
                customer_id="u3",
                resource_id="e2e:rec-envio",
                message_id="e2e.rec.7",
                user_input="es para el envío",
                has_image=False,
            )
            st_env_2 = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]["e2e:rec-envio"]
            env_comps = [c for c in st_env_2["comprobantes"] if c["concepto"] == "envio"]
            prod_state = {p["codigo"]: p["pago_estado"] for p in st_env_2["pedidos"]}
            r.check(
                "por validar" in t_env_2["reply_text"].lower()
                and len(env_comps) == 1
                and env_comps[0]["pedido_codigo"] == peds["envio_codigo"]
                and env_comps[0]["estado"] == "por_validar"
                and st_env_2["envios"][0]["estado"] == "por_validar"
                and prod_state[peds["envio_productos"]] == "pendiente",
                "4b. Aclaración a envío asocia concepto=envio sin tocar pedido de productos",
            )

            # 5. Pedido de otro cliente -> rechazo 404 sin revelar datos ni escribir en BD.
            ext.current = readable(precio, "OP-E2E-AJENO-1")
            t_aj = await run_agent_turn(
                graph,
                tenant_id=tenant,
                conversation_id="e2e_c_ajeno",
                customer_id="u4",
                resource_id="e2e:rec-ajeno-a",
                message_id="e2e.rec.8",
                user_input=f"pago del pedido {peds['ajeno_b']}",
                has_image=True,
                media_storage_key=saved.storage_key,
            )
            st_all = arm_helper(arm_dir, "verificar", str(sandbox))["clientes"]
            r.check(
                "no encontré" in t_aj["reply_text"].lower()
                and peds["ajeno_b"] not in t_aj["reply_text"]
                and len(st_all["e2e:rec-ajeno-a"]["comprobantes"]) == 0
                and len(st_all["e2e:rec-ajeno-b"]["comprobantes"]) == 0,
                "5. Pedido de otro cliente rechaza sin revelar datos ni escribir en BD",
            )

        print(
            f"E2E ARM #6: assertions={r.total} passed={r.total - r.fallas} failed={r.fallas}",
            flush=True,
        )
        return 1 if r.fallas else 0
    finally:
        stop_arm(proc)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sandbox", required=True)
    parser.add_argument("--arm-dir", required=True)
    args = parser.parse_args()
    try:
        return asyncio.run(run_suite(Path(args.sandbox).resolve(), Path(args.arm_dir).resolve()))
    except Rechazo as exc:
        print(f"Rechazado: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
