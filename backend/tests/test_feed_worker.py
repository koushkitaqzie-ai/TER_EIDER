import pytest

from app.workers.feed_worker import _require_role


def test_feed_worker_refuses_wrong_role(
    monkeypatch,
) -> None:
    monkeypatch.setenv("CTS_ROLE", "api")
    with pytest.raises(SystemExit):
        _require_role()


def test_feed_worker_refuses_secret(
    monkeypatch,
) -> None:
    monkeypatch.setenv("CTS_ROLE", "feed")
    monkeypatch.setenv(
        "CTS_EXCHANGE_KEY_BINANCE",
        "forbidden",
    )
    with pytest.raises(SystemExit):
        _require_role()
