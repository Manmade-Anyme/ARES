"""20-point retest close-distance cap for OI wall entries (TASK-20261116b).

V1 qualified any retest that wicked into the zone, even when the candle closed
30+ points from the wall. The 2026-11-16 losses closed 31.15 and 36.8 points
away; the clean winner closed 15.8. A far close must keep the watch armed for a
closer retest instead of chasing the entry.
"""
from datetime import datetime, timedelta
from unittest.mock import patch

from detectors.oi_wall_entry import OIWallEntryFilter
from models import Direction, OHLCVCandle, OIWallBias


def _configure(settings):
    settings.oi_wall_persistence_snapshots = 3
    settings.oi_wall_min_excursion_pts = 20.0
    settings.oi_wall_retest_distance_pts = 20.0
    settings.oi_wall_approach_distance = 80.0
    settings.oi_wall_test_distance = 20.0


def _update(entry, side, strike, timestamp, persistence, prices):
    bias = OIWallBias(
        wall_key=f"{side}:{int(strike)}",
        wall_strike=strike,
        wall_option_type=side,
        direction=Direction.BULLISH if side == "PE" else Direction.BEARISH,
        trade_option_type="CE" if side == "PE" else "PE",
        wall_oi=8_900_000,
        wall_oi_change_pct=12.04,
        relative_percentile=90.0,
        first_seen=timestamp,
        last_seen=timestamp,
        persistence_snapshots=persistence,
        persistence_duration_seconds=0.0,
        state="PERSISTENT" if persistence >= 3 else "TRACKING",
        initial_interaction_timestamp=None,
        initial_interaction_price=None,
        favourable_excursion_pts=0.0,
        reasons=("OI wall retest",),
    )
    candle = OHLCVCandle(
        timestamp=timestamp, open=prices[0], high=prices[1],
        low=prices[2], close=prices[3], volume=1000,
    )
    return entry.update(bias, candle, [])


def _reach_retest_ready(entry, side, strike, t0, candles):
    for minute, prices in enumerate(candles):
        _update(entry, side, strike, t0 + timedelta(minutes=minute), minute + 1, prices)
    assert entry.state == "RETEST_READY"


@patch('detectors.oi_wall_entry.settings')
def test_pe_close_35_pts_from_wall_waits_then_near_retest_qualifies(mock_settings):
    _configure(mock_settings)
    entry = OIWallEntryFilter()
    t0 = datetime(2026, 11, 16, 9, 33)
    strike = 25250.0
    _reach_retest_ready(entry, "PE", strike, t0, [
        (25250.3, 25267.4, 25249.7, 25263.85),
        (25262.15, 25272.05, 25254.35, 25261.1),
        (25260.85, 25270.4, 25256.05, 25263.55),
    ])
    entry.acknowledge_watchlist("PE:25250")

    far = _update(entry, "PE", strike, t0 + timedelta(minutes=3), 4,
                  (25255.0, 25290.0, 25248.0, 25285.0))
    assert (far.status, far.telemetry.filter_state) == ("WAITING", "RETEST_READY")
    assert far.rejection_reason == "Retest close too far from wall"
    assert (entry.state, entry.latest_expired_decision) == ("RETEST_READY", None)
    assert entry.pending_watchlist_cancellations == ()

    near = _update(entry, "PE", strike, t0 + timedelta(minutes=4), 5,
                   (25260.0, 25272.0, 25255.0, 25265.8))
    assert (near.status, near.trigger_price) == ("QUALIFIED", 25265.8)


@patch('detectors.oi_wall_entry.settings')
def test_ce_close_368_pts_from_wall_waits_then_near_retest_qualifies(mock_settings):
    _configure(mock_settings)
    entry = OIWallEntryFilter()
    t0 = datetime(2026, 11, 16, 10, 33)
    strike = 25250.0
    _reach_retest_ready(entry, "CE", strike, t0, [
        (25222.0, 25249.0, 25210.0, 25218.0),
        (25218.0, 25224.0, 25214.0, 25216.0),
        (25216.0, 25222.0, 25212.0, 25214.0),
    ])
    entry.acknowledge_watchlist("CE:25250")

    far = _update(entry, "CE", strike, t0 + timedelta(minutes=3), 4,
                  (25225.0, 25232.0, 25200.0, 25213.2))
    assert (far.status, far.telemetry.filter_state) == ("WAITING", "RETEST_READY")
    assert far.rejection_reason == "Retest close too far from wall"
    assert (entry.state, entry.latest_expired_decision) == ("RETEST_READY", None)
    assert entry.pending_watchlist_cancellations == ()

    near = _update(entry, "CE", strike, t0 + timedelta(minutes=4), 5,
                   (25240.0, 25245.0, 25220.0, 25238.0))
    assert (near.status, near.trigger_price) == ("QUALIFIED", 25238.0)


@patch('detectors.oi_wall_entry.settings')
def test_close_exactly_at_cap_still_qualifies(mock_settings):
    """The cap is strict: 20 points is inside the existing test zone."""
    _configure(mock_settings)
    entry = OIWallEntryFilter()
    t0 = datetime(2026, 11, 16, 9, 33)
    strike = 25250.0
    _reach_retest_ready(entry, "PE", strike, t0, [
        (25250.3, 25267.4, 25249.7, 25263.85),
        (25262.15, 25272.05, 25254.35, 25261.1),
        (25260.85, 25270.4, 25256.05, 25263.55),
    ])

    at_cap = _update(entry, "PE", strike, t0 + timedelta(minutes=3), 4,
                     (25260.0, 25274.0, 25255.0, 25270.0))
    assert (at_cap.status, at_cap.trigger_price) == ("QUALIFIED", 25270.0)
