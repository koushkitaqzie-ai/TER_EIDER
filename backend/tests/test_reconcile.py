from decimal import Decimal

from app.core.constants import RECONCILE_QUARANTINE_RATIO


def test_reconciliation_threshold_is_decimal() -> None:
    threshold = Decimal(RECONCILE_QUARANTINE_RATIO)
    assert threshold == Decimal("0.02")
    assert not isinstance(threshold, float)
