"""Verification tests for the Module 4 lab report and queue-depth / drill coverage."""

from pathlib import Path

import tests.load_test as load_test_mod

LAB_REPORT_PATH = Path(__file__).resolve().parents[1] / "docs" / "module4_lab_report.md"


def test_module4_queue_depth_column_in_load_test_report_formatter():
    row = {
        "concurrency": 10,
        "requests": 300,
        "rps": 190.0,
        "p50_ms": 27.5,
        "p95_ms": 171.9,
        "q_depth_peak": 215,
        "q_depth_end": 0,
        "db_conns_busy": 0,
        "db_conns_total": 9,
        "lock_waits_peak": 0,
        "lock_wait_samples": 0,
        "rate_limits_dead_tup": None,
        "clicks_dead_tup": 0,
        "ok_302": 300,
        "rl_429": 0,
        "failures": 0,
    }
    md = load_test_mod.format_report("Module 4 Queue Check", [row])
    assert "`clicks.write` Depth (peak / end)" in md
    assert "215 / 0" in md


def test_module4_lab_report_covers_p95_queue_depth_and_every_failure_drill():
    text = LAB_REPORT_PATH.read_text(encoding="utf-8")
    for required in (
        "171.9 ms",
        "751.0 ms",
        "2100.0 ms",
        "5185.8 ms",
        "clicks.write",
        "reports.build.dlq",
        "links.shared",
        "email.dlq",
        "10 s, 1 min, 10 min",
        "500 digest emails",
        "snip.delay",
        "trash.erase",
        "Idempotency-Key",
        "POST /links",
    ):
        assert required in text
