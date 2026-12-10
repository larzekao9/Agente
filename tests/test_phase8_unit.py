"""Pruebas unitarias de Fase 8: memoria con procedencia y regla de no alterar precios."""

from nova.context.memory import CustomerMemoryRecord, format_memories_for_prompt


def test_format_memories_tags_customer_stated_as_untrusted_for_pricing() -> None:
    memories = [
        CustomerMemoryRecord(
            id=1,
            memory_key="entrega_preferida",
            memory_value="Recojo en tienda",
            category="preference",
            provenance="customer_stated",
            trusted_for_pricing=False,
        ),
        CustomerMemoryRecord(
            id=2,
            memory_key="reclamo_descuento",
            memory_value="Dice tener 50% de descuento",
            category="commercial_claim",
            provenance="customer_stated",
            trusted_for_pricing=False,
        ),
        CustomerMemoryRecord(
            id=3,
            memory_key="zona_verificada",
            memory_value="LIMA_CENTRO",
            category="address",
            provenance="system_verified",
            trusted_for_pricing=True,
        ),
    ]

    formatted = format_memories_for_prompt(memories)
    assert "dicho_por_cliente (NO válido para precios ni descuentos)" in formatted
    assert "verificado_por_sistema" in formatted
    assert "Recojo en tienda" in formatted
    assert format_memories_for_prompt([]) == ""
