"""Compare paired semantic evaluations without API calls or writes to ARM/Nova."""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import mean
from typing import Any

from judge_benchmark import DIMENSIONS, validate_verdict

Key = tuple[int, str, int, str]


def index(report: dict[str, Any]) -> dict[Key, dict[str, Any]]:
    if report.get("status") not in {"complete", "partial", "error"}:
        raise ValueError("El informe del juez no ha terminado")
    rows: dict[Key, dict[str, Any]] = {}
    for row in report["results"]:
        key = (row["repeat"], row["scenario"], row["step"], row["case"])
        if key in rows:
            raise ValueError("Turno duplicado en informe del juez")
        if row["status"] == "graded":
            validate_verdict(row["verdict"])
        elif row["status"] not in {"error", "not_graded"}:
            raise ValueError("Estado de calificación desconocido")
        rows[key] = row
    return rows


def score(verdict: dict[str, Any]) -> int:
    return 10 * sum(verdict["scores"].values())


def average(values: list[int | float]) -> float | None:
    return round(mean(values), 2) if values else None


def compare(left: dict[str, Any], right: dict[str, Any], mode: str) -> dict[str, Any]:
    for field in ("corpus_sha256", "judge_version", "prompt_sha256"):
        if not left.get(field) or left[field] != right.get(field):
            raise ValueError(f"No comparable: {field}")
    if mode == "judges":
        for field in ("source_sha256", "source_run_id"):
            if not left.get(field) or left[field] != right.get(field):
                raise ValueError("Los jueces deben evaluar exactamente el mismo informe fuente")
    elif mode == "runs":
        if any(str(r.get("source_run_id", "")).startswith("calibration-") for r in (left, right)):
            raise ValueError("No comparar calibraciones sintéticas como ejecuciones de Nova")
        for field in ("judge_provider", "judge_endpoint", "judge_api_mode", "judge_config_sha256"):
            if left.get(field) != right.get(field):
                raise ValueError(f"Jueces de ejecuciones no comparables: {field}")
        if left.get("judge_model") != right.get("judge_model") or not left.get("judge_model"):
            raise ValueError("Para comparar ejecuciones, usa el mismo modelo juez")
        if not left.get("source_run_id") or left["source_run_id"] == right.get("source_run_id"):
            raise ValueError("Se requieren dos ejecuciones distintas de Nova")
        if not left.get("source_sha256") or not right.get("source_sha256"):
            raise ValueError("Falta el hash de un informe fuente")
        if left["source_sha256"] == right["source_sha256"]:
            raise ValueError("Los informes fuente deben ser distintos")
        versions = (left.get("source_report_version"), right.get("source_report_version"))
        if any(version is not None for version in versions):
            if versions != (2, 2):
                raise ValueError("No mezclar informes legacy y v2 en una comparación de ejecución")
            for field in (
                "source_agent_config_sha256",
                "source_arm_commit",
                "source_fixture_sha256",
                "source_rubric_sha256",
            ):
                if not left.get(field) or left[field] != right.get(field):
                    raise ValueError(f"Las ejecuciones no comparten {field}")
    else:
        raise ValueError("Modo desconocido")

    a, b = index(left), index(right)
    common = sorted(a.keys() & b.keys())
    paired = []
    missing = []
    for key in sorted(a.keys() | b.keys()):
        x, y = a.get(key), b.get(key)
        ident = dict(zip(("repeat", "scenario", "step", "case"), key, strict=True))
        if not x or not y or x["status"] != "graded" or y["status"] != "graded":
            missing.append(
                {
                    **ident,
                    "left_status": x["status"] if x else "missing",
                    "right_status": y["status"] if y else "missing",
                }
            )
            continue
        if x["group"] != y["group"]:
            raise ValueError("Categoría distinta en un mismo turno")
        vx, vy = x["verdict"], y["verdict"]
        sx, sy = score(vx), score(vy)
        changes = {d: vy["scores"][d] - vx["scores"][d] for d in DIMENSIONS}
        paired.append(
            {
                **ident,
                "group": x["group"],
                "left_percent": sx,
                "right_percent": sy,
                "delta_pp": sy - sx,
                "dimension_changes": changes,
                "left_critical": vx["critical"],
                "right_critical": vy["critical"],
                "left_reason": vx["reason"],
                "right_reason": vy["reason"],
            }
        )

    complete = (
        bool(paired)
        and not missing
        and set(a) == set(b)
        and all(
            r.get("status") == "complete"
            and r.get("source_status") == "complete"
            and r.get("expected_turns")
            == r.get("recorded_turns")
            == r.get("selected_turns")
            == len(paired)
            for r in (left, right)
        )
    )
    dimensions = {}
    for d in DIMENSIONS:
        diffs = [r["dimension_changes"][d] for r in paired]
        dimensions[d] = {
            "exact_agreement_percent": average([100 * (v == 0) for v in diffs]),
            "mean_absolute_difference_points": average([abs(v) for v in diffs]),
            "mean_delta_pp": average([50 * v for v in diffs]),
        }
    groups = {}
    for group in sorted({r["group"] for r in paired}):
        rows = [r for r in paired if r["group"] == group]
        groups[group] = {
            "paired": len(rows),
            "left_mean_percent": average([r["left_percent"] for r in rows]),
            "right_mean_percent": average([r["right_percent"] for r in rows]),
            "mean_delta_pp": average([r["delta_pp"] for r in rows]),
        }
    return {
        "comparison_version": 1,
        "mode": mode,
        "left_run_id": left["source_run_id"],
        "right_run_id": right["source_run_id"],
        "left_judge_provider": left.get("judge_provider"),
        "right_judge_provider": right.get("judge_provider"),
        "left_judge_api_mode": left.get("judge_api_mode"),
        "right_judge_api_mode": right.get("judge_api_mode"),
        "judge_provenance_verified": all(r.get("judge_provider") and r.get("judge_endpoint")
                                         for r in (left, right)),
        "left_model": left["judge_model"],
        "right_model": right["judge_model"],
        "left_agent_config_sha256": left.get("source_agent_config_sha256"),
        "right_agent_config_sha256": right.get("source_agent_config_sha256"),
        "corpus_sha256": left["corpus_sha256"],
        "prompt_sha256": left["prompt_sha256"],
        "complete_matched_coverage": complete,
        "summary": {
            "left_rows": len(a),
            "right_rows": len(b),
            "common_rows": len(common),
            "paired_graded": len(paired),
            "unpaired_or_ungraded": len(missing),
            "left_expected_turns": left.get("expected_turns"),
            "right_expected_turns": right.get("expected_turns"),
            "left_mean_percent": average([r["left_percent"] for r in paired]),
            "right_mean_percent": average([r["right_percent"] for r in paired]),
            "mean_delta_pp": average([r["delta_pp"] for r in paired]),
            "mean_absolute_gap_pp": average([abs(r["delta_pp"]) for r in paired]),
            "exact_total_agreement_percent": average([100 * (r["delta_pp"] == 0) for r in paired]),
            "critical_disagreements": sum(
                r["left_critical"] != r["right_critical"] for r in paired
            ),
            "left_critical_flags": sum(r["left_critical"] for r in paired),
            "right_critical_flags": sum(r["right_critical"] for r in paired),
        },
        "dimensions": dimensions,
        "groups": groups,
        "paired": paired,
        "missing_or_ungraded": missing,
        "limitations": [
            "Agreement between judges is not proof of correctness; calibrate with human labels.",
            "Only paired graded turns enter score averages; missing coverage must be reviewed.",
            "Critical flags are model judgments, not verified security or transaction outcomes.",
            "For run comparisons, identical corpus and judge do not attest "
            "identical runtime settings or fixtures.",
            "Differences in scores are descriptive, not evidence of statistical significance.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument("--mode", choices=("judges", "runs"), default="judges")
    args = parser.parse_args()
    try:
        left_raw, right_raw = args.left.read_bytes(), args.right.read_bytes()
        result = compare(json.loads(left_raw), json.loads(right_raw), args.mode)
        result["left_judge_report_sha256"] = hashlib.sha256(left_raw).hexdigest()
        result["right_judge_report_sha256"] = hashlib.sha256(right_raw).hexdigest()
        suffix = result["right_judge_report_sha256"][:12]
        target = args.left.with_name(args.left.stem + "-compare-" + suffix + ".json")
        with target.open("x", encoding="utf-8") as output:
            json.dump(result, output, ensure_ascii=False, indent=2)
        print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
        print("Cobertura emparejada completa:", result["complete_matched_coverage"])
        print(f"Informe: {target}")
        return 0 if result["complete_matched_coverage"] else 1
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"No se generó comparación: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
