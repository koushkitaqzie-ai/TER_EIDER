"""Tests for the bootstrap significance gate (scripts/run_significance)."""

import pytest

from scripts.run_significance import _observed, _percentile, _verdict, bootstrap_test


def test_all_positive_returns_never_zero() -> None:
    stats = bootstrap_test([1.0, 2.0, 3.0], resamples=200, seed=7)
    assert stats["p_zero"] == 0.0
    assert stats["ci_low_pct"] > 0.0
    assert stats["win_rate_median"] == 100.0


def test_all_negative_returns_always_zero() -> None:
    stats = bootstrap_test([-1.0, -2.0], resamples=200, seed=7)
    assert stats["p_zero"] == 1.0
    assert stats["ci_high_pct"] < 0.0
    assert stats["win_rate_median"] == 0.0


def test_seed_determinism() -> None:
    returns = [-3.0, 1.0, 0.5, -0.2, 4.0]
    first = bootstrap_test(returns, resamples=300, seed=42)
    second = bootstrap_test(returns, resamples=300, seed=42)
    assert first == second
    other_seed = bootstrap_test(returns, resamples=300, seed=43)
    assert other_seed != first


def test_observed_compounds_in_order() -> None:
    # double then halve -> flat
    observed = _observed([100.0, -50.0])
    assert observed["total_pct"] == pytest.approx(0.0, abs=1e-9)
    assert observed["win_rate"] == 50.0
    assert observed["avg_return"] == pytest.approx(25.0)


def test_percentile_nearest_rank() -> None:
    values = [float(i) for i in range(101)]
    assert _percentile(values, 0) == 0.0
    assert _percentile(values, 50) == 50.0
    assert _percentile(values, 100) == 100.0


def test_verdict_bands() -> None:
    assert "STRONG" in _verdict(0.05)
    assert "SUGGESTIVE" in _verdict(0.10)
    assert "WEAK" in _verdict(0.11)


def test_rejects_empty_input_and_bad_resamples() -> None:
    with pytest.raises(ValueError):
        bootstrap_test([], resamples=10, seed=1)
    with pytest.raises(ValueError):
        bootstrap_test([1.0], resamples=0, seed=1)
