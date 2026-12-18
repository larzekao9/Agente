"""Explicitly configured recovery service; no implicit tenant or adapter discovery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress

import structlog

logger = structlog.get_logger(__name__)


async def recovery_loop(
    batches: Sequence[Callable[[], Awaitable[int]]],
    stop: asyncio.Event,
    *,
    interval_seconds: float = 10,
) -> None:
    """Run registered batches serially until the owning application stops the service."""
    if interval_seconds <= 0:
        raise ValueError("Recovery interval must be positive")
    while not stop.is_set():
        for batch in batches:
            if stop.is_set():
                return
            try:
                await batch()
            except Exception as exc:
                logger.warning("operation_recovery_batch_failed", error_type=type(exc).__name__)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
