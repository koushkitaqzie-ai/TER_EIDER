from decimal import Decimal

from app.services import indicators


def test_mean_and_stddev_are_decimal() -> None:
    values = [
        Decimal("1"),
        Decimal("2"),
        Decimal("3"),
    ]
    assert indicators.mean(values) == Decimal("2")
    assert indicators.stddev(values) == Decimal("1")


def test_correlation_identity() -> None:
    values = [
        Decimal("1"),
        Decimal("2"),
        Decimal("3"),
        Decimal("4"),
    ]
    assert indicators.correlation(values, values) == Decimal("1")


def test_float_is_not_required() -> None:
    values = [Decimal(index) for index in range(1, 20)]
    result = indicators.realized_vol_bps(values)
    assert isinstance(result, Decimal)
