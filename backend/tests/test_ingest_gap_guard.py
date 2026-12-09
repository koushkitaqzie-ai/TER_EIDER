"""Gap guard + per-timeframe depth target (Issue #33 findings).

Kraken clamps `since` to the last `max_candles_per_request` candles, so
a deep request can come back as the recent window. The guard must fail
those loudly (no silent cursor jumps) while still accepting a newly
listed pair whose whole history is shorter than one window.
"""

from datetime import UTC, datetime, timedelta

from app.services.ingest import response_clamped
from app.services.marketdata_bootstrap import target_backfill_bars

NOW = datetime(2026, 12, 9, tzinfo=UTC)
HOUR = timedelta(hours=1)


def test_target_backfill_bars_capped_by_window() -> None:
    # kraken window = 720 candles: 1h gets its 30-day window, 1d gets
    # ~2 years (730) capped just below the window (715).
    assert target_backfill_bars("kraken", "1h") == 715
    assert target_backfill_bars("kraken", "1d") == 715
    # unknown timeframe -> no target
    assert target_backfill_bars("kraken", "2w") == 0


def test_clamped_full_window_response_trips_guard() -> None:
    # The Issue #33 signature: requested 2y back, got a full 721-row
    # window starting at now-30d.
    cursor = NOW - timedelta(days=730)
    first = NOW - timedelta(days=30)
    assert response_clamped(721, 720, first, cursor, 3600) is True


def test_short_response_is_a_new_listing_not_a_clamp() -> None:
    # Pair listed 10 days ago: full history is only 240 bars, so the
    # response legitimately starts after the requested cursor.
    cursor = NOW - timedelta(days=30)
    first = NOW - timedelta(days=10)
    assert response_clamped(240, 720, first, cursor, 3600) is False


def test_aligned_response_never_trips() -> None:
    cursor = NOW - timedelta(hours=715)
    first = cursor + HOUR  # normal pagination alignment
    assert response_clamped(715, 720, first, cursor, 3600) is False
    # no cursor (tail jobs) or empty response -> no opinion
    assert response_clamped(721, 720, first, None, 3600) is False
    assert response_clamped(721, 720, None, cursor, 3600) is False


def test_guard_boundary_half_window() -> None:
    cursor = NOW - timedelta(days=730)
    # skipped exactly half the window -> not a clamp (tolerance margin)
    first = cursor + timedelta(seconds=3600 * 360)
    assert response_clamped(720, 720, first, cursor, 3600) is False
    # just past half -> clamp
    first = cursor + timedelta(seconds=3600 * 361)
    assert response_clamped(720, 720, first, cursor, 3600) is True
