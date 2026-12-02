"""Unit tests for LevelFetcher.build_levels structural OI wall detection (TASK-20261202b)."""
from __future__ import annotations

import pytest

from fetchers.level_fetcher import LevelFetcher


def test_build_levels_includes_structural_oi_walls_without_5pct_1m_spike():
    """Large standing OI walls (> threshold) must be included even when 1m oi_change_pct is small, zero, or None."""
    lf = LevelFetcher()
    lf.set_previous_day_levels(high=26077.15, low=25864.35)

    chain = [
        # First-tick snapshot (oi_change_pct is None)
        {"strike": 25500, "ce_oi": 2_670_000, "ce_oi_change_pct": None, "pe_oi": 7_020_000, "pe_oi_change_pct": None},
        # Steady mid-session wall (0.2% 1m change, well below 5.0% spike threshold)
        {"strike": 25600, "ce_oi": 7_190_000, "ce_oi_change_pct": 0.2, "pe_oi": 7_220_000, "pe_oi_change_pct": -0.1},
        # Massive wall (> 2x threshold) with 0.0% 1m change -> strength=2
        {"strike": 25700, "ce_oi": 10_200_000, "ce_oi_change_pct": 0.0, "pe_oi": 6_070_000, "pe_oi_change_pct": 0.0},
        # Below threshold -> excluded
        {"strike": 25650, "ce_oi": 3_900_000, "ce_oi_change_pct": 12.0, "pe_oi": 2_350_000, "pe_oi_change_pct": 12.0},
        # Outside scan range (> 500 pts from 25575) -> excluded
        {"strike": 26200, "ce_oi": 15_000_000, "ce_oi_change_pct": 10.0, "pe_oi": 1_000_000, "pe_oi_change_pct": 0.0},
    ]

    levels = lf.build_levels(spot_price=25575.0, full_chain=chain, oi_wall_threshold=4_000_000)
    by_price = {lvl.price: lvl for lvl in levels}

    assert 25500.0 in by_price and by_price[25500.0].source == "oi_wall_pe" and by_price[25500.0].strength == 1
    assert 25600.0 in by_price and by_price[25600.0].source == "oi_wall_ce" and by_price[25600.0].strength == 1
    assert 25700.0 in by_price and by_price[25700.0].source == "oi_wall_ce" and by_price[25700.0].strength == 2
    assert 25650.0 not in by_price
    assert 26200.0 not in by_price
    assert by_price[25864.35].source == "prev_day_low" and by_price[25864.35].strength == 3
    assert by_price[26077.15].source == "prev_day_high" and by_price[26077.15].strength == 3


def test_build_levels_skips_none_oi_and_preserves_higher_strength_on_clash():
    """Missing OI values must be skipped cleanly; PDH/PDL (strength 3) wins over OI wall at same price."""
    lf = LevelFetcher()
    lf.set_previous_day_levels(high=25700.0, low=25500.0)

    chain = [
        {"strike": 25500, "ce_oi": None, "ce_oi_change_pct": None, "pe_oi": 9_000_000, "pe_oi_change_pct": None},
        {"strike": 25600, "ce_oi": None, "ce_oi_change_pct": 8.0, "pe_oi": None, "pe_oi_change_pct": 8.0},
        {"strike": 25700, "ce_oi": 9_000_000, "ce_oi_change_pct": 0.5, "pe_oi": None, "pe_oi_change_pct": None},
    ]

    levels = lf.build_levels(spot_price=25600.0, full_chain=chain, oi_wall_threshold=4_000_000)
    by_price = {lvl.price: lvl for lvl in levels}

    assert set(by_price.keys()) == {25500.0, 25700.0}
    assert by_price[25500.0].source == "prev_day_low" and by_price[25500.0].strength == 3
    assert by_price[25700.0].source == "prev_day_high" and by_price[25700.0].strength == 3


def test_build_levels_atm_higher_strength_pe_replaces_lower_strength_ce():
    """At strike == spot_price, higher-strength PE wall replaces lower-strength CE wall."""
    lf = LevelFetcher()
    chain = [
        {"strike": 25600, "ce_oi": 5_000_000, "ce_oi_change_pct": 0.1, "pe_oi": 9_000_000, "pe_oi_change_pct": 0.1},
    ]
    levels = lf.build_levels(spot_price=25600.0, full_chain=chain, oi_wall_threshold=4_000_000)
    assert len(levels) == 1
    assert levels[0].price == 25600.0
    assert levels[0].source == "oi_wall_pe"
    assert levels[0].strength == 2
