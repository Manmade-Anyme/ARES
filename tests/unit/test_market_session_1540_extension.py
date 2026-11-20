from datetime import datetime, time, timedelta, timezone
import pytest

from config import SESSION_DISPLAY
from detectors.trend_expansion import SESSION_END
from options_candles import parse_option_candle, expected_completed_option_bar_end
from atr_trailing import completed_spot_minutes
from reports import is_performance_report_window
from fetchers.price_fetcher import PriceFetcher

IST = timezone(timedelta(hours=5, minutes=30))


def test_session_display_config():
    assert SESSION_DISPLAY == "09:15 to 15:40 IST"


def test_trend_expansion_session_end():
    assert SESSION_END == time(15, 40)


def test_parse_option_candle_allows_through_1540():
    # 1m candle at 15:35 -> ends at 15:36
    candle_1m = {
        "timestamp": "2026-11-20T15:35:00+05:30",
        "open": 200.0,
        "high": 205.0,
        "low": 195.0,
        "close": 202.0,
        "volume": 1000,
        "complete": True,
    }
    parsed_1m = parse_option_candle(candle_1m, timeframe_minutes=1)
    assert parsed_1m is not None
    assert parsed_1m.start_time.time() == time(15, 35)
    assert parsed_1m.end_time.time() == time(15, 36)

    # 5m candle from 15:35 to 15:40
    candle_5m = {
        "timestamp": "2026-11-20T15:35:00+05:30",
        "open": 200.0,
        "high": 205.0,
        "low": 195.0,
        "close": 202.0,
        "volume": 5000,
        "complete": True,
    }
    parsed_5m = parse_option_candle(candle_5m, timeframe_minutes=5)
    assert parsed_5m is not None
    assert parsed_5m.start_time.time() == time(15, 35)
    assert parsed_5m.end_time.time() == time(15, 40)

    # Candle starting at 15:40 is rejected
    candle_post_close = {
        "timestamp": "2026-11-20T15:40:00+05:30",
        "open": 200.0,
        "high": 205.0,
        "low": 195.0,
        "close": 202.0,
        "volume": 1000,
        "complete": True,
    }
    assert parse_option_candle(candle_post_close, timeframe_minutes=1) is None


def test_expected_completed_option_bar_end_1540():
    # At 15:37, expected completed 5m bar is 15:35
    obs = datetime(2026, 11, 20, 15, 37, 0, tzinfo=IST)
    expected = expected_completed_option_bar_end(obs)
    assert expected is not None
    assert expected.time() == time(15, 35)

    # At 15:40:30, expected completed 5m bar is 15:40
    obs_close = datetime(2026, 11, 20, 15, 40, 30, tzinfo=IST)
    expected_close = expected_completed_option_bar_end(obs_close)
    assert expected_close is not None
    assert expected_close.time() == time(15, 40)

    # Outside session at 15:41:00 -> None
    obs_after = datetime(2026, 11, 20, 15, 41, 0, tzinfo=IST)
    assert expected_completed_option_bar_end(obs_after) is None


def test_completed_spot_minutes_allows_through_1540():
    candles = [
        {
            "timestamp": "2026-11-20T15:35:00+05:30",
            "open": 25500.0,
            "high": 25510.0,
            "low": 25490.0,
            "close": 25505.0,
            "complete": True,
        },
        {
            "timestamp": "2026-11-20T15:39:00+05:30",
            "open": 25505.0,
            "high": 25515.0,
            "low": 25500.0,
            "close": 25510.0,
            "complete": True,
        },
        {
            "timestamp": "2026-11-20T15:40:00+05:30",
            "open": 25510.0,
            "high": 25510.0,
            "low": 25500.0,
            "close": 25505.0,
            "complete": True,
        },
    ]
    minutes = completed_spot_minutes(candles)
    ts_35 = datetime(2026, 11, 20, 15, 35, tzinfo=IST)
    ts_39 = datetime(2026, 11, 20, 15, 39, tzinfo=IST)
    ts_40 = datetime(2026, 11, 20, 15, 40, tzinfo=IST)

    assert ts_35 in minutes and minutes[ts_35] is not None
    assert ts_39 in minutes and minutes[ts_39] is not None
    assert ts_40 not in minutes


from models import OHLCVCandle

def test_price_fetcher_validates_through_1540():
    pf = PriceFetcher.__new__(PriceFetcher)
    pf._session_date = datetime(2026, 11, 20).date()
    pf.watch_candles = [
        {"complete": True, "timestamp": "2026-11-20T15:35:00+05:30"},
        {"complete": True, "timestamp": "2026-11-20T15:39:00+05:30"},
        {"complete": True, "timestamp": "2026-11-20T15:40:00+05:30"},
    ]
    pf._last_emitted_timestamp = None

    c_35 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 15, 35, tzinfo=IST),
        open=25500.0, high=25510.0, low=25490.0, close=25505.0, volume=1000
    )
    pf.acknowledge_candle(c_35)
    assert pf._last_emitted_timestamp == datetime(2026, 11, 20, 15, 35)

    c_39 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 15, 39, tzinfo=IST),
        open=25505.0, high=25515.0, low=25500.0, close=25510.0, volume=1000
    )
    pf.acknowledge_candle(c_39)
    assert pf._last_emitted_timestamp == datetime(2026, 11, 20, 15, 39)

    c_40 = OHLCVCandle(
        timestamp=datetime(2026, 11, 20, 15, 40, tzinfo=IST),
        open=25510.0, high=25510.0, low=25500.0, close=25505.0, volume=1000
    )
    pf.acknowledge_candle(c_40)
    # Should not advance to 15:40
    assert pf._last_emitted_timestamp == datetime(2026, 11, 20, 15, 39)


def test_performance_report_window_shifts_to_1538_1540():
    dt = lambda h, m: datetime(2026, 11, 20, h, m, tzinfo=IST)
    assert is_performance_report_window(dt(15, 29)) is False
    assert is_performance_report_window(dt(15, 37)) is False
    assert is_performance_report_window(dt(15, 38)) is True
    assert is_performance_report_window(dt(15, 39)) is True
    assert is_performance_report_window(dt(15, 40)) is False

