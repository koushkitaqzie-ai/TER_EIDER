"""Pin the baseline variant matrix (scripts/run_backtest_baseline.py)."""

from decimal import Decimal

from app.bot.reporter import HORIZON_PROBES
from scripts.run_backtest_baseline import VARIANTS, variant_setup


def test_legacy_is_untouched_hizon_probes() -> None:
    probes, stop, cooldown, costs = variant_setup("legacy")
    assert probes == HORIZON_PROBES
    assert stop is None
    assert cooldown == 0
    assert costs is None


def test_cd6_variant() -> None:
    probes, stop, cooldown, costs = variant_setup("stop_3pct_cd6")
    assert probes == HORIZON_PROBES
    assert stop == Decimal("3")
    assert cooldown == 6
    assert costs is None


def test_free_variant_zero_costs_and_excluded_suffix() -> None:
    _, stop, cooldown, costs = variant_setup("stop_3pct_cd6_free")
    assert (stop, cooldown, costs) == (Decimal("3"), 6, (0, 0))
    _, stop, cooldown, costs = variant_setup("legacy_free")
    assert (stop, cooldown, costs) == (None, 0, (0, 0))
    assert "legacy_free".endswith("_free")
    assert all(not v.endswith("_free") for v in VARIANTS if v in ("legacy", "stop_3pct_cd6"))


def test_entry_variants_tighten_only_z_strategies() -> None:
    probes, stop, cooldown, _ = variant_setup("entry_z2_cd6")
    assert (stop, cooldown) == (Decimal("3"), 6)
    assert probes["ultra_short"][1]["enter_z"] == "-2.0"
    assert probes["short"][1]["enter_z"] == "-2.5"
    # mid/long keep the HORIZON_PROBES parameters
    assert probes["mid"] == HORIZON_PROBES["mid"]
    assert probes["long"] == HORIZON_PROBES["long"]

    probes, _, _, _ = variant_setup("entry_z25_cd6")
    assert probes["ultra_short"][1]["enter_z"] == "-2.5"
    assert probes["short"][1]["enter_z"] == "-3.0"


def test_every_variant_is_known() -> None:
    for variant in VARIANTS:
        probes, _, _, _ = variant_setup(variant)
        assert set(probes) == set(HORIZON_PROBES)
