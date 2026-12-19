"""Exercise privacy-fence downgrade guards only on an explicitly disposable database."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from nova.config import get_settings
from nova.infra.db import get_db_connection
from nova.memory.long_term import forget_customer
from nova.orchestration.checkpoint_stage import stage_write_fence_ready
from nova.orchestration.graph import ensure_checkpoint_schema


def _run_alembic(
    *arguments: str,
    should_succeed: bool,
    expected_error: bytes | None = None,
) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        capture_output=True,
        check=False,
    )
    if (result.returncode == 0) != should_succeed:
        raise RuntimeError(
            f"Alembic command {arguments!r} returned unexpected exit code {result.returncode}"
        )
    if expected_error is not None and expected_error not in result.stdout + result.stderr:
        raise RuntimeError("Alembic downgrade failed for a reason other than the privacy guard")


async def _main() -> None:
    settings = get_settings()
    database_url = urlsplit(settings.database_url)
    database = database_url.path.lstrip("/")
    if not (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and database == "nova_ci"
        and database_url.hostname in {"localhost", "127.0.0.1"}
        and database_url.port == 5432
    ):
        raise RuntimeError(
            "Migration validation is restricted to the disposable GitHub CI database"
        )

    tenant_id = f"migration-audit-{uuid4().hex}"
    async with get_db_connection(settings, register_pgvector=False) as conn, conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO tenants (tenant_id, name) VALUES (%s, %s)", (tenant_id, tenant_id)
        )
        await cur.execute(
            "INSERT INTO customers (tenant_id, business_scoped_user_id) "
            "VALUES (%s, %s) RETURNING id",
            (tenant_id, tenant_id),
        )
        customer_id = int((await cur.fetchone())["id"])
        await conn.commit()

    try:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            await forget_customer(conn, tenant_id=tenant_id, customer_id=customer_id)
            await conn.commit()

        _run_alembic(
            "downgrade",
            "024_stage_fence_hardening",
            should_succeed=False,
            expected_error=b"Customer privacy versions must be retained",
        )
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute(
                "SELECT privacy_version FROM customers WHERE tenant_id = %s AND id = %s",
                (tenant_id, customer_id),
            )
            row = await cur.fetchone()
            if row is None or int(row["privacy_version"]) != 1:
                raise AssertionError("Rejected downgrade did not preserve the privacy fence")

        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("DELETE FROM audit_logs WHERE tenant_id = %s", (tenant_id,))
            await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (tenant_id,))
            await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()

        _run_alembic("downgrade", "020_operation_authorizations", should_succeed=True)
        _run_alembic("upgrade", "head", should_succeed=True)
        _run_alembic("upgrade", "head", should_succeed=True)
        await ensure_checkpoint_schema(settings)
        restart = subprocess.run(
            [
                sys.executable,
                "-c",
                "import asyncio; from nova.config import get_settings; "
                "from nova.orchestration.graph import ensure_checkpoint_schema; "
                "asyncio.run(ensure_checkpoint_schema(get_settings()))",
            ],
            capture_output=True,
            check=False,
        )
        if restart.returncode:
            raise RuntimeError("Checkpoint schema initialization failed after process restart")
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("SELECT version_num FROM alembic_version")
            row = await cur.fetchone()
            if row is None or row["version_num"] != "026_provisional_media":
                raise AssertionError("Migration chain did not return to head")
            if not await stage_write_fence_ready(conn):
                raise AssertionError("LangGraph stage write triggers are not installed")
    finally:
        async with (
            get_db_connection(settings, register_pgvector=False) as conn,
            conn.cursor() as cur,
        ):
            await cur.execute("DELETE FROM audit_logs WHERE tenant_id = %s", (tenant_id,))
            await cur.execute("DELETE FROM customers WHERE tenant_id = %s", (tenant_id,))
            await cur.execute("DELETE FROM tenants WHERE tenant_id = %s", (tenant_id,))
            await conn.commit()


if __name__ == "__main__":
    asyncio.run(_main())
