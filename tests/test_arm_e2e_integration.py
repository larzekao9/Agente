"""Prueba E2E de Fase 2: flujo completo Agente Python → ARM real por HTTP.

Flujo verificado:
  buscar → cotizar → crear pedido → registrar comprobante (por_validar) → consultar estado
  + idempotencia en repetición
  + escalar a humano (silencio en BD del agente + tarea atencion_cliente en el ARM)
  + verificador de salida contra montos y códigos devueltos por el ARM
  + caso ARM caído (mensaje neutro sin inventar datos)

Requiere variables de entorno ARM_E2E_BASE_URL, ARM_E2E_TENANT_ID y ARM_E2E_API_KEY
(si no están definidas, la prueba se omite limpiamente en pytest normal).
"""

import os
import time
from datetime import UTC, datetime

import pytest

from nova.arm.client import ARM_UNAVAILABLE_FALLBACK_MESSAGE, ArmOrderSystem
from nova.arm.schemas import DatosLeidos
from nova.channel import repository as channel_repo
from nova.channel.models import CustomerIdentity
from nova.config import get_settings
from nova.execution.arm_tools import (
    tool_buscar_catalogo,
    tool_consultar_pedido,
    tool_cotizar_carrito,
    tool_crear_pedido,
    tool_escalar_a_humano,
    tool_registrar_comprobante,
)
from nova.execution.output_verifier import verify_output_text
from nova.infra.db import get_db_connection
from nova.security.handoff import is_conversation_in_handoff

PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xcf"
    b"\xc0\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.integration
async def test_phase2_e2e_slice_against_real_arm() -> None:
    base_url = os.getenv("ARM_E2E_BASE_URL", "").strip()
    tenant_id = os.getenv("ARM_E2E_TENANT_ID", "").strip()
    api_key = os.getenv("ARM_E2E_API_KEY", "").strip()
    if not (base_url and tenant_id and api_key):
        pytest.skip("ARM_E2E_BASE_URL / ARM_E2E_TENANT_ID / ARM_E2E_API_KEY no configurados")

    arm = ArmOrderSystem(base_url=base_url, api_key=api_key, timeout_seconds=10.0)
    run_tag = str(int(time.time()))
    resource_id = f"wa:+5917009{run_tag[-4:]}"

    # 1. Buscar catálogo real en el ARM
    r_cat = await tool_buscar_catalogo(arm, tenant_id=tenant_id)
    assert r_cat.ok is True
    productos = r_cat.data["productos"]
    assert len(productos) >= 1
    elegido = next((p for p in productos if p["stock"] > 0), productos[0])
    assert verify_output_text(
        r_cat.reply_text, authorized_amounts_bs=r_cat.authorized_amounts_bs
    ).ok

    # 2. Cotizar carrito en el ARM (delivery → envioPorCotizar)
    r_cot = await tool_cotizar_carrito(
        arm,
        tenant_id=tenant_id,
        items=[(elegido["id"], 1)],
        delivery_type="delivery",
    )
    assert r_cot.ok is True
    assert r_cot.data["subtotal_bs"] == elegido["precio_bs"]
    assert verify_output_text(
        r_cot.reply_text, authorized_amounts_bs=r_cot.authorized_amounts_bs
    ).ok

    # 3. Crear pedido con Idempotency-Key derivada del mensaje de Kapso
    msg_pedido = f"wamid.e2e.ped.{run_tag}"
    r_ped = await tool_crear_pedido(
        arm,
        tenant_id=tenant_id,
        resource_id=resource_id,
        items=[(elegido["id"], 1)],
        delivery_type="recojo",
        kapso_message_id=msg_pedido,
    )
    assert r_ped.ok is True
    codigo = r_ped.data["codigo"]
    total_bs = r_ped.data["total_bs"]
    assert verify_output_text(
        r_ped.reply_text,
        authorized_amounts_bs=r_ped.authorized_amounts_bs,
        authorized_order_codes=r_ped.authorized_order_codes,
    ).ok

    # 3b. Replay idempotente: mismo mensaje de Kapso devuelve el MISMO código
    r_ped_dup = await tool_crear_pedido(
        arm,
        tenant_id=tenant_id,
        resource_id=resource_id,
        items=[(elegido["id"], 1)],
        delivery_type="recojo",
        kapso_message_id=msg_pedido,
    )
    assert r_ped_dup.ok is True
    assert r_ped_dup.data["codigo"] == codigo

    # 4. Registrar comprobante (siempre queda en por_validar, nunca pagado)
    r_comp = await tool_registrar_comprobante(
        arm,
        tenant_id=tenant_id,
        resource_id=resource_id,
        image_bytes=PNG_1X1,
        kapso_message_id=f"wamid.e2e.comp.{run_tag}",
        datos_leidos=DatosLeidos(
            montoBs=total_bs,
            nroOperacion=f"OP-E2E-{run_tag}",
            destinatario="Ferretería El Tornillo Feliz S.R.L.",
        ),
    )
    assert r_comp.ok is True
    assert r_comp.data["estado"] == "por_validar"
    assert r_comp.data["pedidoCodigo"] == codigo
    assert verify_output_text(
        r_comp.reply_text,
        authorized_amounts_bs=r_comp.authorized_amounts_bs,
        authorized_order_codes=r_comp.authorized_order_codes,
    ).ok

    # 5. Consultar estado del pedido (cliente dueño ve por_validar; cliente ajeno recibe 404)
    r_est = await tool_consultar_pedido(
        arm, tenant_id=tenant_id, resource_id=resource_id, order_code=codigo
    )
    assert r_est.ok is True
    assert r_est.data["pedidos"][0]["pagoEstado"] == "por_validar"
    assert verify_output_text(
        r_est.reply_text,
        authorized_amounts_bs=r_est.authorized_amounts_bs,
        authorized_order_codes=r_est.authorized_order_codes,
    ).ok

    r_ajeno = await tool_consultar_pedido(
        arm, tenant_id=tenant_id, resource_id="wa:+59179999999", order_code=codigo
    )
    assert r_ajeno.ok is False
    assert r_ajeno.error_code == "pedido_no_existe"

    # 6. Escalar a humano: silencio guardado en BD del agente + tarea atencion_cliente en ARM
    settings = get_settings()
    async with get_db_connection(settings, register_pgvector=False) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (tenant_id, f"Tenant {tenant_id}"),
            )
        customer_id = await channel_repo.upsert_customer(
            conn,
            tenant_id=tenant_id,
            identity=CustomerIdentity(phone_e164=resource_id.replace("wa:", "")),
        )
        conv_id = await channel_repo.upsert_conversation(
            conn,
            tenant_id=tenant_id,
            customer_id=customer_id,
            channel="whatsapp",
            external_conversation_id=f"conv_e2e_{run_tag}",
            last_inbound_at=datetime.now(UTC),
        )
        r_esc = await tool_escalar_a_humano(
            conn,
            arm,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            customer_id=customer_id,
            resource_id=resource_id,
            reason="solicita_descuento_mayoreo",
            summary="Cliente pide descuento por volumen en prueba E2E",
            kapso_message_id=f"wamid.e2e.esc.{run_tag}",
            pedido_codigo=codigo,
        )
        await conn.commit()
        assert r_esc.ok is True
        assert r_esc.data["silenced"] is True
        assert isinstance(r_esc.data["arm_tarea_id"], int)
        assert await is_conversation_in_handoff(conn, tenant_id=tenant_id, conversation_id=conv_id)

    # 7. Caso ARM caído: mensaje neutro sin inventar datos
    arm_down = ArmOrderSystem(
        base_url="http://127.0.0.1:59998",
        api_key=api_key,
        timeout_seconds=1.0,
        read_retries=0,
    )
    r_down = await tool_buscar_catalogo(arm_down, tenant_id=tenant_id, query="martillo")
    assert r_down.ok is False
    assert r_down.unavailable is True
    assert r_down.reply_text == ARM_UNAVAILABLE_FALLBACK_MESSAGE
