"""Caché de consultas al ARM, entre los especialistas y el ARM.

Los especialistas piden lo mismo que antes. Si la respuesta está vigente sale de aquí; si no,
del ARM, y queda guardada con su vector. Lo que cambia a cada momento o mueve dinero
(cotizar, pedidos, pagos, cuentas y QR) va siempre directo al ARM.
"""

import json
import re
from typing import Any, Literal

import structlog

from nova.arm.client import ArmOrderSystem, _norm_cache_query
from nova.arm.schemas import Hallazgo, Producto, SalidaInformacionNegocio
from nova.config import Settings, get_settings
from nova.context.vectors import to_vector
from nova.infra.db import get_db_connection
from nova.infra.models_gateway import get_model_gateway

logger = structlog.get_logger(__name__)

# Dos preguntas solo comparten respuesta si son casi idénticas y con los mismos números:
# «bisagra de 3» y «de 4» se parecen 0,85 entre sí.
SAME_QUESTION = 0.93
_NUMBERS_RE = re.compile(r"\d+")


def cache_key(question: str) -> str:
    """La misma pregunta con otros signos, mayúsculas o tildes es la misma clave."""
    return " ".join(re.sub(r"[^\w\s]", " ", _norm_cache_query(question)).split())


class CachedArmOrderSystem(ArmOrderSystem):
    """Mismo cliente del ARM, con memoria para lo que más se pide."""

    def __init__(self, *, settings: Settings | None = None, **kwargs: Any) -> None:
        super().__init__(settings=settings, **kwargs)
        self._settings = settings or get_settings()

    async def _read(self, tenant_id: str, operation: str, key: str) -> Any:
        try:
            async with get_db_connection(self._settings, register_pgvector=False) as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        UPDATE arm_cache SET hits = hits + 1
                        WHERE tenant_id = %s AND operation = %s AND cache_key = %s
                          AND expires_at > NOW()
                        RETURNING payload
                        """,
                        (tenant_id, operation, key),
                    )
                    row = await cur.fetchone()
                await conn.commit()
            return row["payload"] if row else None
        except Exception as exc:  # sin caché se pregunta al ARM
            logger.warning("arm_cache_read_failed", error=str(exc))
            return None

    async def _read_similar(self, tenant_id: str, operation: str, question: str) -> Any:
        if not self._settings.memoria_vectorial:
            return None
        try:
            vector = to_vector(await get_model_gateway(self._settings).embed(question))
            async with get_db_connection(self._settings, register_pgvector=False) as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        SELECT cache_key, question, payload,
                               1 - (embedding <=> %s::vector) AS similarity
                        FROM arm_cache
                        WHERE tenant_id = %s AND operation = %s AND expires_at > NOW()
                          AND embedding IS NOT NULL
                        ORDER BY embedding <=> %s::vector
                        LIMIT 1
                        """,
                        (vector, tenant_id, operation, vector),
                    )
                    row = await cur.fetchone()
                    if not row or float(str(row["similarity"])) < SAME_QUESTION:
                        return None
                    if _NUMBERS_RE.findall(str(row["question"])) != _NUMBERS_RE.findall(question):
                        return None
                    await cur.execute(
                        "UPDATE arm_cache SET hits = hits + 1 "
                        "WHERE tenant_id = %s AND operation = %s AND cache_key = %s",
                        (tenant_id, operation, row["cache_key"]),
                    )
                await conn.commit()
            return row["payload"]
        except Exception as exc:
            logger.warning("arm_cache_search_failed", error=str(exc))
            return None

    async def _store(
        self,
        tenant_id: str,
        operation: str,
        key: str,
        question: str,
        payload: Any,
        ttl: float,
    ) -> None:
        if ttl <= 0:
            return
        vector = None
        if self._settings.memoria_vectorial:
            try:
                vector = to_vector(await get_model_gateway(self._settings).embed(question))
            except Exception as exc:  # sin vector igual sirve para la pregunta exacta
                logger.warning("arm_cache_embed_failed", error=str(exc))
                vector = None
        try:
            async with get_db_connection(self._settings, register_pgvector=False) as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO arm_cache (
                            tenant_id, operation, cache_key, question, payload,
                            embedding, expires_at
                        ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::vector,
                                  NOW() + make_interval(secs => %s))
                        ON CONFLICT (tenant_id, operation, cache_key) DO UPDATE SET
                            question = EXCLUDED.question, payload = EXCLUDED.payload,
                            embedding = EXCLUDED.embedding, stored_at = NOW(),
                            expires_at = EXCLUDED.expires_at
                        """,
                        (tenant_id, operation, key, question, json.dumps(payload), vector, ttl),
                    )
                await conn.commit()
        except Exception as exc:
            logger.warning("arm_cache_write_failed", error=str(exc))

    async def search_catalog(self, *, tenant_id: str, query: str | None = None) -> list[Producto]:
        key = cache_key(query or "") or "*"
        cached = await self._read(tenant_id, "catalogo", key)
        if cached is not None:
            return [Producto.model_validate(p) for p in cached]
        products = await super().search_catalog(tenant_id=tenant_id, query=query)
        if products:
            await self._store(
                tenant_id,
                "catalogo",
                key,
                query or "catálogo completo",
                [p.model_dump(mode="json") for p in products],
                self._settings.arm_cache_catalog_seconds,
            )
        return products

    async def search_policies(self, *, tenant_id: str, query: str, k: int = 3) -> list[Hallazgo]:
        norm = cache_key(query)
        cached = await self._read(tenant_id, "politicas", f"{norm}|{k}")
        if cached is None and norm:
            cached = await self._read_similar(tenant_id, "politicas", query)
        if cached is not None:
            return [Hallazgo.model_validate(h) for h in cached][:k]
        found = await super().search_policies(tenant_id=tenant_id, query=query, k=k)
        if found:
            await self._store(
                tenant_id,
                "politicas",
                f"{norm}|{k}",
                query,
                [h.model_dump(mode="json") for h in found],
                self._settings.arm_cache_info_seconds,
            )
        return found

    async def get_public_info(self, *, tenant_id: str) -> SalidaInformacionNegocio:
        """Horario, dirección y rubro. Sin cuentas ni QR: esos se piden con `get_business_info`."""
        cached = await self._read(tenant_id, "negocio", "*")
        if cached is not None:
            return SalidaInformacionNegocio.model_validate(cached)
        info = await super().get_business_info(tenant_id=tenant_id)
        public = info.model_copy(update={"metodosPago": [], "qr": None})
        await self._store(
            tenant_id,
            "negocio",
            "*",
            "horario, ubicación y datos del negocio",
            public.model_dump(mode="json"),
            self._settings.arm_cache_info_seconds,
        )
        return public

    async def _forget(self, tenant_id: str, operation: str) -> None:
        await forget_tenant_cache(tenant_id, operation=operation, settings=self._settings)

    async def create_order(self, **kwargs: Any) -> Any:
        try:
            return await super().create_order(**kwargs)
        finally:  # el stock pudo cambiar
            await self._forget(kwargs["tenant_id"], "catalogo")

    async def modify_order(self, **kwargs: Any) -> Any:
        try:
            return await super().modify_order(**kwargs)
        finally:  # reserva o libera stock
            await self._forget(kwargs["tenant_id"], "catalogo")

    async def cancel_order(self, **kwargs: Any) -> Any:
        try:
            return await super().cancel_order(**kwargs)
        finally:
            await self._forget(kwargs["tenant_id"], "catalogo")


async def forget_tenant_cache(
    tenant_id: str,
    *,
    operation: Literal["catalogo"] | str | None = None,
    settings: Any = None,
) -> None:
    """Borra lo guardado de un negocio; se vuelve a llenar con la siguiente pregunta."""
    try:
        async with get_db_connection(settings, register_pgvector=False) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM arm_cache WHERE tenant_id = %s "
                    "AND (%s::text IS NULL OR operation = %s)",
                    (tenant_id, operation, operation),
                )
            await conn.commit()
    except Exception as exc:
        logger.warning("arm_cache_forget_failed", error=str(exc))
