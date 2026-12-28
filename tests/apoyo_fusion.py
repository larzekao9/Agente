"""Dobles de prueba compartidos para los tests de fusión (tienda física + ARM)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx

from nova.channel.entrada import guardar_entrantes
from nova.channel.kapso_parser import parse_kapso_webhook
from nova.config import Settings
from nova.infra.db import get_db_connection
from nova.ops import salud_ia
from nova.orchestration.turn_service import process_conversation_turn
from tests.test_agente_herramientas import Arm, texto

AJUSTES = Settings(
    agent_mode="herramientas",
    model_provider="anthropic",
    kapso_api_key="",  # type: ignore[arg-type]
    kapso_phone_number_id="111",
    memoria_vectorial=False,
)


class ArmFisico(Arm):
    """ARM falso de tienda física con stock, ofertas, delivery y conteo de escrituras."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.modificaciones: int = 0

    async def modify_order(self, **kwargs: Any) -> Any:
        self.modificaciones += 1
        return await super().modify_order(**kwargs)

    async def register_delivery_data(self, **kwargs: Any) -> Any:
        self.datos_delivery.append(kwargs)
        return SimpleNamespace(model_dump=lambda: {"ok": True, "faltan": []})


class IA:
    """Claude falso que se puede apagar o programar paso a paso."""

    def __init__(self, *guion: Any) -> None:
        self.viva = True
        self.falla_el_turno = False
        self.guion = list(guion)
        self.llamadas = 0

    async def tool_turn(self, **_: Any) -> Any:
        self.llamadas += 1
        if not self.viva or self.falla_el_turno:
            raise RuntimeError("Claude no disponible")
        r = self.guion.pop(0) if self.guion else texto("Con gusto. ¿Qué producto busca?")
        if isinstance(r, Exception):
            raise r
        return r

    async def ping(self) -> bool:
        if self.viva:
            salud_ia.marcar_sana()
        else:
            salud_ia.marcar_caida()
        return self.viva


class DosIAs:
    """Simula un SDK de Anthropic con principal y respaldo para `AnthropicGateway`."""

    def __init__(self, *, principal_falla: bool = True, respuesta: str = "Listo") -> None:
        self.principal_falla = principal_falla
        self.respuesta = respuesta
        self.llamadas_principal = 0
        self.llamadas_respaldo = 0

    def cliente(self, *, es_respaldo: bool) -> Any:
        outer = self

        class _Messages:
            async def create(self, **_: Any) -> Any:
                if not es_respaldo:
                    outer.llamadas_principal += 1
                    if outer.principal_falla:
                        raise anthropic.APIConnectionError(
                            request=httpx.Request("POST", "https://api.anthropic.com/v1/messages")
                        )
                else:
                    outer.llamadas_respaldo += 1
                return SimpleNamespace(
                    content=[SimpleNamespace(type="text", text=outer.respuesta)],
                    stop_reason="end_turn",
                    usage=SimpleNamespace(input_tokens=10, output_tokens=5),
                )

        return SimpleNamespace(messages=_Messages())


class Kapso:
    """Adaptador Kapso falso en memoria."""

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.enviados: list[str] = []
        self.imagenes: list[dict[str, Any]] = []
        self.botones: list[dict[str, Any]] = []

    async def _enviar(self, cuerpo: str) -> str:
        if self.error:
            raise self.error
        self.enviados.append(cuerpo)
        return f"wamid.{uuid.uuid4().hex}"

    async def send_text(self, recipient: str, text: str) -> str:
        return await self._enviar(text)

    async def send_buttons(self, recipient: str, body_text: str, buttons: Any, **kw: Any) -> str:
        self.botones.append({"text": body_text, "buttons": buttons, **kw})
        return await self._enviar(body_text)

    async def send_image(self, recipient: str, **kw: Any) -> str:
        self.imagenes.append(dict(kw))
        return await self._enviar(f"[imagen] {kw.get('caption') or ''}")

    async def marcar_leido_y_escribiendo(self, message_id: str) -> None:
        return None


class Cliente:
    """Cliente real contra `fusion_test` para probar turnos de punta a punta."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or AJUSTES
        self.tenant = f"t_{uuid.uuid4().hex[:10]}"
        self.chat = f"c_{uuid.uuid4().hex[:10]}"
        self.telefono = f"5917{str(uuid.uuid4().int)[:7]}"
        self.conv = 0

    def mensaje(self, dicho: str, *, cuando: datetime | None = None) -> dict[str, Any]:
        return {
            "id": f"wamid.{uuid.uuid4().hex}",
            "type": "text",
            "from": self.telefono,
            "timestamp": str(int((cuando or datetime.now(UTC)).timestamp())),
            "text": {"body": dicho},
            "kapso": {
                "direction": "inbound",
                "whatsapp_conversation_id": self.chat,
                "phone_number": self.telefono,
            },
        }

    async def escribe(self, dicho: str) -> None:
        payload = {"message": self.mensaje(dicho), "conversation": {"id": self.chat}}
        async with get_db_connection(self.settings, register_pgvector=False) as conn:
            normal = parse_kapso_webhook(
                payload, tenant_id=self.tenant, idempotency_key=uuid.uuid4().hex
            )
            _, convs = await guardar_entrantes(conn, normal, tenant_id=self.tenant, payload=payload)
            await conn.commit()
        self.conv = convs[0]

    async def turno(self, ia: Any, kapso: Kapso, arm: Any = None) -> dict[str, Any]:
        return await process_conversation_turn(
            settings=self.settings,
            tenant_id=self.tenant,
            conversation_db_id=self.conv,
            gateway=ia,
            arm=arm or ArmFisico(),
            enable_rag=False,
            adapter=kapso,  # type: ignore[arg-type]
        )

    async def sql(self, consulta: str, *args: Any) -> list[dict[str, Any]]:
        async with get_db_connection(self.settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(consulta, (self.tenant, *args))
                filas = list(await cur.fetchall()) if cur.description else []
            await conn.commit()
        return filas

    async def pendientes(self) -> int:
        return len(
            await self.sql(
                "SELECT id FROM inbox_messages WHERE tenant_id = %s AND status = 'pending'"
            )
        )

    async def salida(self) -> list[dict[str, Any]]:
        return await self.sql("SELECT * FROM outbox_messages WHERE tenant_id = %s ORDER BY id")

    async def limpiar(self) -> None:
        for tabla in ("outbox_messages", "inbox_messages", "turn_traces"):
            await self.sql(f"DELETE FROM {tabla} WHERE tenant_id = %s")
