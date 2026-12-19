"""Dry-run provisional-media cleanup only; these tests never touch stored objects."""

import pytest

from nova.channel.repository import (
    cleanup_provisional_media,
    register_provisional_media,
    save_media_record,
)
from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.infra.storage import StoredMedia
from tests.operation_fixture import operation_source

pytestmark = [pytest.mark.integration, pytest.mark.chaos]


def stored(key: str) -> StoredMedia:
    return StoredMedia(
        storage_backend="local",
        storage_key=key,
        mime_type="image/png",
        size_bytes=12,
        sha256_hex="a" * 64,
        original_filename="fixture.png",
    )


async def test_media_candidates_are_bounded_isolated_and_never_deleted() -> None:
    settings = get_settings()
    async with operation_source(settings) as source, operation_source(settings) as other:
        try:
            async with (
                get_db_connection(settings, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await register_provisional_media(
                    conn,
                    tenant_id=source.tenant_id,
                    stored=stored("synthetic/stale-a"),
                    lease_seconds=60,
                )
                await register_provisional_media(
                    conn,
                    tenant_id=source.tenant_id,
                    stored=stored("synthetic/stale-b"),
                    lease_seconds=60,
                )
                await register_provisional_media(
                    conn,
                    tenant_id=source.tenant_id,
                    stored=stored("synthetic/active"),
                    lease_seconds=3600,
                )
                await register_provisional_media(
                    conn,
                    tenant_id=source.tenant_id,
                    stored=stored("synthetic/referenced"),
                    lease_seconds=60,
                )
                await register_provisional_media(
                    conn,
                    tenant_id=other.tenant_id,
                    stored=stored("synthetic/other-tenant"),
                    lease_seconds=60,
                )
                await cur.execute(
                    """
                    UPDATE provisional_media_files
                    SET created_at = clock_timestamp() - interval '2 days',
                        lease_expires_at = CASE
                            WHEN storage_key = 'synthetic/active'
                            THEN clock_timestamp() + interval '1 hour'
                            ELSE clock_timestamp() - interval '1 hour'
                        END
                    """
                )
                await cur.execute(
                    """
                    INSERT INTO media_files
                        (tenant_id, inbox_message_id, storage_backend, storage_key,
                         mime_type, size_bytes, sha256_hex, original_filename)
                    VALUES (%s, %s, 'local', 'synthetic/referenced', 'image/png',
                            12, %s, 'fixture.png')
                    """,
                    (source.tenant_id, source.inbox_id, "a" * 64),
                )
                await conn.commit()

            async with get_db_connection(settings, register_pgvector=False) as conn:
                assert (
                    await cleanup_provisional_media(conn, tenant_id=source.tenant_id, limit=1) == 1
                )
                assert (
                    await cleanup_provisional_media(conn, tenant_id=source.tenant_id, limit=100)
                    == 2
                )
                assert (
                    await cleanup_provisional_media(conn, tenant_id=other.tenant_id, limit=100) == 1
                )
                with pytest.raises(RuntimeError, match="approved retention policy"):
                    await cleanup_provisional_media(conn, tenant_id=source.tenant_id, dry_run=False)
                await conn.rollback()

            async with (
                get_db_connection(settings, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT count(*)::int AS n FROM provisional_media_files WHERE tenant_id = %s",
                    (source.tenant_id,),
                )
                assert int((await cur.fetchone())["n"]) == 4
        finally:
            async with (
                get_db_connection(settings, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                for tenant in (source.tenant_id, other.tenant_id):
                    await cur.execute("DELETE FROM media_files WHERE tenant_id = %s", (tenant,))
                    await cur.execute(
                        "DELETE FROM provisional_media_files WHERE tenant_id = %s", (tenant,)
                    )
                await conn.commit()


async def test_committed_media_reference_promotes_provisional_object() -> None:
    settings = get_settings()
    async with operation_source(settings) as source:
        try:
            media = stored("synthetic/promoted")
            async with get_db_connection(settings, register_pgvector=False) as conn:
                await register_provisional_media(
                    conn,
                    tenant_id=source.tenant_id,
                    stored=media,
                    lease_seconds=60,
                )
                await conn.commit()
            async with get_db_connection(settings, register_pgvector=False) as conn:
                await save_media_record(
                    conn,
                    tenant_id=source.tenant_id,
                    inbox_message_id=source.inbox_id,
                    stored=media,
                )
                await conn.commit()
            async with (
                get_db_connection(settings, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "SELECT count(*)::int AS n FROM provisional_media_files "
                    "WHERE tenant_id = %s AND storage_key = %s",
                    (source.tenant_id, media.storage_key),
                )
                assert int((await cur.fetchone())["n"]) == 0
        finally:
            async with (
                get_db_connection(settings, register_pgvector=False) as conn,
                conn.cursor() as cur,
            ):
                await cur.execute(
                    "DELETE FROM media_files WHERE tenant_id = %s", (source.tenant_id,)
                )
                await cur.execute(
                    "DELETE FROM provisional_media_files WHERE tenant_id = %s", (source.tenant_id,)
                )
                await conn.commit()
