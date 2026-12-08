from datetime import UTC, datetime

from app.services.ingest import next_bar_due


def test_next_bar_due_is_after_boundary() -> None:
    now = datetime(
        2026,
        1,
        1,
        12,
        34,
        10,
        tzinfo=UTC,
    )
    due = next_bar_due("1m", now)
    assert due == datetime(
        2026,
        1,
        1,
        12,
        35,
        5,
        tzinfo=UTC,
    )
