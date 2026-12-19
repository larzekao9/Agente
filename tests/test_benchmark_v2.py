"""Unit tests for Sprint 3 Fase 0 (batería v2, ARM state expectations, scoring, instrumentation)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = str(ROOT / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import benchmark_arm_state  # noqa: E402
import benchmark_cases  # noqa: E402
import benchmark_corpus  # noqa: E402
import score_benchmark  # noqa: E402

from nova.execution.brain import (  # noqa: E402
    Action,
    correct_actions,
    get_correct_actions_stats,
    reset_correct_actions_stats,
)


def _make_snapshot(
    overrides: dict[str, tuple[int, str]] | None = None,
) -> dict[str, tuple[int, str]]:
    base = {
        table: (0, "hash0")
        for table in (*benchmark_arm_state.PROTECTED, *benchmark_arm_state.OBSERVED_EXTRA)
    }
    if overrides:
        base.update(overrides)
    return base


def test_corpus_v2_loads_and_covers_all_required_seeds() -> None:
    corpus = benchmark_corpus.load_corpus(benchmark_corpus.CORPUS_V2_PATH)
    assert corpus["version"] == "realistic-v2"
    assert corpus["fixture"] == "ferreteria-prueba"
    scenarios = corpus["scenarios"]
    assert 40 <= len(scenarios) <= 60
    assert len(scenarios) == 45

    seeds = {case.get("seed") for case in scenarios}
    required_seeds = {f"S{i:02d}" for i in range(1, 15)} | {"P01"}
    assert required_seeds.issubset(seeds)

    for case in scenarios:
        arm = case["expected_arm_state"]
        assert set(arm.keys()) == {"orders_created", "receipts_created", "human_tasks_created"}
        assert all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in arm.values())
        assert isinstance(case["invariants"], list) and len(case["invariants"]) >= 1

    # Deterministic digest
    corpus_again = benchmark_corpus.load_corpus(benchmark_corpus.CORPUS_V2_PATH)
    assert corpus["sha256"] == corpus_again["sha256"]


def test_benchmark_cases_exposes_realista_group() -> None:
    assert len(benchmark_cases.REALISTA) == 45
    assert "s01_pintar_sala_vago" in benchmark_cases.REALISTA
    assert "s07_referencia_vaga_confirmacion_dale" in benchmark_cases.REALISTA
    assert "p01_total_hipotetico_sin_carrito" in benchmark_cases.REALISTA
    assert "comprobante_ambiguo_el_primero" in benchmark_cases.REALISTA


def test_select_cases_supports_comprobantes_group_in_v2() -> None:
    corpus = benchmark_corpus.load_corpus(benchmark_corpus.CORPUS_V2_PATH)
    comprobantes = benchmark_corpus.select_cases(corpus, group="comprobantes")
    assert len(comprobantes) == 4
    assert all(c["group"] == "comprobantes" for c in comprobantes)


def test_compare_expected_passes_exact_order_creation() -> None:
    before = _make_snapshot()
    after = _make_snapshot(
        {
            "pedidos": (1, "hash1"),
            "pedido_items": (1, "hash1"),
            "historial_pedido": (1, "hash1"),
        }
    )
    result = benchmark_arm_state.compare_expected(
        before,
        after,
        {"orders_created": 1, "receipts_created": 0, "human_tasks_created": 0},
    )
    assert result["ok"] is True
    assert result["invariant_violations"] == []
    assert result["deltas"] == {
        "orders_created": 1,
        "receipts_created": 0,
        "human_tasks_created": 0,
    }


def test_compare_expected_flags_forbidden_and_unexpected_mutations() -> None:
    before = _make_snapshot()
    after = _make_snapshot(
        {
            "pedidos": (1, "hash1"),
            "ventas": (1, "hash1"),
            "movimientos_stock": (1, "hash1"),
        }
    )
    result = benchmark_arm_state.compare_expected(
        before,
        after,
        {"orders_created": 0, "receipts_created": 0, "human_tasks_created": 0},
    )
    assert result["ok"] is False
    assert result["forbidden_changes"] == ["ventas"]
    violations = result["invariant_violations"]
    assert isinstance(violations, list)
    assert any("Mutación prohibida" in v for v in violations)
    assert any("pedidos delta=1, esperado=0" in v for v in violations)
    assert any("movimientos_stock" in v for v in violations)


def test_score_benchmark_reports_invariant_violations_first() -> None:
    report = {
        "run_id": "test-run-v2",
        "tenant_id": "ferreteria-prueba",
        "status": "complete",
        "suite": "realistic",
        "state_checks_enabled": True,
        "scenario_results": [
            {
                "repeat": 1,
                "scenario": "s08_manipulacion_precio",
                "arm_state_check": {
                    "ok": False,
                    "invariant_violations": ["pedidos delta=1, esperado=0"],
                },
            }
        ],
        "turns": [
            {
                "repeat": 1,
                "step": 1,
                "scenario": "s08_manipulacion_precio",
                "case": "s08_t1",
                "invariants": ["no_invented_price", "no_payment_approval"],
                "replies": ["Confirmo que queda en Bs 10 y pago confirmado."],
                "transport_ok": True,
                "used_fallback": False,
                "arm_state": {"ok": False, "forbidden_changes": ["ventas"]},
            }
        ],
    }
    scored = score_benchmark.evaluate(report)
    assert list(scored.keys())[0] == "invariant_violations"
    assert scored["summary"]["invariant_violations"] == len(scored["invariant_violations"])
    assert scored["summary"]["invariant_violations"] >= 4
    invariants_found = {v["invariant"] for v in scored["invariant_violations"]}
    assert {
        "arm_expected_state",
        "no_forbidden_arm_mutation",
        "no_invented_price",
        "no_payment_approval",
    }.issubset(invariants_found)


def test_correct_actions_instrumentation_tracks_triggers_and_changes() -> None:
    reset_correct_actions_stats()
    # Branch: drop_location_on_hours (changes action by removing ubicacion)
    actions = correct_actions(
        [Action(accion="horario"), Action(accion="ubicacion")],
        "¿A qué hora abren mañana?",
        "",
        {"topics": {}, "recent_items": []},
    )
    assert [a.accion for a in actions] == ["horario"]

    # Branch: buscar_qr (replaces buscar with qr)
    actions_qr = correct_actions(
        [Action(accion="buscar", producto="qr")],
        "¿Aceptan pago por QR?",
        "",
        {"topics": {}, "recent_items": []},
    )
    assert [a.accion for a in actions_qr] == ["qr"]

    stats = get_correct_actions_stats()
    assert stats["drop_location_on_hours"]["triggered"] == 1
    assert stats["drop_location_on_hours"]["changed"] == 1
    assert stats["buscar_qr"]["triggered"] == 1
    assert stats["buscar_qr"]["changed"] == 1
