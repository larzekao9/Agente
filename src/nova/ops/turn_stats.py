"""Cuánto tarda cada parte de un turno y cuánto tiempo le queda.

Al agotarse el tiempo solo se cortan el modelo y las consultas, que tienen respuesta de
respaldo. Una escritura en el ARM nunca se corta: quedaría hecha sin que el agente lo sepa.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass
class TurnRecorder:
    deadline: float | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    on_step: Callable[[dict[str, Any]], None] | None = None


_turn: ContextVar[TurnRecorder | None] = ContextVar("nova_turn", default=None)
_stage: ContextVar[str] = ContextVar("nova_stage", default="")


@contextmanager
def track_turn(
    timeout_seconds: float = 0, on_step: Callable[[dict[str, Any]], None] | None = None
) -> Iterator[TurnRecorder]:
    """Mide el turno; con `timeout_seconds` > 0 además le pone un plazo."""
    deadline = time.monotonic() + timeout_seconds if timeout_seconds > 0 else None
    recorder = TurnRecorder(deadline=deadline, on_step=on_step)
    token = _turn.set(recorder)
    try:
        yield recorder
    finally:
        _turn.reset(token)


def time_left() -> float | None:
    """Segundos que le quedan al turno; None si no tiene plazo."""
    recorder = _turn.get()
    if recorder is None or recorder.deadline is None:
        return None
    return max(0.0, recorder.deadline - time.monotonic())


@contextmanager
def step(kind: str, name: str = "") -> Iterator[dict[str, Any]]:
    """Registra la duración y el resultado de un paso. Sin datos del cliente."""
    entry: dict[str, Any] = {"tipo": kind, "nombre": name or _stage.get(), "ok": True}
    if kind != "etapa" and _stage.get():
        entry["etapa"] = _stage.get()
    stage_token = _stage.set(name) if kind == "etapa" else None
    started = time.perf_counter()
    try:
        yield entry
    except BaseException as exc:
        entry["ok"] = False
        entry["error"] = type(exc).__name__
        raise
    finally:
        entry["ms"] = int((time.perf_counter() - started) * 1000)
        if stage_token is not None:
            _stage.reset(stage_token)
        if (recorder := _turn.get()) is not None:
            recorder.steps.append(entry)
            if recorder.on_step is not None:
                recorder.on_step(entry)
