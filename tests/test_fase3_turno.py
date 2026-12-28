"""Pruebas de Fase 3: resiliencia del turno, no repetir escrituras, QR sin botones y modos."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from nova.agente.cerebro import turno_con_herramientas
from nova.arm.schemas import Pedido
from nova.config import Settings
from nova.infra import db
from nova.infra.models_gateway import AnthropicGateway
from nova.ops import salud_ia
from nova.ops.degradation import DegradationMode
from nova.ops.observability import set_emergency_mode
from nova.orchestration import fila as fila_mod
from nova.orchestration import turn_service
from nova.orchestration.turn_service import reply_payload
from tests.apoyo_fusion import AJUSTES, IA, ArmFisico, Cliente, DosIAs, Kapso
from tests.test_agente_herramientas import herramienta, texto, turno


@pytest.fixture(autouse=True)
def _limpiar_estado_global() -> Any:
    salud_ia.reiniciar()
    fila_mod._FILAS.clear()
    yield
    salud_ia.reiniciar()
    fila_mod._FILAS.clear()


@pytest.fixture
async def cliente() -> AsyncIterator[Cliente]:
    c = Cliente()
    await c.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Prueba Fase 3')")
    yield c
    await c.limpiar()


def test_qr_sale_como_imagen_sin_botones_y_foto_producto_conserva_botones() -> None:
    """El QR (image_base64) va como imagen sin botones; foto de producto (image_url) sí lleva."""
    qr_turn = {
        "outbound_image": {"image_base64": "AAAA", "mime_type": "image/png"},
        "reply_buttons": ["Sí", "No"],
    }
    res_qr = reply_payload("Pedido P-100 creado.", qr_turn)
    assert res_qr["delivery_mode"] == "image"
    assert "buttons" not in res_qr["payload"]
    assert res_qr["payload"]["image_base64"] == "AAAA"

    foto_turn = {
        "outbound_image": {"image_url": "https://tienda.example/prod.jpg"},
        "reply_buttons": ["Lo quiero", "Ver más"],
    }
    res_foto = reply_payload("Plancha a vapor Bs 180", foto_turn)
    assert res_foto["delivery_mode"] == "buttons"
    assert res_foto["payload"]["header_image"]["image_url"] == "https://tienda.example/prod.jpg"


@pytest.mark.asyncio
async def test_principal_caida_y_respaldo_sano() -> None:
    """Si la IA principal falla y el respaldo responde, el cliente recibe la respuesta normal."""
    dos = DosIAs(principal_falla=True, respuesta="Hola desde respaldo")
    cfg = Settings(
        anthropic_api_key="k1",  # type: ignore[arg-type]
        anthropic_model="claude-haiku-5-5",
        anthropic_model_respaldo="claude-sonnet-5",
        anthropic_api_key_respaldo="k2",  # type: ignore[arg-type]
    )
    gw = AnthropicGateway(cfg)
    gw._ias = lambda: [  # type: ignore[method-assign]
        ("claude-haiku-5-5", dos.cliente(es_respaldo=False)),
        ("claude-sonnet-5", dos.cliente(es_respaldo=True)),
    ]
    resp = await gw.tool_turn(
        system=[{"type": "text", "text": "s"}],
        messages=[{"role": "user", "content": "hola"}],
        tools=[],
    )
    assert resp.content[0].text == "Hola desde respaldo"
    assert dos.llamadas_principal == 1
    assert dos.llamadas_respaldo == 1


@pytest.mark.asyncio
async def test_claude_falla_despues_de_modificar_pedido_no_repite_escritura() -> None:
    """Regla 3.4: si Claude falla tras modificar_pedido, el ARM recibe una sola modificación."""
    arm = ArmFisico()
    arm.pedidos = [
        Pedido.model_validate(
            {
                "codigo": "P-200",
                "estado": "creado",
                "situacion": "Pendiente de pago",
                "pagoEstado": "pendiente",
                "tipoEntrega": "recojo",
                "zona": None,
                "entrega": "por_preparar",
                "total_bs": 180.0,
                "items": [
                    {
                        "productoId": "T-1",
                        "nombre": "Taladro inalámbrico 18V",
                        "cantidad": 1,
                        "precio_unitario_bs": 180.0,
                    }
                ],
            }
        )
    ]
    ia = IA(
        herramienta(
            "modificar_pedido",
            codigo="P-200",
            cantidades=[{"producto_id": "T-1", "cantidad": 2}],
        ),
        RuntimeError("Timeout de Claude tras escribir"),
    )
    res = await turno(ia, arm, "Cambia mi pedido P-200 a 2 taladros")
    assert arm.modificaciones == 1
    assert res["reply_text"]
    assert "P-200" in res["reply_text"] or "Registré" in res["reply_text"]


@pytest.mark.asyncio
async def test_claude_falla_tras_escritura_sin_vista_pasa_a_persona() -> None:
    """Regla 3.4 sin bloque en t.vistas: responde mensaje fijo y pide pase a persona."""
    arm = ArmFisico()
    ia = IA(
        herramienta("datos_de_envio", texto="Av. Banzer 4to anillo"),
        RuntimeError("Claude cayó después de guardar datos de envío"),
    )
    res = await turno_con_herramientas(
        gateway=ia,
        arm=arm,
        settings=AJUSTES,
        tenant_id="default",
        resource_id="wa:59170000001",
        message_id="wamid.1",
        user_input="Mi dirección es Av. Banzer 4to anillo",
        transcript=[],
        related_past=[],
        customer_context="",
        topic_state={},
    )
    assert res["handoff_requested"] is True
    assert "Registré su solicitud" in res["reply_text"]


@pytest.mark.asyncio
async def test_ia_caida_deja_pending_un_aviso_y_al_volver_contesta_una_vez(
    cliente: Cliente,
) -> None:
    """Con IA caída: mensaje sigue pending, sale 1 solo aviso (sin 🎄), al volver contesta 1 vez."""
    ia, kapso = IA(texto("Con gusto, le ayudo con las planchas.")), Kapso()
    ia.viva = False

    await cliente.escribe("Hola, qué planchas tienen?")
    r1 = await cliente.turno(ia, kapso)
    assert r1["status"] == "en_espera"
    assert r1["ia_caida"] is True
    assert await cliente.pendientes() == 1
    assert len(kapso.enviados) == 1
    assert "🎄" not in kapso.enviados[0]

    # Segundo intento mientras sigue caída: NO repite el aviso de espera.
    r2 = await cliente.turno(ia, kapso)
    assert r2["status"] == "en_espera"
    assert len(kapso.enviados) == 1

    # Vuelve la IA: contesta una sola vez.
    ia.viva = True
    salud_ia.marcar_sana()
    r3 = await cliente.turno(ia, kapso)
    assert r3["status"] == "processed"
    assert await cliente.pendientes() == 0
    assert len(kapso.enviados) == 2
    assert "planchas" in kapso.enviados[-1].lower()


@pytest.mark.asyncio
async def test_mensaje_que_llega_durante_turno_se_atiende_en_el_siguiente(
    cliente: Cliente,
) -> None:
    """Si llega un segundo mensaje mientras corre un turno, queda pendiente para el siguiente."""
    esperando = asyncio.Event()
    continuar = asyncio.Event()

    class IALenta(IA):
        async def tool_turn(self, **kw: Any) -> Any:
            if self.llamadas == 0:
                self.llamadas += 1
                esperando.set()
                await continuar.wait()
                return texto("Primera respuesta.")
            return await super().tool_turn(**kw)

    ia, kapso = IALenta(texto("Segunda respuesta.")), Kapso()
    await cliente.escribe("Mensaje uno")
    tarea = asyncio.create_task(cliente.turno(ia, kapso))
    await esperando.wait()

    await cliente.escribe("Mensaje dos")
    continuar.set()
    r1 = await tarea
    assert r1["status"] == "processed"
    assert await cliente.pendientes() == 1

    r2 = await cliente.turno(ia, kapso)
    assert r2["status"] == "processed"
    assert await cliente.pendientes() == 0
    assert len(kapso.enviados) == 2


@pytest.mark.asyncio
async def test_30_conversaciones_con_turnos_a_la_vez_6_respeta_pool() -> None:
    """30 conversaciones concurrentes con TURNOS_A_LA_VEZ=6 respetan el tope del pool."""
    cfg = Settings(
        agent_mode="herramientas",
        model_provider="anthropic",
        kapso_api_key="",  # type: ignore[arg-type]
        turnos_a_la_vez=6,
        db_pool_max=10,
        memoria_vectorial=False,
    )
    await db.abrir_pool(cfg)
    clientes = [Cliente(cfg) for _ in range(30)]
    ia = IA()
    kapso = Kapso()
    arm = ArmFisico()
    max_activos = 0
    activos = 0

    original = turn_service.process_conversation_turn

    async def contado(**kw: Any) -> dict[str, Any]:
        nonlocal activos, max_activos
        activos += 1
        max_activos = max(max_activos, activos)
        try:
            return await original(**kw)
        finally:
            activos -= 1

    try:
        for c in clientes:
            await c.sql("INSERT INTO tenants (tenant_id, name) VALUES (%s, 'Carga')")
            await c.escribe("Hola")

        fila = fila_mod.la_fila(cfg.turnos_a_la_vez)

        async def correr(c: Cliente) -> dict[str, Any]:
            clave = (c.tenant, c.conv)
            assert fila.anotar(clave)
            async with fila.turno(clave):
                return await contado(
                    settings=cfg,
                    tenant_id=c.tenant,
                    conversation_db_id=c.conv,
                    gateway=ia,
                    arm=arm,
                    enable_rag=False,
                    adapter=kapso,  # type: ignore[arg-type]
                )

        resultados = await asyncio.gather(*(correr(c) for c in clientes))
        assert all(r["status"] == "processed" for r in resultados)
        assert max_activos <= cfg.turnos_a_la_vez
        assert max_activos < cfg.db_pool_max
    finally:
        for c in clientes:
            await c.limpiar()
        await db.cerrar_pool()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "modo",
    [
        DegradationMode.READ_ONLY,
        DegradationMode.NO_LLM,
        DegradationMode.HUMAN_ONLY,
        DegradationMode.OFF,
    ],
)
async def test_modos_de_emergencia_pasan_al_grafo_sin_bloquearse(
    cliente: Cliente,
    modo: DegradationMode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """En modos de emergencia el turno delega al grafo igual que en c451507."""
    async with db.get_db_connection(AJUSTES, register_pgvector=False) as conn:
        await set_emergency_mode(
            conn,
            tenant_id=cliente.tenant,
            mode=modo,
            actor_username="admin",
            actor_role="owner",
        )
        await conn.commit()

    llamo_grafo = False

    async def fake_run_agent_turn(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal llamo_grafo
        llamo_grafo = True
        return {
            "route": "emergency",
            "route_source": "degradation",
            "route_reason": modo.value,
            "model_tier": "none",
            "model_used": "none",
            "used_fallback": False,
            "handoff_requested": modo == DegradationMode.HUMAN_ONLY,
            "reply_text": f"Modo {modo.value}",
        }

    monkeypatch.setattr(turn_service, "run_agent_turn", fake_run_agent_turn)
    await cliente.escribe("Hola, quiero comprar")
    ia, kapso = IA(), Kapso()
    res = await cliente.turno(ia, kapso)
    assert llamo_grafo is True
    assert ia.llamadas == 0
    assert res["status"] == "processed"


@pytest.mark.asyncio
async def test_olvida_mis_datos_borra_hilo_del_grafo(
    cliente: Cliente,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Al confirmar borrado de datos, también se elimina el hilo en el checkpointer del grafo."""
    borrados: list[str] = []

    class FakeCheckpointer:
        async def adelete_thread(self, thread_id: str) -> None:
            borrados.append(thread_id)

    class FakeGraphCM:
        async def __aenter__(self) -> Any:
            return type("G", (), {"checkpointer": FakeCheckpointer()})()

        async def __aexit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(turn_service, "open_postgres_graph", lambda **_kw: FakeGraphCM())
    # Simular que ya pidió olvidar y ahora confirma
    ia = IA(texto("Listo, borré tus datos."))
    kapso = Kapso()
    await cliente.escribe("Olvida mis datos")
    await cliente.turno(ia, kapso)
    await cliente.escribe("Sí, borra mis datos")
    fake_mem = SimpleNamespace(
        text="Sí, borra mis datos",
        topic=SimpleNamespace(as_state=lambda: {}),
        notice="",
        forget=True,
    )
    monkeypatch.setattr(turn_service, "load_memory", AsyncMock(return_value=fake_mem))
    monkeypatch.setattr(
        turn_service, "store_memory", AsyncMock(return_value="Listo, borré tus datos.")
    )
    await cliente.turno(ia, kapso)
    assert len(borrados) == 1
