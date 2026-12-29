"""Pruebas de integración de Fase 2: bloqueo por cliente en PostgreSQL."""

import uuid

import pytest

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.orchestration.turn_lock import acquire_conversation_turn_lock


@pytest.mark.integration
async def test_per_conversation_turn_lock_prevents_concurrent_turns() -> None:
    """Verifica que el advisory lock en Postgres garantice un turno a la vez por cliente."""
    settings = get_settings()
    tenant_id = settings.nova_default_tenant_id
    conv_id = f"conv_lock_{uuid.uuid4().hex[:8]}"

    async with (
        get_db_connection(settings, register_pgvector=False) as conn_1,
        get_db_connection(settings, register_pgvector=False) as conn_2,
    ):
        acquired_1 = await acquire_conversation_turn_lock(
            conn_1,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            wait=True,
        )
        assert acquired_1 is True

        # Mientras conn_1 sostiene el turno, conn_2 no puede adquirir el bloqueo
        acquired_2 = await acquire_conversation_turn_lock(
            conn_2,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            wait=False,
        )
        assert acquired_2 is False

        # Al cerrar la transacción de conn_1, el bloqueo se libera y conn_2 puede avanzar
        await conn_1.commit()

        acquired_2_after = await acquire_conversation_turn_lock(
            conn_2,
            tenant_id=tenant_id,
            conversation_id=conv_id,
            wait=False,
        )
        assert acquired_2_after is True
        await conn_2.commit()
