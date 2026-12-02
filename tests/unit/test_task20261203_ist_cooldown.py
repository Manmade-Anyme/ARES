"""TDD regressions for candle-timestamp signal cooldown and explicit IST clocks (TASK-20261203)."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from config import settings
from config_profiles import NON_EXPIRY_CONFIG
from engine import AresEngine
from fetchers.oi_fetcher import OIFetcher
from fetchers.price_fetcher import PriceFetcher
from models import ATMStrikes, AresSignal, Direction, OHLCVCandle, SetupType
from oi_watch_context import IST


def _candle(ts: datetime, close: float = 24045.0) -> OHLCVCandle:
    return OHLCVCandle(
        timestamp=ts,
        open=close - 2.0,
        high=close + 5.0,
        low=close - 5.0,
        close=close,
        volume=100000,
        vwap=close,
    )


def _atm(spot: float = 24045.0) -> ATMStrikes:
    atm = MagicMock(spec=ATMStrikes)
    atm.ce = MagicMock(iv=12.0, oi=1000000, oi_prev=950000)
    atm.pe = MagicMock(iv=12.0, oi=1000000, oi_prev=950000)
    atm.spot_price = spot
    return atm


def _signal(ts: datetime) -> AresSignal:
    return AresSignal(
        setup_type=SetupType.FAILED_BREAKOUT,
        direction=Direction.BEARISH,
        trigger_price=24045.0,
        entry_zone=(24040.0, 24050.0),
        stop_loss=24065.0,
        target_1=24015.0,
        target_2=23980.0,
        confidence="HIGH",
        reasons=["Test failure"],
        timestamp=ts,
        strike_to_trade=24050,
        option_type="PE",
    )


def _fresh_engine() -> AresEngine:
    settings.apply_profile(NON_EXPIRY_CONFIG)
    engine = AresEngine()
    engine.oi_wall_detector.update = MagicMock(return_value=None)
    engine.continuation_detector.update = MagicMock(return_value=None)
    engine.exhaustion_detector.update = MagicMock(return_value=None)
    engine.trend_expansion_detector.update = MagicMock(return_value=None)
    engine.iv_breakout_detector.update = MagicMock(return_value=None)
    return engine


def test_engine_cooldown_uses_candle_timestamp_in_fast_replay():
    """Backtest/replay bars 10m+ apart clear cooldown even within <1ms wall clock."""
    engine = _fresh_engine()
    try:
        t0 = datetime(2026, 11, 5, 10, 0, tzinfo=IST)
        for i in range(15):
            engine.candle_buffer.append(_candle(t0 - timedelta(minutes=15 - i)))

        engine.breakout_detector.update = MagicMock(side_effect=lambda *a, **kw: _signal(t0))
        first = engine.tick(_candle(t0), [], _atm(), 0.0, [])
        assert first is not None
        assert engine.last_signal_time == t0

        t_blocked = t0 + timedelta(minutes=settings.signal_cooldown_minutes - 1)
        engine.breakout_detector.update = MagicMock(side_effect=lambda *a, **kw: _signal(t_blocked))
        assert engine.tick(_candle(t_blocked), [], _atm(), 0.0, []) is None

        t_clear = t0 + timedelta(minutes=settings.signal_cooldown_minutes)
        engine.breakout_detector.update = MagicMock(side_effect=lambda *a, **kw: _signal(t_clear))
        second = engine.tick(_candle(t_clear), [], _atm(), 0.0, [])
        assert second is not None
        assert engine.last_signal_time == t_clear
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_engine_cooldown_normalizes_utc_and_naive_timestamps():
    """UTC-aware signal timestamp and naive IST replay candle compare cleanly in IST."""
    engine = _fresh_engine()
    try:
        t0_utc = datetime(2026, 11, 5, 4, 30, tzinfo=timezone.utc)  # 10:00 IST
        t0_ist = datetime(2026, 11, 5, 10, 0, tzinfo=IST)
        for i in range(15):
            engine.candle_buffer.append(_candle(t0_ist - timedelta(minutes=15 - i)))

        engine.breakout_detector.update = MagicMock(side_effect=lambda *a, **kw: _signal(t0_utc))
        assert engine.tick(_candle(t0_utc), [], _atm(), 0.0, []) is not None
        assert engine.last_signal_time == t0_ist

        # Naive candle (assumed IST) at 10:05 IST must remain in 10m cooldown
        t_naive_blocked = datetime(2026, 11, 5, 10, 5)
        engine.breakout_detector.update = MagicMock(side_effect=lambda *a, **kw: _signal(t_naive_blocked))
        assert engine.tick(_candle(t_naive_blocked), [], _atm(), 0.0, []) is None

        # Naive candle at 10:10 IST exits cooldown cleanly
        t_naive_clear = datetime(2026, 11, 5, 10, 10)
        engine.breakout_detector.update = MagicMock(side_effect=lambda *a, **kw: _signal(t_naive_clear))
        assert engine.tick(_candle(t_naive_clear), [], _atm(), 0.0, []) is not None
    finally:
        settings.apply_profile(NON_EXPIRY_CONFIG)


def test_session_now_returns_ist_aware_datetime():
    now = main._session_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(hours=5, minutes=30)


@pytest.mark.asyncio
async def test_oi_fetcher_expiry_cache_uses_ist_calendar_date():
    """At 20:00 UTC (01:30 IST next day), expiry cache must key on the IST date."""
    with patch("fetchers.oi_fetcher.dhanhq") as mock_dhan_cls, patch("fetchers.oi_fetcher.settings") as mock_settings:
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_settings.exchange_segment = "IDX_I"
        mock_dhan_cls.return_value.expiry_list.return_value = {
            "status": "success",
            "data": {"data": ["2026-12-08"]},
        }
        fetcher = OIFetcher()
        fake_now_ist = datetime(2026, 12, 3, 1, 30, tzinfo=IST)  # 2026-12-02 20:00 UTC

        with patch("fetchers.oi_fetcher.datetime", wraps=datetime) as mock_dt:
            mock_dt.now.side_effect = lambda tz=None: fake_now_ist if tz == IST else datetime(2026, 12, 2, 20, 0)
            expiry = await fetcher.get_nearest_expiry()

        assert expiry == "2026-12-08"
        assert fetcher._last_expiry_fetch_date == date(2026, 12, 3)


@pytest.mark.asyncio
async def test_price_fetcher_previous_day_context_uses_ist_dates():
    """At 20:00 UTC (01:30 IST next day), to_date and today-bar exclusion use IST."""
    with patch("fetchers.price_fetcher.dhanhq") as mock_dhan_cls, patch("fetchers.price_fetcher.settings") as mock_settings:
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_settings.exchange_segment = "IDX_I"
        mock_settings.instrument_type = "INDEX"

        # 2026-12-02 18:30 UTC == 2026-12-03 00:00 IST (belongs to IST "today" 2026-12-03)
        dec2_prev = int(datetime(2026, 12, 2, 10, 0, tzinfo=IST).timestamp())
        dec3_midnight_ist = int(datetime(2026, 12, 3, 0, 0, tzinfo=IST).timestamp())
        mock_dhan_cls.return_value.historical_daily_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [dec2_prev, dec3_midnight_ist],
                "high": [25700.0, 25999.0],
                "low": [25550.0, 25400.0],
                "close": [25620.0, 25900.0],
            },
        }
        fetcher = PriceFetcher()
        fake_now_ist = datetime(2026, 12, 3, 1, 30, tzinfo=IST)  # 2026-12-02 20:00 UTC

        with patch("fetchers.price_fetcher.datetime", wraps=datetime) as mock_dt:
            mock_dt.now.side_effect = lambda tz=None: fake_now_ist if tz == IST else datetime(2026, 12, 2, 20, 0)
            mock_dt.fromtimestamp.side_effect = (
                lambda ts, tz=None: datetime.fromtimestamp(ts, tz=tz) if tz is not None
                else datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
            )
            pdh, pdl, pdc = await fetcher.fetch_previous_day_context()

        call_kwargs = mock_dhan_cls.return_value.historical_daily_data.call_args.kwargs
        assert call_kwargs["to_date"] == "2026-12-03"
        assert pdh == 25700.0
        assert pdl == 25550.0
        assert pdc == 25620.0


@pytest.mark.asyncio
async def test_ml_signal_consumer_query_uses_ist_date():
    """SignalConsumer queries today's signals using IST date even when host is UTC."""
    from ml_signal.signal_consumer import SignalConsumer

    consumer = SignalConsumer.__new__(SignalConsumer)
    fake_table = MagicMock()
    for method in ("select", "gte", "order"):
        getattr(fake_table, method).return_value = fake_table
    fake_table.execute.return_value = MagicMock(data=[])
    consumer._supabase = MagicMock()
    consumer._supabase.table.return_value = fake_table

    fake_now_ist = datetime(2026, 12, 3, 1, 30, tzinfo=IST)
    with patch("ml_signal.signal_consumer.datetime", wraps=datetime) as mock_dt:
        mock_dt.now.side_effect = lambda tz=None: fake_now_ist if tz == IST else datetime(2026, 12, 2, 20, 0)
        await consumer.fetch_new_signals()

    fake_table.gte.assert_called_once_with("timestamp", "2026-12-03")


def test_dockerfile_sets_ist_timezone():
    dockerfile = Path("Dockerfile").read_text()
    assert "ENV TZ=Asia/Kolkata" in dockerfile
