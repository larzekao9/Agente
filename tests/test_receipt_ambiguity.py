"""Pruebas offline de ARM #6 en Agente: comprobantes ambiguos, ilegibles y ADR-001 (sin IA)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.memory import InMemorySaver

from nova.arm.client import ArmApiError
from nova.arm.schemas import (
    Codigo,
    Concepto,
    DatosLeidos,
    EntradaRegistrarComprobante,
    SalidaRegistrarComprobante,
    Validaciones,
)
from nova.execution.arm_tools import tool_registrar_comprobante
from nova.execution.receipt_extractor import ExtractedReceipt
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.infra.storage import LocalPrivateStorage
from nova.orchestration.graph import build_nova_graph, run_agent_turn


class DummyGateway:
    async def chat(self, messages: list[ChatMessage], **kwargs: Any) -> ChatResponse:
        return ChatResponse(content="noop", model_used="dummy")

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 1024

    async def health(self) -> bool:
        return True


class FakeExtractor:
    def __init__(self, result: ExtractedReceipt) -> None:
        self._result = result

    async def extract(self, image_bytes: bytes) -> ExtractedReceipt:
        return self._result


class FakeAmbiguousArm:
    """OrderSystem falso que simula 409 comprobante_ambiguo hasta recibir destino explícito."""

    def __init__(self, candidatos: list[dict[str, Any]]) -> None:
        self._candidatos = candidatos
        self.calls: list[dict[str, Any]] = []

    async def get_customer_order(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        order_code: str | None = None,
    ) -> list[Any]:
        return []

    async def register_receipt(
        self,
        *,
        tenant_id: str,
        resource_id: str,
        image_bytes: bytes,
        kapso_message_id: str,
        datos_leidos: DatosLeidos | None = None,
        order_code: str | None = None,
        concept: Literal["pedido", "envio"] | None = None,
        step: str = "registrar_comprobante",
    ) -> SalidaRegistrarComprobante:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "resource_id": resource_id,
                "kapso_message_id": kapso_message_id,
                "order_code": order_code,
                "concept": concept,
                "datos_leidos": datos_leidos,
            }
        )
        matching = [
            c
            for c in self._candidatos
            if (order_code is None or c["pedidoCodigo"] == order_code)
            and (concept is None or c["concepto"] == concept)
        ]
        if len(matching) > 1:
            raise ArmApiError(
                status_code=409,
                codigo="comprobante_ambiguo",
                message="Hay más de un pago pendiente",
                detalles={"candidatos": self._candidatos},
            )
        if not matching:
            raise ArmApiError(
                status_code=404,
                codigo="sin_pedido_por_pagar",
                message="No hay pedido pendiente",
            )
        chosen = matching[0]
        return SalidaRegistrarComprobante(
            ok=True,
            comprobanteId=77,
            pedidoCodigo=chosen["pedidoCodigo"],
            totalBs=float(chosen["montoBs"]),
            montoLeidoBs=datos_leidos.montoBs if datos_leidos else None,
            validaciones=Validaciones(
                legible=True,
                monto_ok=True,
                destinatario_ok=True,
                operacion_nueva=True,
                fecha_ok=True,
            ),
            concepto=Concepto(chosen["concepto"]),
            estado="por_validar",
        )


def _readable_receipt(amount_cents: int = 3800, op: str = "OP-SYN-1") -> ExtractedReceipt:
    return ExtractedReceipt(
        is_readable=True,
        amount_cents=amount_cents,
        operation_number=op,
        recipient_name="Ferretería El Tornillo Feliz S.R.L.",
        receipt_date=datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
    )


def test_contract_schema_includes_receipt_ambiguity_fields() -> None:
    schema_path = Path(__file__).resolve().parents[1] / "contracts" / "arm-api-v1.schema.json"
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    error_enum = raw["$defs"]["ErrorApiArm"]["properties"]["codigo"]["enum"]
    assert "comprobante_ambiguo" in error_enum
    assert Codigo.comprobante_ambiguo.value == "comprobante_ambiguo"

    props = raw["$defs"]["Entrada_registrarComprobante"]["properties"]
    assert "pedidoCodigo" in props
    assert "concepto" in props

    entrada = EntradaRegistrarComprobante(
        resourceId="wa:+59170000001",
        imagenBase64="iVBORw0KGgo=",
        pedidoCodigo="P-0002",
        concepto=Concepto.envio,
    )
    assert entrada.pedidoCodigo == "P-0002"
    assert entrada.concepto == Concepto.envio


async def test_e18_unreadable_image_asks_clarification_without_calling_arm(
    tmp_path: Path,
) -> None:
    storage = LocalPrivateStorage(tmp_path / "e18")
    saved = storage.save_bytes(
        tenant_id="ferreteria",
        content=b"\x89PNG\r\n\x1a\nblurry",
        mime_type="image/png",
    )
    arm = FakeAmbiguousArm([{"pedidoCodigo": "P-0001", "concepto": "pedido", "montoBs": 38.0}])
    graph = build_nova_graph(
        gateway=DummyGateway(),
        arm=arm,  # type: ignore[arg-type]
        storage=storage,
        receipt_extractor=FakeExtractor(ExtractedReceipt(is_readable=False)),
    )
    res = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_e18",
        customer_id="u1",
        resource_id="wa:+59170000001",
        message_id="wamid.e18.1",
        user_input="",
        has_image=True,
        media_storage_key=saved.storage_key,
    )
    assert len(arm.calls) == 0
    assert "no pude leer" in res["reply_text"].lower()
    assert "confirmado" not in res["reply_text"].lower()


async def test_e20_ambiguous_same_amount_asks_and_registers_after_clarification(
    tmp_path: Path,
) -> None:
    storage = LocalPrivateStorage(tmp_path / "e20")
    saved = storage.save_bytes(
        tenant_id="ferreteria",
        content=b"\x89PNG\r\n\x1a\nreceipt-38",
        mime_type="image/png",
    )
    candidatos = [
        {"pedidoCodigo": "P-0002", "concepto": "pedido", "montoBs": 38.0},
        {"pedidoCodigo": "P-0003", "concepto": "pedido", "montoBs": 38.0},
    ]
    arm = FakeAmbiguousArm(candidatos)
    graph = build_nova_graph(
        gateway=DummyGateway(),
        arm=arm,  # type: ignore[arg-type]
        storage=storage,
        receipt_extractor=FakeExtractor(_readable_receipt(3800, "OP-E20")),
        checkpointer=InMemorySaver(),
    )

    # Turno 1: imagen sin indicar pedido -> ARM devuelve 409 comprobante_ambiguo.
    t1 = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_e20",
        customer_id="u1",
        resource_id="wa:+59170000001",
        message_id="wamid.e20.1",
        user_input="",
        has_image=True,
        media_storage_key=saved.storage_key,
    )
    assert len(arm.calls) == 1
    assert arm.calls[0]["order_code"] is None
    assert "P-0002" in t1["reply_text"] and "P-0003" in t1["reply_text"]
    assert "confirmado" not in t1["reply_text"].lower()
    assert t1["pending_action"]["kind"] == "clarify_receipt"

    # Turno 2: cliente responde solo con monto ("el de 38") -> sigue ambiguo, NO llama a ARM.
    t2 = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_e20",
        customer_id="u1",
        resource_id="wa:+59170000001",
        message_id="wamid.e20.2",
        user_input="el de 38",
        has_image=False,
    )
    assert len(arm.calls) == 1
    assert "P-0002" in t2["reply_text"] and "P-0003" in t2["reply_text"]
    assert t2["pending_action"]["kind"] == "clarify_receipt"

    # Turno 3: cliente aclara explícitamente "P-0002" -> registra en por_validar.
    t3 = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_e20",
        customer_id="u1",
        resource_id="wa:+59170000001",
        message_id="wamid.e20.3",
        user_input="es para el P-0002",
        has_image=False,
    )
    assert len(arm.calls) == 2
    assert arm.calls[1]["order_code"] == "P-0002"
    assert arm.calls[1]["concept"] == "pedido"
    assert "P-0002" in t3["reply_text"]
    assert "por validar" in t3["reply_text"].lower()
    assert "confirmado" not in t3["reply_text"].lower()
    assert t3["pending_action"] is None


async def test_shipping_vs_order_collision_disambiguated_by_concept(
    tmp_path: Path,
) -> None:
    storage = LocalPrivateStorage(tmp_path / "envio")
    saved = storage.save_bytes(
        tenant_id="ferreteria",
        content=b"\x89PNG\r\n\x1a\nreceipt-envio-38",
        mime_type="image/png",
    )
    candidatos = [
        {"pedidoCodigo": "P-0001", "concepto": "envio", "montoBs": 38.0},
        {"pedidoCodigo": "P-0002", "concepto": "pedido", "montoBs": 38.0},
    ]
    arm = FakeAmbiguousArm(candidatos)
    graph = build_nova_graph(
        gateway=DummyGateway(),
        arm=arm,  # type: ignore[arg-type]
        storage=storage,
        receipt_extractor=FakeExtractor(_readable_receipt(3800, "OP-ENV")),
        checkpointer=InMemorySaver(),
    )

    t1 = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_env",
        customer_id="u1",
        resource_id="wa:+59170000001",
        message_id="wamid.env.1",
        user_input="",
        has_image=True,
        media_storage_key=saved.storage_key,
    )
    assert len(arm.calls) == 1
    assert "envío del pedido p-0001" in t1["reply_text"].lower()
    assert "P-0002" in t1["reply_text"]

    t2 = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_env",
        customer_id="u1",
        resource_id="wa:+59170000001",
        message_id="wamid.env.2",
        user_input="es para el envío",
        has_image=False,
    )
    assert len(arm.calls) == 2
    assert arm.calls[1]["order_code"] == "P-0001"
    assert arm.calls[1]["concept"] == "envio"
    assert "envío del pedido p-0001" in t2["reply_text"].lower()
    assert "por validar" in t2["reply_text"].lower()


async def test_explicit_order_and_concept_in_same_turn(tmp_path: Path) -> None:
    storage = LocalPrivateStorage(tmp_path / "same_turn")
    saved = storage.save_bytes(
        tenant_id="ferreteria",
        content=b"\x89PNG\r\n\x1a\nreceipt-same-turn",
        mime_type="image/png",
    )
    candidatos = [
        {"pedidoCodigo": "P-0001", "concepto": "envio", "montoBs": 25.0},
        {"pedidoCodigo": "P-0002", "concepto": "pedido", "montoBs": 38.0},
    ]
    arm = FakeAmbiguousArm(candidatos)
    graph = build_nova_graph(
        gateway=DummyGateway(),
        arm=arm,  # type: ignore[arg-type]
        storage=storage,
        receipt_extractor=FakeExtractor(_readable_receipt(2500, "OP-SAME")),
    )
    res = await run_agent_turn(
        graph,
        tenant_id="ferreteria",
        conversation_id="c_same",
        customer_id="u1",
        resource_id="wa:+59170000001",
        message_id="wamid.same.1",
        user_input="Aquí está el comprobante del envío del P-0001",
        has_image=True,
        media_storage_key=saved.storage_key,
    )
    assert len(arm.calls) == 1
    assert arm.calls[0]["order_code"] == "P-0001"
    assert arm.calls[0]["concept"] == "envio"
    assert "por validar" in res["reply_text"].lower()


async def test_adr001_nova_handles_missing_receipt_capability_gracefully() -> None:
    class StandaloneBackend:
        """Backend sin capacidad de comprobantes (ADR-001)."""

    res = await tool_registrar_comprobante(
        StandaloneBackend(),  # type: ignore[arg-type]
        tenant_id="ferreteria",
        resource_id="wa:+59170000001",
        image_bytes=b"\x89PNG\r\n\x1a\nimg",
        kapso_message_id="wamid.standalone.1",
    )
    assert res.ok is False
    assert res.unavailable is True
    assert res.error_code == "receipt_not_supported"
    assert "confirmado" not in res.reply_text.lower()
