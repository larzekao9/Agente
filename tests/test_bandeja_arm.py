"""Pruebas de Fase B en el agente: API firmada `/arm/bandeja`, outbox humano, D7, D8, D9, D10."""

import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nova.arm.client import ArmOrderSystem
from nova.channel import arm_inbox_router
from nova.config import Settings
from nova.context.transcript import load_transcript
from nova.security.arm_events_auth import (
    compute_arm_inbox_signature,
    verify_arm_inbox_signature,
)
from nova.security.handoff import (
    escalate_conversation_to_human,
    estado_handoff,
    is_conversation_in_handoff,
    mark_handoff_taken,
    maybe_release_stale_handoff,
    resume_conversation_from_handoff,
)

SECRET = "secreto-bandeja-pruebas-123456"


def _signed_headers(
    method: str,
    path_with_query: str,
    body: bytes = b"",
    *,
    tenant_id: str = "casa-electro-andina-4215",
    secret: str = SECRET,
    ts: str | None = None,
) -> dict[str, str]:
    stamp = ts or str(int(time.time()))
    sig = compute_arm_inbox_signature(method, path_with_query, body, stamp, secret, tenant_id)
    return {
        "X-Tenant-Id": tenant_id,
        "X-Arm-Timestamp": stamp,
        "X-Arm-Signature": sig,
    }


def test_firma_d8_valida_invalida_vencida_y_ruta_alterada() -> None:
    now = 1_700_000_000.0
    ts = str(int(now))
    body = b'{"usuario":"dueno@casaelectro.test"}'
    tenant = "casa-electro-andina-4215"
    sig = compute_arm_inbox_signature(
        "POST", "/arm/bandeja/conversaciones/1/tomar", body, ts, SECRET, tenant
    )
    assert verify_arm_inbox_signature(
        "POST",
        "/arm/bandeja/conversaciones/1/tomar",
        body,
        tenant_id=tenant,
        signature=sig,
        timestamp=ts,
        secret=SECRET,
        now=now,
    )
    assert not verify_arm_inbox_signature(
        "POST",
        "/arm/bandeja/conversaciones/1/tomar",
        body,
        tenant_id=tenant,
        signature="sha256=deadbeef",
        timestamp=ts,
        secret=SECRET,
        now=now,
    )
    assert not verify_arm_inbox_signature(
        "POST",
        "/arm/bandeja/conversaciones/1/tomar",
        body,
        tenant_id=tenant,
        signature=sig,
        timestamp=str(int(now - 600)),
        secret=SECRET,
        now=now,
    )
    assert not verify_arm_inbox_signature(
        "POST",
        "/arm/bandeja/conversaciones/2/tomar",
        body,
        tenant_id=tenant,
        signature=sig,
        timestamp=ts,
        secret=SECRET,
        now=now,
    )


def test_la_firma_no_sirve_para_otro_negocio() -> None:
    """Una petición capturada no se puede repetir cambiando `X-Tenant-Id`."""
    now = 1_700_000_000.0
    ts = str(int(now))
    ruta = "/arm/bandeja/conversaciones?limite=50"
    sig = compute_arm_inbox_signature("GET", ruta, b"", ts, SECRET, "casa-electro-andina-4215")
    assert verify_arm_inbox_signature(
        "GET", ruta, b"", tenant_id="casa-electro-andina-4215",
        signature=sig, timestamp=ts, secret=SECRET, now=now,
    )  # fmt: skip
    assert not verify_arm_inbox_signature(
        "GET", ruta, b"", tenant_id="otro-negocio",
        signature=sig, timestamp=ts, secret=SECRET, now=now,
    )  # fmt: skip


def test_bandeja_rechaza_firma_invalida_y_tenant_ajeno(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        arm_inbox_router,
        "get_settings",
        lambda: Settings(arm_events_secret=SECRET),  # type: ignore[arg-type]
    )

    class EmptyCursor:
        async def __aenter__(self) -> "EmptyCursor":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            pass

        async def execute(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def fetchone(self) -> None:
            return None

    class EmptyConn:
        def cursor(self) -> EmptyCursor:
            return EmptyCursor()

    @asynccontextmanager
    async def fake_db(_s: Any, **_kw: Any):
        yield EmptyConn()

    monkeypatch.setattr(arm_inbox_router, "get_db_connection", fake_db)

    app = FastAPI()
    app.include_router(arm_inbox_router.router)
    client = TestClient(app)

    r_bad = client.get(
        "/arm/bandeja/conversaciones",
        headers={
            "X-Tenant-Id": "casa-electro-andina-4215",
            "X-Arm-Timestamp": str(int(time.time())),
            "X-Arm-Signature": "sha256=invalida",
        },
    )
    assert r_bad.status_code == 401

    # Tenant ajeno no encuentra la conversación -> 404
    r_other = client.get(
        "/arm/bandeja/conversaciones/99/mensajes",
        headers=_signed_headers(
            "GET", "/arm/bandeja/conversaciones/99/mensajes", tenant_id="otro-negocio"
        ),
    )
    assert r_other.status_code == 404


def test_bandeja_lista_mensajes_responder_y_ventana_cerrada(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        arm_inbox_router,
        "get_settings",
        lambda: Settings(arm_events_secret=SECRET),  # type: ignore[arg-type]
    )
    ahora = datetime.now(UTC)
    encolados: list[dict[str, Any]] = []
    tomadas: list[tuple[int, str]] = []
    despachados: list[str] = []

    class FakeCursor:
        def __init__(self, last_inbound: datetime) -> None:
            self.last_inbound = last_inbound
            self.last_sql = ""

        async def __aenter__(self) -> "FakeCursor":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            pass

        async def execute(self, sql: str, *_a: Any, **_kw: Any) -> None:
            self.last_sql = sql

        async def fetchall(self) -> list[dict[str, Any]]:
            if "FROM conversations c" in self.last_sql:
                return [
                    {
                        "id": 7,
                        "status": "handoff",
                        "last_inbound_at": self.last_inbound,
                        "updated_at": ahora,
                        "display_name": "Ana Gómez",
                        "phone_number": "+59170001234",
                        "business_scoped_user_id": None,
                        "tomada_por": None,
                        "motivo": "pide_persona",
                        "ultimo_texto": "Mi cel es +59170001234, quiero hablar con alguien",
                        "ultimo_en": ahora,
                    }
                ]
            return [
                {
                    "id": "out-2",
                    "autor": "persona",
                    "autor_nombre": "dueno@casaelectro.test",
                    "tipo": "text",
                    "texto": "Hola Ana, te atiendo yo.",
                    "fecha": ahora,
                    "estado": "sent",
                    "media_id": None,
                },
                {
                    "id": "in-1",
                    "autor": "cliente",
                    "autor_nombre": None,
                    "tipo": "text",
                    "texto": "Quiero hablar con una persona",
                    "fecha": ahora - timedelta(minutes=1),
                    "estado": "processed",
                    "media_id": None,
                },
            ]

        async def fetchone(self) -> dict[str, Any]:
            return {
                "id": 7,
                "status": "handoff",
                "last_inbound_at": self.last_inbound,
                "updated_at": ahora,
                "display_name": "Ana Gómez",
                "phone_number": "+59170001234",
                "business_scoped_user_id": None,
                "tomada_por": None,
                "motivo": "pide_persona",
            }

    state = {"last_inbound": ahora - timedelta(hours=1)}

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor(state["last_inbound"])

        async def commit(self) -> None:
            pass

    @asynccontextmanager
    async def fake_db(_s: Any, **_kw: Any):
        yield FakeConn()

    async def fake_mark_taken(_conn: Any, **kw: Any) -> None:
        tomadas.append((kw["conversation_id"], kw["actor_username"]))

    async def fake_enqueue(_conn: Any, **kw: Any) -> int:
        encolados.append(kw)
        return 55

    async def fake_dispatch(tenant_id: str) -> None:
        despachados.append(tenant_id)

    monkeypatch.setattr(arm_inbox_router, "get_db_connection", fake_db)
    monkeypatch.setattr(arm_inbox_router, "mark_handoff_taken", fake_mark_taken)
    monkeypatch.setattr(arm_inbox_router.repository, "enqueue_outbox_message", fake_enqueue)
    monkeypatch.setattr(arm_inbox_router, "_despachar_outbox", fake_dispatch)

    app = FastAPI()
    app.include_router(arm_inbox_router.router)
    client = TestClient(app)

    # Lista (con vista previa enmascarada, D9)
    r_list = client.get(
        "/arm/bandeja/conversaciones",
        headers=_signed_headers("GET", "/arm/bandeja/conversaciones"),
    )
    assert r_list.status_code == 200
    convs = r_list.json()["conversaciones"]
    assert len(convs) == 1
    assert convs[0]["estado"] == "pide_persona"
    assert "70001234" not in convs[0]["ultimoMensaje"]

    # Mensajes con autores correctos
    r_msgs = client.get(
        "/arm/bandeja/conversaciones/7/mensajes",
        headers=_signed_headers("GET", "/arm/bandeja/conversaciones/7/mensajes"),
    )
    assert r_msgs.status_code == 200
    msgs = r_msgs.json()["mensajes"]
    assert [m["autor"] for m in msgs] == ["cliente", "persona"]

    # Responder encola con author_role='human' y despacha
    body = json.dumps(
        {"texto": "Ya reviso su caso.", "usuario": "dueno@casaelectro.test", "idempotencia": "k1"}
    ).encode()
    r_resp = client.post(
        "/arm/bandeja/conversaciones/7/responder",
        content=body,
        headers=_signed_headers("POST", "/arm/bandeja/conversaciones/7/responder", body),
    )
    assert r_resp.status_code == 200
    assert r_resp.json()["outboxId"] == 55
    assert encolados[0]["author_role"] == "human"
    assert encolados[0]["author_name"] == "dueno@casaelectro.test"
    assert tomadas == [(7, "dueno@casaelectro.test")]
    assert despachados == ["casa-electro-andina-4215"]

    # Ventana de 24 h cerrada -> 409 ventana_cerrada
    state["last_inbound"] = ahora - timedelta(hours=30)
    r_409 = client.post(
        "/arm/bandeja/conversaciones/7/responder",
        content=body,
        headers=_signed_headers("POST", "/arm/bandeja/conversaciones/7/responder", body),
    )
    assert r_409.status_code == 409
    assert r_409.json()["detail"] == "ventana_cerrada"


async def test_transcript_prefija_mensajes_de_persona() -> None:
    class FakeCursor:
        async def __aenter__(self) -> "FakeCursor":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            pass

        async def execute(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def fetchall(self) -> list[dict[str, Any]]:
            return [
                {
                    "role": "assistant",
                    "kind": "text",
                    "body": "Le confirmo en un minuto.",
                    "author_role": "human",
                },
                {"role": "user", "kind": "text", "body": "Hola", "author_role": "customer"},
            ]

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

    tr = await load_transcript(
        FakeConn(),  # type: ignore[arg-type]
        tenant_id="t",
        conversation_db_id=1,
        exclude_inbox_ids=[],
    )
    assert tr == [
        {"role": "user", "content": "Hola"},
        {"role": "assistant", "content": "[Persona del equipo] Le confirmo en un minuto."},
    ]


def _conn_handoff(hace_min: int = 30) -> tuple[Any, dict[str, Any]]:
    """Conexión falsa: guarda el estado de la conversación y sus acciones de auditoría."""
    estado: dict[str, Any] = {"status": "open", "acciones": []}
    hace = datetime.now(UTC) - timedelta(minutes=hace_min)

    class FakeCursor:
        def __init__(self) -> None:
            self._res: Any = None

        async def __aenter__(self) -> "FakeCursor":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            pass

        async def execute(self, sql: str, params: Any = None, **_kw: Any) -> None:
            if "SET status = 'handoff'" in sql:
                estado["status"] = "handoff"
            elif "SET status = 'open'" in sql:
                estado["status"] = "open"
            if "INSERT INTO audit_logs" in sql:
                for accion in (
                    "handoff_to_human",
                    "handoff_taken",
                    "resume_from_handoff",
                    "handoff_timeout_resume",
                ):
                    if f"'{accion}'" in sql:
                        actor = params[1] if accion == "handoff_taken" else "sistema"
                        estado["acciones"].append(
                            {"action": accion, "actor_username": actor, "reason": None,
                             "created_at": hace}
                        )  # fmt: skip
            elif "action = ANY(%s)" in sql:
                buscadas = params[2]
                hallada = [a for a in estado["acciones"] if a["action"] in buscadas]
                self._res = hallada[-1] if hallada else None
            elif "SELECT status FROM conversations" in sql:
                self._res = {"status": estado["status"]}

        async def fetchone(self) -> Any:
            return self._res

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

    return FakeConn(), estado


async def _pedir_persona(conn: Any) -> None:
    await escalate_conversation_to_human(
        conn, tenant_id="t", conversation_id=5, customer_id=1, reason="reclamo"
    )


async def test_tomar_silencia_y_no_libera_devolver_reactiva() -> None:
    conn, _ = _conn_handoff(hace_min=30)
    await _pedir_persona(conn)
    await mark_handoff_taken(conn, tenant_id="t", conversation_id=5, actor_username="dueno")
    assert await is_conversation_in_handoff(conn, tenant_id="t", conversation_id=5) is True
    # D7: aunque pasen 30 min (y el cliente siga escribiendo), una tomada NO se libera sola
    assert await maybe_release_stale_handoff(conn, tenant_id="t", conversation_id=5) is False
    assert await is_conversation_in_handoff(conn, tenant_id="t", conversation_id=5) is True
    estado = await estado_handoff(conn, tenant_id="t", conversation_id=5)
    assert (estado.estado, estado.tomada_por) == ("tomada", "dueno")
    # Al devolverla vuelve a responder el agente
    await resume_conversation_from_handoff(
        conn, tenant_id="t", conversation_id=5, actor_username="dueno", actor_role="supervisor"
    )
    assert await is_conversation_in_handoff(conn, tenant_id="t", conversation_id=5) is False
    assert (await estado_handoff(conn, tenant_id="t", conversation_id=5)).estado == "agente"


async def test_sin_tomar_sigue_pidiendo_persona_y_se_libera_a_los_15_min() -> None:
    conn, _ = _conn_handoff(hace_min=5)
    await _pedir_persona(conn)
    estado = await estado_handoff(conn, tenant_id="t", conversation_id=5)
    assert estado.estado == "pide_persona" and estado.tomada_por is None
    # A los 5 minutos todavía espera a una persona.
    assert await maybe_release_stale_handoff(conn, tenant_id="t", conversation_id=5) is False
    # Pasados los 15 minutos desde que se pidió, vuelve el agente.
    conn_vieja, _ = _conn_handoff(hace_min=20)
    await _pedir_persona(conn_vieja)
    assert await maybe_release_stale_handoff(conn_vieja, tenant_id="t", conversation_id=5) is True
    assert await is_conversation_in_handoff(conn_vieja, tenant_id="t", conversation_id=5) is False


async def test_notify_conversation_falla_sin_romper_y_enmascara_previa(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arm = ArmOrderSystem(settings=Settings(arm_api_base_url="http://127.0.0.1:1"), api_key="k")
    enviados: list[Any] = []

    async def fake_post(**kw: Any) -> Any:
        enviados.append(kw["payload"])
        raise RuntimeError("ARM caído")

    monkeypatch.setattr(arm, "_post", fake_post)
    ok = await arm.notify_conversation(
        tenant_id="t",
        conversacion_id="12",
        resource_id="wa:+59170001122",
        nombre="Ana",
        estado="pide_persona",
        ultimo_autor="cliente",
        vista_previa="Mi teléfono es +59170001122 y mi correo ana@ejemplo.com",
        ultimo_en=datetime.now(UTC).isoformat(),
        pide_persona=True,
        motivo="reclamo",
    )
    assert ok is False
    assert len(enviados) == 1
    assert "70001122" not in enviados[0].vistaPrevia
    assert "ana@ejemplo.com" not in enviados[0].vistaPrevia
    assert len(enviados[0].vistaPrevia) <= 120


async def test_olvidar_conversacion_borra_memoria_pero_no_los_mensajes() -> None:
    from nova.memory.long_term import olvidar_conversacion

    sentencias: list[str] = []

    class FakeCursor:
        rowcount = 2

        def __init__(self) -> None:
            self._res: Any = None

        async def __aenter__(self) -> "FakeCursor":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            pass

        async def execute(self, sql: str, *_a: Any, **_kw: Any) -> None:
            sentencias.append(" ".join(sql.split()))
            if "SELECT customer_id FROM conversations" in sql:
                self._res = {"customer_id": 9}
            elif "to_regclass" in sql:
                self._res = {"reg": None}
            else:
                self._res = None

        async def fetchone(self) -> Any:
            return self._res

        async def fetchall(self) -> list[Any]:
            return []

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

    out = await olvidar_conversacion(FakeConn(), tenant_id="t", conversation_id=5, usuario="dueno")
    texto = "\n".join(sentencias)
    assert out["olvidado"] == 1
    assert "DELETE FROM customer_memories" in texto
    assert "DELETE FROM conversation_topics" in texto
    assert "DELETE FROM conversation_vectors" in texto
    assert "forgotten_before = now()" in texto
    assert "memory_erased_by_staff" in texto
    # Los mensajes quedan: la bandeja los sigue mostrando.
    assert "DELETE FROM inbox_messages" not in texto
    assert "DELETE FROM outbox_messages" not in texto
