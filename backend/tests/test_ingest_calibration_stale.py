"""Dual-scheme calibration checksums must not flip rows stale.

refresh_dataset_stats marks a StrategyCalibration stale when the
HISTORICAL bars up to calibrated_through change. It compared against
`_digest_rows` only, while scripts/refresh_calibrations.py stores a
params-aware digest (so ultra and short mean_reversion variants coexist
under the unique key) - so every fresh row was flagged stale on the next
tail write (~1 min later) and the scorer rejected with
stale_calibration. ingest must accept both schemes, and only a genuine
rewrite may make a row stale.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services.ingest import _calibration_checksum_matches, _digest_rows
from scripts.refresh_calibrations import _checksum

PARAMS = {"period": "20", "enter_z": "-1.75"}
DATASET_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
BASE = datetime(2026, 12, 1, tzinfo=UTC)


def _rows(count: int = 48) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            ts=BASE + timedelta(hours=i),
            open=Decimal(100 + i),
            high=Decimal(101 + i),
            low=Decimal(99 + i),
            close=Decimal(100 + i),
            volume=Decimal(1000),
        )
        for i in range(count)
    ]


def _cal(checksum: str) -> SimpleNamespace:
    return SimpleNamespace(
        dataset_id=DATASET_ID,
        params=dict(PARAMS),
        data_checksum=checksum,
        calibrated_through=BASE + timedelta(hours=47),
    )


def test_research_scheme_is_accepted() -> None:
    rows = _rows()
    assert _calibration_checksum_matches(_cal(_digest_rows(rows)), rows) is True


def test_params_aware_scheme_is_accepted() -> None:
    rows = _rows()
    checksum = _checksum(DATASET_ID, rows, PARAMS)
    assert _calibration_checksum_matches(_cal(checksum), rows) is True


def test_params_aware_scheme_rejects_other_params() -> None:
    rows = _rows()
    checksum = _checksum(DATASET_ID, rows, {"period": "25"})
    cal = _cal(checksum)
    cal.params = dict(PARAMS)
    assert _calibration_checksum_matches(cal, rows) is False


def test_rewritten_history_goes_stale() -> None:
    rows = _rows()
    checksum = _checksum(DATASET_ID, rows, PARAMS)
    rewritten = _rows()
    rewritten[10].close = Decimal(999)  # historical bar edited
    assert _calibration_checksum_matches(_cal(checksum), rewritten) is False


def test_appended_bar_after_calibration_stays_fresh() -> None:
    rows = _rows()
    checksum = _checksum(DATASET_ID, rows, PARAMS)
    grown = [
        *_rows(),
        SimpleNamespace(
            ts=BASE + timedelta(hours=48),
            open=Decimal(148),
            high=Decimal(149),
            low=Decimal(147),
            close=Decimal(148),
            volume=Decimal(1000),
        ),
    ]
    # refresh stats compares only bars up to calibrated_through.
    prefix = [row for row in grown if row.ts <= BASE + timedelta(hours=47)]
    assert _calibration_checksum_matches(_cal(checksum), prefix) is True
