"""Verification tests for the Module 2 load-test runner and docs/load_test_report.md."""

from pathlib import Path
from types import SimpleNamespace

import tests.load_test as load_test_mod

REPORT_PATH = Path(__file__).resolve().parents[1] / "docs" / "load_test_report.md"


def test_load_test_runner_levels_and_report_formatting():
    assert load_test_mod.LEVELS == [
        (10, 300),
        (40, 600),
        (80, 800),
        (160, 1000),
    ]

    sample_rows = [
        {
            "concurrency": 10,
            "requests": 300,
            "rps": 143.4,
            "p50_ms": 47.1,
            "p95_ms": 196.8,
            "q_depth_peak": 12,
            "q_depth_end": 0,
            "db_conns_busy": 5,
            "db_conns_total": 11,
            "lock_waits_peak": 0,
            "lock_wait_samples": 0,
            "rate_limits_dead_tup": 54,
            "clicks_dead_tup": 0,
            "ok_302": 300,
            "rl_429": 0,
            "failures": 0,
        },
        {
            "concurrency": 40,
            "requests": 600,
            "rps": 76.8,
            "p50_ms": 395.9,
            "p95_ms": 1348.3,
            "q_depth_peak": 140,
            "q_depth_end": 4,
            "db_conns_busy": 15,
            "db_conns_total": 30,
            "lock_waits_peak": 7,
            "lock_wait_samples": 7,
            "rate_limits_dead_tup": 88,
            "clicks_dead_tup": 0,
            "ok_302": 600,
            "rl_429": 0,
            "failures": 0,
        },
        {
            "concurrency": 80,
            "requests": 800,
            "rps": 75.3,
            "p50_ms": 803.7,
            "p95_ms": 2878.6,
            "q_depth_peak": 310,
            "q_depth_end": 18,
            "db_conns_busy": 19,
            "db_conns_total": 30,
            "lock_waits_peak": 4,
            "lock_wait_samples": 4,
            "rate_limits_dead_tup": 65,
            "clicks_dead_tup": 0,
            "ok_302": 800,
            "rl_429": 0,
            "failures": 0,
        },
        {
            "concurrency": 160,
            "requests": 1000,
            "rps": 70.6,
            "p50_ms": 1675.0,
            "p95_ms": 5940.6,
            "q_depth_peak": 640,
            "q_depth_end": 35,
            "db_conns_busy": 35,
            "db_conns_total": 51,
            "lock_waits_peak": 8,
            "lock_wait_samples": 10,
            "rate_limits_dead_tup": 23,
            "clicks_dead_tup": 0,
            "ok_302": 1000,
            "rl_429": 0,
            "failures": 0,
        },
    ]

    md = load_test_mod.format_report("Verification Run", sample_rows)
    for expected in (
        "10 / 300",
        "40 / 600",
        "80 / 800",
        "160 / 1000",
        "p50 (ms)",
        "p95 (ms)",
        "RPS",
        "DB Conns (busy / total)",
        "Row Lock Waits (peak / samples)",
        "`rate_limits` Dead Tuples",
        "**Breaking / saturation point:** concurrency=40",
    ):
        assert expected in md


def test_sample_click_queue_depth_helper():
    assert load_test_mod._sample_click_queue_depth(None) is None
    fake_ch = SimpleNamespace(
        queue_declare=lambda **_kw: SimpleNamespace(method=SimpleNamespace(message_count=42))
    )
    assert load_test_mod._sample_click_queue_depth(fake_ch) == 42


def test_submitted_load_test_report_has_all_required_metrics():
    text = REPORT_PATH.read_text(encoding="utf-8")
    for level in ("10 / 300", "40 / 600", "80 / 800", "160 / 1000"):
        assert level in text
    for col in (
        "RPS",
        "p50 (ms)",
        "p95 (ms)",
        "DB Conns (busy / total)",
        "Row Lock Waits (peak / samples)",
        "`rate_limits` Dead Tuples",
        "Breaking / saturation point:",
    ):
        assert col in text
    assert "Run 2: Postgres rate_limits Table" in text
    assert "Run 5c: Final Stability Check" in text
