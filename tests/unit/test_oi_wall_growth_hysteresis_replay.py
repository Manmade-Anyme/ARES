"""Replay the 2026-11-16 watches that were cancelled when 1-cycle OI growth cooled."""
from datetime import datetime, timedelta
from unittest.mock import patch

from detectors.oi_wall import OIWallDetector
from detectors.oi_wall_entry import OIWallEntryFilter
from models import OHLCVCandle


def _configure(mock_settings):
    mock_settings.oi_wall_min_oi = 4_000_000
    mock_settings.oi_wall_min_oi_change_pct = 5.0
    mock_settings.oi_wall_persistence_snapshots = 3
    mock_settings.oi_wall_min_excursion_pts = 12.0
    mock_settings.oi_wall_retest_distance_pts = 20.0
    mock_settings.oi_wall_approach_distance = 80.0
    mock_settings.oi_wall_approach_distance_pts = 80.0
    mock_settings.oi_wall_test_distance = 20.0


def _candle(minute, open_, high, low, close):
    return OHLCVCandle(
        timestamp=datetime(2026, 11, 16, 9, 30) + timedelta(minutes=minute),
        open=open_, high=high, low=low, close=close, volume=1000,
    )


def _pe_chain(oi, change_pct):
    return [{
        "strike": 25250, "ce_oi": 100_000, "ce_oi_change_pct": 0.0,
        "pe_oi": oi, "pe_oi_change_pct": change_pct,
    }]


def _ce_chain(oi, change_pct):
    return [{
        "strike": 25250, "ce_oi": oi, "ce_oi_change_pct": change_pct,
        "pe_oi": 100_000, "pe_oi_change_pct": 0.0,
    }]


@patch('detectors.oi_wall_entry.settings')
@patch('detectors.oi_wall.settings')
def test_pe_watch_survives_growth_cooling(mock_wall_settings, mock_entry_settings):
    _configure(mock_wall_settings)
    _configure(mock_entry_settings)
    detector = OIWallDetector()
    entry = OIWallEntryFilter()

    # 09:33-09:36 IST 25250 PE: watch armed at snapshot 3; 09:36 growth cooled to +3.43%,
    # but the actual 09:36 candle retested and closed defended, so it should qualify.
    sequence = [
        (7_940_000, 5.94, _candle(3, 25250.3, 25267.4, 25249.7, 25263.85)),
        (8_900_000, 12.04, _candle(4, 25262.15, 25272.05, 25254.35, 25261.1)),
        (9_350_000, 5.0957, _candle(5, 25260.85, 25267.1, 25256.05, 25263.55)),
        (9_680_000, 3.43, _candle(6, 25264.4, 25270.4, 25256.35, 25265.8)),
    ]

    for index, (oi, change, candle) in enumerate(sequence):
        bias = detector.update(
            spot=25263.55, full_chain=_pe_chain(oi, change), candle=candle, levels=[],
        )
        assert bias is not None and bias.wall_key == "PE:25250"
        decision = entry.update(bias, candle, [])
        if index == 2:
            assert entry.latest_watchlist_event is not None
            entry.acknowledge_watchlist("PE:25250")

    assert any("growth cooled" in reason for reason in bias.reasons)
    assert decision.status == "QUALIFIED"
    assert decision.trigger_price == 25265.8
    assert entry.latest_watchlist_event is None
    assert entry.pending_watchlist_cancellations == ()


@patch('detectors.oi_wall_entry.settings')
@patch('detectors.oi_wall.settings')
def test_ce_watch_survives_growth_cooling(mock_wall_settings, mock_entry_settings):
    _configure(mock_wall_settings)
    _configure(mock_entry_settings)
    detector = OIWallDetector()
    entry = OIWallEntryFilter()

    # 10:33-10:36 IST 25250 CE: watch armed at snapshot 3; 10:36 growth cooled below +5%.
    # The stored 10:36 ml_collection row is ATM, so its 25250 CE OI/change is synthetic.
    sequence = [
        (8_570_000, 5.99, _candle(63, 25222, 25249, 25210, 25218)),
        (9_230_000, 7.71, _candle(64, 25218, 25224, 25214, 25216)),
        (9_810_000, 6.28, _candle(65, 25216, 25222, 25212, 25214)),
        (10_050_000, 3.99, _candle(66, 25220, 25226, 25210, 25224)),
    ]

    for index, (oi, change, candle) in enumerate(sequence):
        bias = detector.update(
            spot=25216.55, full_chain=_ce_chain(oi, change), candle=candle, levels=[],
        )
        assert bias is not None and bias.wall_key == "CE:25250"
        decision = entry.update(bias, candle, [])
        if index == 2:
            assert entry.latest_watchlist_event is not None
            entry.acknowledge_watchlist("CE:25250")

    assert any("growth cooled" in reason for reason in bias.reasons)
    assert decision.status == "WAITING"
    assert entry.state == "RETEST_READY"
    assert entry.latest_watchlist_event is None
    assert entry.pending_watchlist_cancellations == ()
