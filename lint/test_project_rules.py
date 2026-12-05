"""Fixture tests proving every Trust Pyramid AST rule (TP001-TP008) fires accurately."""

from __future__ import annotations

from pathlib import Path

from lint.project_rules import apply_ratchet, check_paths

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_violations_fixture_reports_exact_codes_and_lines() -> None:
    violations_file = FIXTURES / "violations.py"
    # Evaluate under a gateway-like virtual path so all 8 rules apply
    found = check_paths(
        [violations_file],
        ROOT,
        as_rel={violations_file: "engram/backend/app/gateway/sample_route.py"},
    )
    got = [(v.line, v.code) for v in found]
    assert got == [
        (8, "TP002"),   # import httpx
        (9, "TP003"),   # import redis
        (14, "TP001"),  # os.environ.get(...)
        (18, "TP004"),  # print(msg)
        (22, "TP005"),  # shell=True
        (28, "TP006"),  # except Exception: pass
        (32, "TP006"),  # except Exception: return []
        (37, "TP007"),  # # temporary fix
        (42, "TP008"),  # uvicorn.run(...)
        (42, "TP008"),  # host="0.0.0.0"
    ]


def test_compliant_fixture_reports_zero_violations() -> None:
    compliant_file = FIXTURES / "compliant.py"
    found = check_paths(
        [compliant_file],
        ROOT,
        as_rel={compliant_file: "engram/backend/app/gateway/clean_route.py"},
    )
    assert found == []


def test_ratchet_allows_baseline_and_blocks_increases() -> None:
    violations_file = FIXTURES / "violations.py"
    virtual = "engram/backend/app/gateway/legacy.py"
    found = check_paths([violations_file], ROOT, as_rel={violations_file: virtual})
    # Baseline permits only 1 TP006 in legacy.py, so the 2nd TP006 must fail
    baseline = {
        "TP001": {virtual: 1},
        "TP002": {virtual: 1},
        "TP003": {virtual: 1},
        "TP004": {virtual: 1},
        "TP005": {virtual: 1},
        "TP006": {virtual: 1},
        "TP007": {virtual: 1},
        "TP008": {virtual: 2},
    }
    remaining = apply_ratchet(found, baseline)
    assert [(v.line, v.code) for v in remaining] == [(32, "TP006")]
