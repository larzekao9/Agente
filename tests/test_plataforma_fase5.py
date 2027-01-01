"""Pruebas de Fase 5 (Nova): ArmDePrueba bloquea toda escritura y POST /arm/plataforma/probar."""

from __future__ import annotations

import inspect
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from nova.arm.client import ArmApiError, OrderSystem
from nova.arm.schemas import (
    Producto,
    SalidaCotizarCarrito,
    SalidaInformacionNegocio,
)
from nova.config import Settings, get_settings
from nova.infra.db import get_db_connection
from nova.security.arm_events_auth import compute_arm_inbox_signature


class _ArmEspia:
    """Registra cualquier método invocado; solo permite lecturas en prueba."""

    def __init__(self) -> None:
        self.llamadas: list[str] = []

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        self.llamadas.append("search_catalog")
        return [
            Producto(
                id="P1",
                nombre="Martillo 16 oz",
                categoria="Herramientas",
                marca="Truper",
                precio_bs=65.0,
                stock=10,
                descripcion="Martillo de acero",
                precio_mayoreo_desde_unidades=5,
                atributos={},
            )
        ]

    async def quote_cart(
        self, *, tenant_id: str, items: list[tuple[str, int]], delivery_type: str
    ) -> SalidaCotizarCarrito:
        self.llamadas.append("quote_cart")
        return SalidaCotizarCarrito.model_validate(
            {
                "ok": True,
                "subtotal_bs": 65.0,
                "descuento_bs": 0.0,
                "envio_bs": 0.0,
                "total_bs": 65.0,
                "zona": None,
                "moneda": "Bs",
                "envioPorCotizar": False,
                "lineas": [
                    {
                        "productoId": "P1",
                        "nombre": "Martillo 16 oz",
                        "cantidad": 1,
                        "precio_unitario_bs": 65.0,
                        "subtotal_bs": 65.0,
                    }
                ],
            }
        )

    async def get_business_info(self, *, tenant_id: str) -> SalidaInformacionNegocio:
        self.llamadas.append("get_business_info")
        return SalidaInformacionNegocio.model_validate(
            {
                "nombre": "Ferretería Prueba",
                "rubro": "Ferretería",
                "delivery": True,
                "direccion": "Av. Principal",
                "ubicacionLink": "",
                "horarioTexto": "Lunes a viernes 8:00 a 18:00",
                "recojoDireccion": "Av. Principal",
                "recojoHorario": "8:00 a 18:00",
                "metodosPago": [],
                "qr": None,
                "enlaceTienda": None,
            }
        )

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 3) -> list[Any]:
        self.llamadas.append("search_policies")
        return []

    async def search_offers(
        self, *, tenant_id: str, texto: str | None = None, producto_ids: list[str] | None = None
    ) -> list[Any]:
        self.llamadas.append("search_offers")
        return []

    def __getattr__(self, name: str) -> Any:
        async def _escritura(*_args: Any, **_kwargs: Any) -> Any:
            self.llamadas.append(f"ESCRITURA:{name}")
            raise AssertionError(f"Se intentó llamar escritura real: {name}")

        return _escritura


async def test_arm_de_prueba_bloquea_todas_las_escrituras_de_order_system() -> None:
    from nova.channel.prueba_agente import LECTURAS_PERMITIDAS, ArmDePrueba

    espia = _ArmEspia()
    prueba = ArmDePrueba(espia)  # type: ignore[arg-type]

    # Lecturas permitidas pasan
    assert len(await prueba.search_catalog(tenant_id="t1")) == 1
    assert await prueba.get_customer_order(tenant_id="t1", resource_id="prueba:panel") == []

    # create_order cotiza y arma PRUEBA-1 sin llamar create_order en el ARM real
    creado = await prueba.create_order(
        tenant_id="t1",
        resource_id="prueba:panel",
        items=[("P1", 1)],
        delivery_type="recojo",
        kapso_message_id="m1",
    )
    assert creado.codigo == "PRUEBA-1"
    assert not any(c.startswith("ESCRITURA:") for c in espia.llamadas)

    # Recorrer TODOS los métodos del protocolo OrderSystem: ninguna escritura llega al ARM real
    for nombre, _ in inspect.getmembers(OrderSystem, predicate=inspect.isfunction):
        if nombre.startswith("_") or nombre in LECTURAS_PERMITIDAS:
            continue
        if nombre in ("get_customer_order", "create_order", "request_human", "notify_conversation"):
            continue
        metodo = getattr(prueba, nombre)
        with pytest.raises(ArmApiError):
            await metodo(tenant_id="t1", resource_id="prueba:panel")

    # Cualquier método nuevo desconocido también falla por defecto
    with pytest.raises(ArmApiError):
        await prueba.nuevo_metodo_escritura_futuro(tenant_id="t1")

    assert not any(c.startswith("ESCRITURA:") for c in espia.llamadas)


class _GatewayFalso:
    async def tool_turn(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="¡Hola! Soy Sofía. ¿Qué busca?")],
            stop_reason="end_turn",
            model="fake-claude",
            usage=SimpleNamespace(input_tokens=10, output_tokens=10),
        )


async def test_ruta_probar_no_escribe_en_bd(monkeypatch: pytest.MonkeyPatch) -> None:
    from nova.main import create_app

    secret = "secreto-de-prueba-de-32-caracteres!!"
    cfg: Settings = get_settings().model_copy(update={"arm_events_secret": SecretStr(secret)})
    monkeypatch.setattr("nova.channel.arm_plataforma_router.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.security.arm_events_auth.get_settings", lambda: cfg)
    monkeypatch.setattr("nova.main.get_settings", lambda: cfg)

    app = create_app(cfg)
    app.state.prueba_model_gateway = _GatewayFalso()
    app.state.prueba_arm_client = _ArmEspia()
    client = TestClient(app)

    body = json.dumps(
        {
            "texto": "Hola, tienen martillos?",
            "historial": [],
            "estado": {},
            "agente": {
                "nombre": "Sofía",
                "trato": "usted",
                "atiende": "siempre",
                "indicaciones": "Los lunes no hay delivery.",
            },
        }
    ).encode()
    ts = str(int(time.time()))
    sig = compute_arm_inbox_signature("POST", "/arm/plataforma/probar", body, ts, secret, "t_prb")

    resp = client.post(
        "/arm/plataforma/probar",
        content=body,
        headers={
            "X-Tenant-Id": "t_prb",
            "X-Arm-Timestamp": ts,
            "X-Arm-Signature": sig,
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "Sofía" in data["texto"]

    # Comprobar 0 filas escritas en conversations y turn_traces para t_prb
    async with get_db_connection(cfg, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute("SELECT count(*) AS n FROM conversations WHERE tenant_id = 't_prb'")
        assert int(str((await cur.fetchone() or {})["n"])) == 0
        await cur.execute("SELECT count(*) AS n FROM turn_traces WHERE tenant_id = 't_prb'")
        assert int(str((await cur.fetchone() or {})["n"])) == 0
