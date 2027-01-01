"""Pruebas de Fase 6 (Nova): POST /arm/plataforma/receta con tool_turn y reintento."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from nova.config import Settings, get_settings
from nova.security.arm_events_auth import compute_arm_inbox_signature


class _GatewayRecetaFalso:
    def __init__(self, respuestas: list[Any]) -> None:
        self._respuestas = list(respuestas)
        self.llamadas = 0

    async def tool_turn(self, **_kwargs: Any) -> Any:
        self.llamadas += 1
        return self._respuestas.pop(0)


async def test_ruta_receta_valida_y_reintenta_una_vez(monkeypatch: pytest.MonkeyPatch) -> None:
    from nova.main import create_app

    secret = "secreto-de-prueba-de-32-caracteres!!"
    cfg: Settings = get_settings().model_copy(update={"arm_events_secret": SecretStr(secret)})
    monkeypatch.setattr("nova.channel.arm_plataforma_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

    resp_mala = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="No usé la herramienta")],
        stop_reason="end_turn",
    )
    resp_buena = SimpleNamespace(
        content=[
            SimpleNamespace(
                type="tool_use",
                name="describir_lista",
                id="tu_1",
                input={
                    "titulo_desde": 1,
                    "titulo_hasta": 1,
                    "primera_fila": 2,
                    "columnas": [
                        {"indice": 1, "campo": "nombre", "variante": None},
                        {"indice": 2, "campo": "precio", "variante": None},
                    ],
                    "filas_de_categoria": False,
                    "moneda": "BOB",
                },
            )
        ],
        stop_reason="tool_use",
    )
    gw = _GatewayRecetaFalso([resp_mala, resp_buena])
    app = create_app(cfg)
    app.state.receta_model_gateway = gw
    client = TestClient(app)

    body = json.dumps({"filas": [["Nombre", "Precio"], ["Martillo", 65]]}).encode()
    ts = str(int(time.time()))
    sig = compute_arm_inbox_signature("POST", "/arm/plataforma/receta", body, ts, secret, "t_rec")
    r = client.post(
        "/arm/plataforma/receta",
        content=body,
        headers={
            "X-Tenant-Id": "t_rec",
            "X-Arm-Timestamp": ts,
            "X-Arm-Signature": sig,
            "Content-Type": "application/json",
        },
    )
    assert r.status_code == 200
    assert gw.llamadas == 2
    assert r.json()["primera_fila"] == 2
    assert r.json()["moneda"] == "BOB"
