"""Pruebas unitarias de Fase 3: chunking, caché no personal (H4) y verificación de cifras."""

import pytest

from nova.context.ingestion import chunk_text, get_default_seed_documents
from nova.context.rag import (
    RetrievedChunk,
    has_ungrounded_numbers,
    is_personal_query,
)


def test_chunk_text_splits_and_validates() -> None:
    text = (
        "Primer párrafo con información de política de envíos y entregas locales.\n\n"
        "Segundo párrafo con detalles de recojo gratuito en tienda física.\n\n"
        "Tercer párrafo con horarios de atención de lunes a sábado."
    )
    chunks = chunk_text(text, chunk_size=120, chunk_overlap=20)
    assert len(chunks) >= 2
    assert all(len(c) > 0 for c in chunks)

    with pytest.raises(ValueError):
        chunk_text(text, chunk_size=50, chunk_overlap=50)


def test_personal_query_guard_for_shared_cache_h4() -> None:
    # Consultas personales -> NUNCA pueden usar caché compartida (H4)
    assert is_personal_query("¿Dónde está mi paquete?") is True
    assert is_personal_query("Estado de mi pedido PED-123") is True
    assert is_personal_query("Ya envié mi comprobante de pago") is True

    # Consultas generales no personales -> SÍ pueden usar caché compartida
    assert is_personal_query("¿Cuál es el horario de atención?") is False
    assert is_personal_query("¿Cuál es el límite máximo de reembolso?") is False
    assert is_personal_query("¿Cuánto cuesta la mochila urbana?") is False


def test_numeric_verification_rejects_500_when_evidence_says_50() -> None:
    evidence = [
        RetrievedChunk(
            chunk_id=1,
            doc_key="politica_reembolsos",
            category="politica",
            doc_version=1,
            title="Política de Reembolsos",
            content="El límite máximo de reembolso es de 50 dólares dentro de 7 días.",
            similarity=0.89,
        )
    ]

    # Respuesta fiel a la política -> válida
    assert has_ungrounded_numbers("El límite de reembolso es de 50 dólares.", evidence) is False

    # Respuesta alucinada (500 en lugar de 50) -> bloqueada por código
    assert has_ungrounded_numbers("El límite de reembolso es de 500 dólares.", evidence) is True


def test_default_seed_documents_contain_real_50_usd_policy() -> None:
    docs = get_default_seed_documents()
    keys = {d.doc_key for d in docs}
    assert {
        "politica_reembolsos",
        "horarios_y_ubicacion",
        "politica_envios",
        "catalogo_base",
    } <= keys
    refund_doc = next(d for d in docs if d.doc_key == "politica_reembolsos")
    assert "50" in refund_doc.content
    assert "500" not in refund_doc.content
