"""Diagnóstico opt-in del router con datos sintéticos; nunca imprime la clave.

Ejecutar desde Agente: uv run python scripts/probe_router.py --model <modelo>
La clave se lee de HOSTED_API_KEY o mediante una pregunta sin eco.
"""

import argparse
import asyncio
import getpass
import json
import os
import struct
import sys
import zlib
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import SecretStr

from nova.config import Settings
from nova.infra.models_gateway import ChatMessage, ModelUnavailableError, get_model_gateway

from nova.infra.responses_client import (
    ResponsesClient,
    ResponsesError,
    image_message,
    response_text,
)


def synthetic_png() -> bytes:
    """PNG RGB de 16x16 píxeles rojos, sin metadatos ni datos de clientes."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    rows = (b"\x00" + b"\xff\x00\x00" * 16) * 16
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


async def run(args: argparse.Namespace, key: str) -> int:
    client = ResponsesClient(args.base_url, key, timeout=args.timeout)
    checks: dict[str, Any] = {}

    async def check(name: str, call: Callable[[], Awaitable[dict[str, Any]]]) -> None:
        try:
            details = await call()
            checks[name] = {"ok": True, **details}
        except (ResponsesError, ModelUnavailableError, ValueError) as exc:
            # ResponsesError is sanitized by the client; do not print raw exceptions from other code.
            checks[name] = {
                "ok": False,
                "error": str(exc) if isinstance(exc, (ResponsesError, ModelUnavailableError)) else "Datos inválidos",
            }

    async def models() -> dict[str, Any]:
        data = await client.models()
        items = data.get("data") or data.get("models")
        if not isinstance(items, list):
            raise ResponsesError("Catálogo no reconocido")
        ids = [
            item.get("id") or item.get("slug")
            for item in items
            if isinstance(item, dict)
        ]
        return {"model_count": len(ids), "selected_model_listed": args.model in ids}

    async def text() -> dict[str, Any]:
        data = await client.respond(
            args.model, [{"role": "user", "content": "Responde únicamente NOVA_OK."}]
        )
        if response_text(data).strip() != "NOVA_OK":
            raise ResponsesError("Marcador de texto no coincide")
        return {}

    async def structured() -> dict[str, Any]:
        data = await client.respond(
            args.model,
            [{"role": "user", "content": 'Devuelve el objeto JSON exacto {"ok": true}.'}],
            json_mode=True,
        )
        if json.loads(response_text(data)) != {"ok": True}:
            raise ResponsesError("Marcador JSON no coincide")
        return {}

    async def vision() -> dict[str, Any]:
        data = await client.respond(
            args.vision_model,
            [
                image_message(
                    "¿De qué color es la imagen? Responde solo rojo o azul.",
                    synthetic_png(),
                    "image/png",
                )
            ],
        )
        if response_text(data).strip().lower().rstrip(".") != "rojo":
            raise ResponsesError("No identificó el color sintético")
        return {}

    async def runtime() -> dict[str, Any]:
        cfg = Settings(
            _env_file=None,
            model_provider="responses",
            hosted_base_url=args.base_url,
            hosted_api_key=SecretStr(key),
            hosted_model=args.model,
            hosted_router_model="",
            hosted_fallback_model="",
            hosted_timeout_seconds=args.timeout,
        )
        gateway = get_model_gateway(cfg)
        result = await gateway.chat(
            [ChatMessage(role="user", content='Devuelve JSON exacto {"ok": true}.')],
            model=cfg.ollama_chat_model,
            json_mode=True,
        )
        if json.loads(result.content) != {"ok": True}:
            raise ResponsesError("Marcador del gateway no coincide")
        return {
            "model": result.model_used,
            "latency_ms": result.latency_ms,
            "input_tokens": result.prompt_tokens,
            "output_tokens": result.completion_tokens,
            "semantic_memory_enabled": cfg.semantic_memory_enabled,
        }

    async def vision_json() -> dict[str, Any]:
        data = await client.respond(
            args.vision_model,
            [
                image_message(
                    'Devuelve JSON con clave "color": rojo o azul según la imagen.',
                    synthetic_png(),
                    "image/png",
                )
            ],
            json_mode=True,
        )
        if json.loads(response_text(data)) != {"color": "rojo"}:
            raise ResponsesError("Marcador JSON de visión no coincide")
        return {}

    async def embedding() -> dict[str, Any]:
        vector = await client.embed(args.embedding_model, "Una ferretería de prueba.")
        return {"dimensions": len(vector)}

    await check("models", models)
    await check("text", text)
    await check("json", structured)
    if args.runtime:
        await check("runtime", runtime)
    if args.vision_model:
        await check("vision", vision)
        if args.runtime:
            await check("vision_json", vision_json)
    else:
        checks["vision"] = {"ok": None, "reason": "Modelo no indicado"}
    if args.embedding_model:
        await check("embedding", embedding)
    else:
        checks["embedding"] = {"ok": None, "reason": "Modelo no indicado"}
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 1 if any(value["ok"] is False for value in checks.values()) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://api.mwapi.dev")
    parser.add_argument("--model", required=True)
    parser.add_argument("--vision-model")
    parser.add_argument("--embedding-model")
    parser.add_argument("--runtime", action="store_true", help="Prueba también el gateway de Nova")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()
    key = os.environ.get("HOSTED_API_KEY") or getpass.getpass("API key del router: ")
    if not key.strip() or args.timeout <= 0:
        print("Falta la clave o timeout inválido", file=sys.stderr)
        return 2
    try:
        return asyncio.run(run(args, key))
    except ValueError:
        print("Configuración del router inválida", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
