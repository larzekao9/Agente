import asyncio
from typing import Any

import httpx
import pytest

from nova.arm.client import ArmOrderSystem, ArmUnavailableError
from nova.execution.scoped_arm import METHOD_TOOLS, ScopedOrderSystem, ToolNotAllowedError
from nova.infra.models_gateway import ChatResponse, ModelUnavailableError
from nova.ops.token_meter import TokenMeter
from nova.ops.turn_stats import step, time_left, track_turn


class SlowGateway:
    def __init__(self, delay: float) -> None:
        self.delay = delay

    async def chat(self, messages: list[Any], **kwargs: Any) -> ChatResponse:
        await asyncio.sleep(self.delay)
        return ChatResponse(content="hola", model_used="m", prompt_tokens=5, completion_tokens=2)


async def test_model_is_timed_per_stage() -> None:
    meter = TokenMeter(SlowGateway(0))  # type: ignore[arg-type]
    with track_turn(5) as turn, step("etapa", "redactor"):
        await meter.chat([])
    model = turn.steps[0]
    assert model["tipo"] == "modelo" and model["etapa"] == "redactor" and model["ok"]
    assert model["tokens_entrada"] == 5 and turn.steps[1]["nombre"] == "redactor"


async def test_model_is_cut_when_the_turn_runs_out_of_time() -> None:
    meter = TokenMeter(SlowGateway(5))  # type: ignore[arg-type]
    with track_turn(0.05) as turn:
        with pytest.raises(ModelUnavailableError):
            await meter.chat([])
        assert time_left() == 0
        with pytest.raises(ModelUnavailableError):
            await meter.chat([])
    assert [s["ok"] for s in turn.steps] == [False, False]


async def test_no_limit_outside_a_turn() -> None:
    assert time_left() is None


def test_every_arm_operation_belongs_to_some_list() -> None:
    """Si falla: registrar la operación nueva en METHOD_TOOLS y en tool_registry."""
    public = {
        name
        for name, value in vars(ArmOrderSystem).items()
        if callable(value) and not name.startswith("_")
    }
    assert public - set(METHOD_TOOLS) == set()


def test_unregistered_operation_is_blocked() -> None:
    class Arm:
        name = "arm"

        def delete_everything(self) -> None:
            raise AssertionError("no debió llamarse")

    scoped = ScopedOrderSystem(Arm(), "atencion")
    assert scoped.name == "arm"
    with pytest.raises(ToolNotAllowedError):
        scoped.delete_everything()


async def test_out_of_time_skips_reads_but_never_writes() -> None:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        arm = ArmOrderSystem(base_url="http://arm.test", api_key="k", http_client=http)
        with track_turn(0.001) as turn:
            await asyncio.sleep(0.01)
            with pytest.raises(ArmUnavailableError):
                await arm.search_catalog(tenant_id="t", query="candado")
            assert seen == []
            with pytest.raises(ArmUnavailableError):
                await arm.request_human(
                    tenant_id="t", resource_id="r", resumen="ayuda", kapso_message_id="m1"
                )
    assert seen == ["pedirPersona"]
    assert [s["ok"] for s in turn.steps] == [False, False]


def test_each_finished_step_is_reported_live() -> None:
    seen: list[str] = []
    report = track_turn(on_step=lambda entry: seen.append(entry["nombre"]))
    with report as turn, step("etapa", "supervisor"):
        pass
    assert seen == ["supervisor"] == [s["nombre"] for s in turn.steps]
