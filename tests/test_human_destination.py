"""Destino humano (Agente #10): lo que Nova dice coincide con lo que de verdad pasó."""

from __future__ import annotations

from typing import Any

import pytest

from nova.arm.client import ArmApiError, ArmUnavailableError
from nova.arm.human import ArmHumanDestination
from nova.infra.models_gateway import ChatMessage, ChatResponse
from nova.orchestration.graph import build_nova_graph, run_agent_turn
from nova.security.human_destination import (
    HumanDestinationUnavailable,
    human_unavailable_reply,
    notify_human,
)
from tests.fake_human import FakeHumanDestination


class _Gw:
    async def chat(self, messages: list[ChatMessage], **_: Any) -> ChatResponse:
        return ChatResponse(content="{", model_used="stub", used_fallback=False)


async def _turn(graph: Any, text: str, *, resource_id: str | None = "wa:+59170000123") -> Any:
    return await run_agent_turn(
        graph,
        tenant_id="default",
        conversation_id="hd",
        customer_id="u1",
        resource_id=resource_id or "",
        message_id="wamid.hd.1",
        user_input=text,
    )


async def test_delivered_destination_announces_the_person() -> None:
    human = FakeHumanDestination()
    res = await _turn(
        build_nova_graph(
            gateway=_Gw(),  # type: ignore[arg-type]
            human=human,
        ),
        "quiero hablar con una persona",
    )
    assert res["handoff_requested"] is True
    assert res["human_request_status"] == "delivered"
    assert "te paso con una persona" in res["reply_text"].lower()
    assert human.calls[0]["message_id"] == "wamid.hd.1"


async def test_failed_destination_does_not_silence_and_keeps_the_request() -> None:
    human = FakeHumanDestination(fail=True)
    res = await _turn(
        build_nova_graph(
            gateway=_Gw(),  # type: ignore[arg-type]
            human=human,
        ),
        "quiero hablar con una persona",
    )
    assert res["handoff_requested"] is False
    assert res["human_request_status"] == "failed"
    assert res["pending_human_request"]["message_id"] == "wamid.hd.1"
    assert "no respondió" in res["reply_text"].lower()


async def test_without_identity_nothing_is_promised() -> None:
    human = FakeHumanDestination()
    graph = build_nova_graph(
        gateway=_Gw(),  # type: ignore[arg-type]
        human=human,
    )
    res = await _turn(graph, "quiero hablar con una persona", resource_id=None)
    assert res["handoff_requested"] is False
    assert res["human_request_status"] == "not_configured"
    assert human.calls == []


@pytest.mark.parametrize(
    "text",
    ["¿hasta qué hora puedo hablar con un asesor?", "¿tienen atención humana los domingos?"],
)
async def test_a_question_about_attention_never_creates_a_request(text: str) -> None:
    human = FakeHumanDestination()
    res = await _turn(
        build_nova_graph(
            gateway=_Gw(),  # type: ignore[arg-type]
            human=human,
        ),
        text,
    )
    assert res["route"] != "handoff"
    assert res["handoff_requested"] is False
    assert human.calls == []


def test_unavailable_reply_offers_the_contact_only_when_configured() -> None:
    assert "70000000" in human_unavailable_reply("70000000")
    plain = human_unavailable_reply()
    assert "comunicarte" not in plain and "no tengo cómo pasarte" in plain


class _Arm:
    def __init__(self, exc: Exception | None) -> None:
        self.exc = exc

    async def request_human(self, **kwargs: Any) -> None:
        if self.exc:
            raise self.exc


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (None, "delivered"),
        (ArmUnavailableError("caído"), "failed"),
        (ArmApiError(status_code=500, codigo="x", message="x"), "failed"),
    ],
)
async def test_arm_adapter_reports_what_happened(exc: Exception | None, expected: str) -> None:
    status = await notify_human(
        ArmHumanDestination(_Arm(exc)),  # type: ignore[arg-type]
        tenant_id="t",
        resource_id="wa:+591",
        summary="s",
        message_id="m",
    )
    assert status == expected


async def test_unexpected_errors_are_not_swallowed() -> None:
    class Broken:
        async def request(self, **_: Any) -> None:
            raise ValueError("bug")

    with pytest.raises(ValueError):
        await notify_human(Broken(), tenant_id="t", resource_id="r", summary="s", message_id="m")
    assert issubclass(HumanDestinationUnavailable, RuntimeError)
