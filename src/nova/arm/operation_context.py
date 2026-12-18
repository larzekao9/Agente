"""Trusted ARM write context from the channel runtime, never from graph/model state."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from nova.operations.authorization import ActionSource


@dataclass(frozen=True, slots=True)
class ArmWriteContext:
    source: ActionSource
    resource_id: str | None
    message_id: str
    confirmed_purchase: bool = False
    confirmed_cancellation: bool = False
    failure_handoff: bool = False


_current: ContextVar[ArmWriteContext | None] = ContextVar("arm_write_context", default=None)


@contextmanager
def bind_arm_write_context(context: ArmWriteContext) -> Iterator[None]:
    token = _current.set(context)
    try:
        yield
    finally:
        _current.reset(token)


def current_arm_write_context() -> ArmWriteContext | None:
    return _current.get()
