"""Pruebas unitarias de Fase 2: modos de degradación sin cerebro."""

from nova.config import Settings
from nova.ops.degradation import DegradationMode, parse_degradation_mode
from nova.orchestration.sin_cerebro import responder_sin_cerebro


def test_parse_degradation_mode_defaults_to_normal() -> None:
    assert parse_degradation_mode(None) == DegradationMode.NORMAL
    assert parse_degradation_mode("desconocido") == DegradationMode.NORMAL
    assert parse_degradation_mode("READ_ONLY") == DegradationMode.READ_ONLY
    assert parse_degradation_mode("off") == DegradationMode.OFF


def test_degradation_modes_sin_cerebro() -> None:
    settings = Settings(agent_mode="herramientas", model_provider="anthropic")

    res_off = responder_sin_cerebro(DegradationMode.OFF, settings)
    assert res_off["model_used"] == "degraded:off"
    assert res_off["handoff_requested"] is False

    res_human = responder_sin_cerebro(DegradationMode.HUMAN_ONLY, settings)
    assert res_human["model_used"] == "degraded:human_only"
    assert res_human["handoff_requested"] is True

    res_no_llm = responder_sin_cerebro(DegradationMode.NO_LLM, settings)
    assert res_no_llm["model_used"] == "degraded:no_llm"
    assert res_no_llm["handoff_requested"] is True
    assert "opciones rápidas" not in res_no_llm["reply_text"]
