"""End-to-end tests for CLI --dry-run, prefilter deduplication, and Section 3.1 contract."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.main import _resolve_safe_output_dir, main
from src.models import NewsItem, validate_brief_payload
from src.prefilter import prefilter_and_dedupe


def test_prefilter_drops_noise_and_deduplicates() -> None:
    items = [
        NewsItem(
            symbol="ELEC1",
            headline="สรุปผลการดำเนินงาน (F45) กำไรโต +120% YoY",
            category="F45",
            published_at="2026-12-01T08:15:00+07:00",
            summary_text="กำไรสุทธิ 420 ลบ.",
        ),
        NewsItem(
            symbol="elec1.bk",
            headline="สรุปผลการดำเนินงาน (F45)   กำไรโต +120% YoY",
            category="F45",
            published_at="2026-12-01T08:15:00+07:00",
            summary_text="duplicate",
        ),
        NewsItem(
            symbol="NOISE6",
            headline="แจ้งวันหยุดทำการประจำปี 2570 ของบริษัท",
            category="ข่าวทั่วไป",
            published_at="2026-12-01T08:05:00+07:00",
            summary_text="วันหยุดประจำปี",
        ),
    ]
    filtered = prefilter_and_dedupe(items)
    assert len(filtered) == 1
    assert filtered[0].symbol == "ELEC1"


def test_path_traversal_output_dir_is_blocked() -> None:
    with pytest.raises(ValueError):
        _resolve_safe_output_dir("../../outside")


def test_cli_dry_run_end_to_end_contract(tmp_path: Path) -> None:
    out_dir = tmp_path / "docs"
    rc = main(
        [
            "--session",
            "AM",
            "--date",
            "2026-12-01",
            "--dry-run",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc == 0

    latest_path = out_dir / "latest.json"
    archive_path = out_dir / "briefs" / "2026-12-01_AM.json"
    nojekyll_path = out_dir / ".nojekyll"

    assert latest_path.exists()
    assert archive_path.exists()
    assert nojekyll_path.exists()

    latest_data = json.loads(latest_path.read_text(encoding="utf-8"))
    archive_data = json.loads(archive_path.read_text(encoding="utf-8"))
    assert latest_data == archive_data

    # Strict Section 3.1 JSON Schema validation
    validate_brief_payload(latest_data)

    assert latest_data["brief_id"] == "2026-12-01_AM"
    assert latest_data["session"] == "AM"
    assert len(latest_data["items"]) == 5
    # Noise item NOISE6 must be excluded by prefilter
    symbols = [item["symbol"] for item in latest_data["items"]]
    assert "NOISE6" not in symbols
    # Verify Sell-on-Fact & Red Flag detection in fixture data
    by_sym = {item["symbol"]: item for item in latest_data["items"]}
    assert by_sym["SPEC4"]["sell_on_fact_risk"] == "HIGH"
    assert len(by_sym["SPEC4"]["red_flags"]) >= 1
    assert "ระวังเพิ่มทุน" in by_sym["DILUT5"]["tags"]
    assert by_sym["ELEC1"]["score"] == 5
    assert by_sym["ELEC1"]["key_numbers"]["net_profit_qoq_pct"] == 45.0
