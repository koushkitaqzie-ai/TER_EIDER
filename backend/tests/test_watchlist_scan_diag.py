"""The 5-minute report must diagnose its own data pipeline.

Actions run logs are unreachable from outside, so when a symbol cannot be
scanned the compact report carries a breadcrumb (owner / instrument / sync
job) that names the broken link.
"""

from app.bot import reporter
from tests import factories


async def test_scan_watchlist_attaches_pipeline_breadcrumb(db) -> None:
    await factories.user(db)
    await db.commit()

    rows, has_signal = await reporter.scan_watchlist(db)

    assert has_signal is False
    assert rows  # the default watchlist was seeded inside the scan
    btc = next(r for r in rows if r.symbol == "BTC/USDT")
    assert btc.pipeline_note is not None
    assert "owner=1" in btc.pipeline_note
    assert "inst=0" in btc.pipeline_note  # no exchange instruments synced yet
    assert "sync=none" in btc.pipeline_note

    text = reporter.render_5m_scan_report(rows, has_signal)
    assert "insufficient_history" in text
    assert "sync=none" in text  # the breadcrumb reaches Telegram verbatim
