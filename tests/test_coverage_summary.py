from __future__ import annotations as _annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("covered_lines", "combined_percent", "expected_code"),
    [(96, 98.0, 1), (98, 96.0, 0)],
)
def test_coverage_gate_uses_line_counts_independently_of_branches(
    tmp_path: Path, covered_lines: int, combined_percent: float, expected_code: int
) -> None:
    report = tmp_path / "coverage.json"
    report.write_text(
        json.dumps(
            {
                "totals": {
                    "covered_lines": covered_lines,
                    "num_statements": 100,
                    "percent_covered": combined_percent,
                    "covered_branches": 100,
                    "num_branches": 100,
                    "missing_branches": 0,
                }
            }
        ),
        encoding="utf-8",
    )
    script = Path(__file__).resolve().parents[1] / "scripts/save_coverage_summary.py"
    result = subprocess.run(
        [sys.executable, str(script), "--input", str(report), "--check-only"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected_code, result.stderr
    if expected_code:
        assert "line coverage 96.00%" in result.stderr
