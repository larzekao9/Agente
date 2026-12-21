"""Aviso a la bandeja del ARM: estado real del pase a persona y último mensaje (G-B5, D7, D10)."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nova.channel import arm_events_router, aviso_arm
from nova.channel.aviso_arm import avisar_en_segundo_plano, datos_para_aviso

HACE = datetime.now(UTC) - timedelta(minutes=2)


def _conn(acciones: list[str], ultimo: dict[str, Any], status: str = "handoff") -> Any:
    """Conexión falsa con el estado de la conversación, su auditoría y el último mensaje."""

    class FakeCursor:
        def __init__(self) -> None:
            self._res: Any = None

        async def __aenter__(self) -> "FakeCursor":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            pass

        async def execute(self, sql: str, params: Any = None, **_kw: Any) -> None:
            if "SELECT status FROM conversations" in sql:
                self._res = {"status": status}
            elif "action = ANY(%s)" in sql:
                hallada = [a for a in acciones if a in params[2]]
                self._res = (
                    {
                        "action": hallada[-1],
                        "actor_username": "dueno",
                        "reason": "reclamo",
                        "created_at": HACE,
                    }
                    if hallada
                    else None
                )
            elif "FROM inbox_messages" in sql:
                self._res = ultimo
            elif "display_name" in sql:
                self._res = {"display_name": "Ana"}

        async def fetchone(self) -> Any:
            return self._res

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

    return FakeConn()


async def test_si_el_cliente_vuelve_a_escribir_sigue_pidiendo_persona() -> None:
    """El error original: un segundo mensaje la marcaba «tomada» y la sacaba de la lista."""
    conn = _conn(
        ["handoff_to_human"],
        {"autor": "cliente", "cuerpo": "¿hola, hay alguien?", "momento": HACE},
    )
    datos = await datos_para_aviso(conn, tenant_id="t", conversation_id=5)
    assert datos["estado"] == "pide_persona"
    assert datos["pide_persona"] is True
    assert datos["tomada_por"] is None
    assert datos["motivo"] == "reclamo"
    assert datos["ultimo_autor"] == "cliente"
    assert datos["vista_previa"] == "¿hola, hay alguien?"
    assert datos["nombre"] == "Ana"


async def test_tomada_se_informa_con_quien_la_tomo() -> None:
    conn = _conn(
        ["handoff_to_human", "handoff_taken"],
        {"autor": "persona", "cuerpo": "Ya le ayudo", "momento": HACE},
    )
    datos = await datos_para_aviso(conn, tenant_id="t", conversation_id=5)
    assert (datos["estado"], datos["tomada_por"], datos["pide_persona"]) == (
        "tomada",
        "dueno",
        False,
    )
    assert datos["ultimo_autor"] == "persona"


async def test_devuelta_al_agente_vuelve_a_agente() -> None:
    conn = _conn(
        ["handoff_to_human", "handoff_taken", "resume_from_handoff"],
        {"autor": "agente", "cuerpo": "¿Algo más?", "momento": HACE},
        status="open",
    )
    datos = await datos_para_aviso(conn, tenant_id="t", conversation_id=5)
    assert datos["estado"] == "agente" and datos["pide_persona"] is False


@pytest.fixture(autouse=True)
def _avisos_encendidos(monkeypatch: pytest.MonkeyPatch) -> None:
    """Estas pruebas usan un ARM falso: aquí sí se avisa a la bandeja."""
    from nova.config import Settings

    monkeypatch.setattr(aviso_arm, "get_settings", lambda: Settings(arm_avisar_bandeja=True))


async def test_el_aviso_va_en_segundo_plano_y_un_error_no_se_propaga() -> None:
    recibidos: list[dict[str, Any]] = []

    class Arm:
        async def notify_conversation(self, **kw: Any) -> bool:
            recibidos.append(kw)
            raise RuntimeError("ARM caído")

    datos = {
        "estado": "pide_persona",
        "tomada_por": None,
        "motivo": None,
        "pide_persona": True,
        "ultimo_autor": "cliente",
        "vista_previa": "hola",
        "ultimo_en": HACE.isoformat(),
        "nombre": None,
    }
    tarea = avisar_en_segundo_plano(
        Arm(), tenant_id="t", conversation_id=5, resource_id="wa:+591", datos=datos
    )
    assert tarea is not None
    assert tarea in aviso_arm._TAREAS  # la referencia se guarda mientras corre
    await tarea
    await asyncio.sleep(0)
    assert tarea not in aviso_arm._TAREAS
    assert recibidos[0]["estado"] == "pide_persona" and recibidos[0]["pide_persona"] is True


async def test_los_eventos_tambien_avisan_a_la_bandeja(monkeypatch: pytest.MonkeyPatch) -> None:
    avisos: list[dict[str, Any]] = []

    class Arm:
        async def notify_conversation(self, **kw: Any) -> bool:
            avisos.append(kw)
            return True

    from nova.orchestration import turn_service

    monkeypatch.setattr(turn_service, "build_default_arm", lambda _s, _t: Arm())
    evento = arm_events_router.ArmEvent(
        id="e1", tipo="pago_aprobado", tenantId="t", pedidoCodigo="P-0001", resourceId="wa:+591"
    )
    datos = {
        "estado": "agente",
        "tomada_por": None,
        "motivo": None,
        "pide_persona": False,
        "ultimo_autor": "sistema",
        "vista_previa": "¡Su pago fue confirmado!",
        "ultimo_en": HACE.isoformat(),
        "nombre": None,
    }
    arm_events_router._avisar_bandeja(evento, 5, datos)
    await asyncio.gather(*aviso_arm._TAREAS)
    assert avisos and avisos[0]["ultimo_autor"] == "sistema"
    # Sin resourceId no hay a quién atribuir la conversación: no se avisa.
    sin_cliente = evento.model_copy(update={"resourceId": None})
    arm_events_router._avisar_bandeja(sin_cliente, 5, datos)
    assert len(avisos) == 1


def test_con_el_aviso_apagado_no_se_avisa(monkeypatch: pytest.MonkeyPatch) -> None:
    from nova.config import Settings

    monkeypatch.setattr(aviso_arm, "get_settings", lambda: Settings(arm_avisar_bandeja=False))

    class Arm:
        async def notify_conversation(self, **_kw: Any) -> bool:
            raise AssertionError("no debía avisar")

    datos = {"estado": "agente", "ultimo_autor": "agente", "vista_previa": "", "ultimo_en": "",
             "pide_persona": False}  # fmt: skip
    assert (
        avisar_en_segundo_plano(
            Arm(), tenant_id="t", conversation_id=1, resource_id="wa:+591", datos=datos
        )
        is None
    )
