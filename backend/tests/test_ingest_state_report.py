"""Verdict rendering for the ingest-state diagnostics report (read-only)."""

from datetime import UTC, datetime, timedelta

from scripts.report_ingest_state import _depth_verdict, render

NOW = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)
TWO_YEARS_AGO = NOW - timedelta(hours=365 * 2 * 24)


def _dataset(symbol: str, candles: int, expected: int = 17520) -> dict:
    return {
        "id": f"ds-{symbol}",
        "symbol": symbol,
        "exchange": "kraken",
        "timeframe": "1h",
        "row_count": candles,
        "candle_count": candles,
        "first_ts": NOW - timedelta(hours=candles) if candles else None,
        "last_ts": NOW if candles else None,
        "expected": expected,
        "verdict": _depth_verdict(candles, expected),
    }


def test_depth_verdict_buckets() -> None:
    assert _depth_verdict(0, 17520) == "EMPTY"
    assert _depth_verdict(741, 17520) == "SHALLOW"
    assert _depth_verdict(12000, 17520) == "HALF"
    assert _depth_verdict(17520, 17520) == "OK"


def test_verdict_never_enqueued_when_no_deep_job() -> None:
    out = render([_dataset("BTC/USDT", 741)], [])
    assert "**NEVER_ENQUEUED**" in out
    assert "BTC/USDT" in out


def test_verdict_failing_deep_backfill() -> None:
    jobs = [
        {
            "dataset_id": "ds-BTC/USDT",
            "kind": "backfill",
            "status": "failed",
            "attempts": 7,
            "priority": 10,
            "range_start": TWO_YEARS_AGO,
            "cursor_ts": TWO_YEARS_AGO,
            "batches_done": 0,
            "candles_written": 0,
            "last_error": "kraken 520",
            "claimed_at": None,
            "created_at": NOW - timedelta(days=1),
            "is_deep": True,
        }
    ]
    out = render([_dataset("BTC/USDT", 741)], jobs)
    assert "**FAILING (kraken 520)**" in out


def test_verdict_completed_shallow_and_ok_dataset() -> None:
    jobs = [
        {
            "dataset_id": "ds-BTC/USDT",
            "kind": "backfill",
            "status": "completed",
            "attempts": 1,
            "priority": 10,
            "range_start": TWO_YEARS_AGO,
            "cursor_ts": NOW - timedelta(days=30),
            "batches_done": 1,
            "candles_written": 741,
            "last_error": None,
            "claimed_at": NOW - timedelta(hours=20),
            "created_at": NOW - timedelta(days=1),
            "is_deep": True,
        }
    ]
    out = render([_dataset("BTC/USDT", 741)], jobs)
    assert "**COMPLETED_SHALLOW**" in out
    # full-depth dataset reports OK regardless of jobs
    out_ok = render([_dataset("ETH/USDT", 17520)], jobs)
    assert "ETH/USDT: OK (17520 bars)." in out_ok
