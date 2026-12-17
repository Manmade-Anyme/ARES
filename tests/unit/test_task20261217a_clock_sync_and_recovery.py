"""Regression tests for wall-clock polling alignment, Dhan pacing, and missed-bar recovery."""
from datetime import datetime
import itertools
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import fetchers
import main
from engine import AresEngine
from fetchers.oi_fetcher import OIFetcher
from fetchers.price_fetcher import PriceFetcher
from models import OHLCVCandle, ResistanceLevel
from oi_watch_context import IST


@pytest.fixture(autouse=True)
def _reset_dhan_pace_state():
    """Keep global Dhan request timestamps isolated per test."""
    prev = fetchers._DHAN_LAST_REQUEST_AT
    fetchers._DHAN_LAST_REQUEST_AT = None
    try:
        yield
    finally:
        fetchers._DHAN_LAST_REQUEST_AT = prev


def _candle(ts: datetime, close: float = 25500.0, high: float = 25510.0, low: float = 25490.0) -> OHLCVCandle:
    return OHLCVCandle(
        timestamp=ts,
        open=close - 5.0,
        high=high,
        low=low,
        close=close,
        volume=1000,
        vwap=close,
    )


def test_pre_market_sleep_clamps_to_09_15_sharp():
    early = datetime(2026, 12, 17, 9, 14, 0, tzinfo=IST)
    almost_open = datetime(2026, 12, 17, 9, 14, 48, tzinfo=IST)
    at_open = datetime(2026, 12, 17, 9, 15, 0, tzinfo=IST)

    assert main._pre_market_sleep_seconds(early) == pytest.approx(30.0)
    assert main._pre_market_sleep_seconds(almost_open) == pytest.approx(12.0)
    assert main._pre_market_sleep_seconds(at_open) == pytest.approx(0.0)


def test_aligned_poll_delay_snaps_back_to_minute_boundary():
    on_time = datetime(2026, 12, 17, 10, 26, 3, tzinfo=IST)
    drifted = datetime(2026, 12, 17, 10, 26, 53, tzinfo=IST)
    assert main._aligned_poll_delay(on_time, 60) == pytest.approx(58.5)
    assert main._aligned_poll_delay(drifted, 60) == pytest.approx(8.5)
    # Short synthetic test intervals stay untouched for harness compatibility.
    assert main._aligned_poll_delay(on_time, 2) == pytest.approx(2.0)


def test_aligned_poll_delay_uses_bounded_same_minute_backoff_when_pending():
    before_target = datetime(2026, 12, 17, 10, 26, 0, 200_000, tzinfo=IST)
    after_target = datetime(2026, 12, 17, 10, 26, 3, tzinfo=IST)
    late_in_min = datetime(2026, 12, 17, 10, 26, 54, tzinfo=IST)

    assert main._aligned_poll_delay(before_target, 60, candle_pending=True, retry_attempt=0) == pytest.approx(1.3)
    assert main._aligned_poll_delay(after_target, 60, candle_pending=True, retry_attempt=0) == pytest.approx(5.0)
    assert main._aligned_poll_delay(after_target, 60, candle_pending=True, retry_attempt=1) == pytest.approx(10.0)
    assert main._aligned_poll_delay(after_target, 60, candle_pending=True, retry_attempt=2) == pytest.approx(15.0)
    # Later retries clamp to the next minute boundary (:01.5) instead of overshooting it.
    assert main._aligned_poll_delay(late_in_min, 60, candle_pending=True, retry_attempt=2) == pytest.approx(7.5)


def test_dhan_pace_tracker_measures_elapsed_interval():
    assert fetchers.remaining_dhan_pace(1.05, now_mono=100.0) == pytest.approx(0.0)
    fetchers.note_dhan_request(now_mono=100.0)
    assert fetchers.remaining_dhan_pace(1.05, now_mono=100.3) == pytest.approx(0.75)
    assert fetchers.remaining_dhan_pace(1.05, now_mono=101.2) == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_oi_fetcher_paces_after_price_fetch_and_recovers_on_4th_attempt():
    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    ok_chain = {
        "status": "success",
        "data": {
            "last_price": 25500.0,
            "oc": {
                "25500": {
                    "ce": {"security_id": 1001, "last_price": 120.0, "implied_volatility": 11.5},
                    "pe": {"security_id": 1002, "last_price": 110.0, "implied_volatility": 12.1},
                }
            },
        },
    }
    empty_err = {
        "status": "failure",
        "remarks": {"error_code": None, "error_type": None, "error_message": None},
        "data": "",
    }

    with patch("fetchers.oi_fetcher.dhanhq") as mock_dhanhq, \
         patch("fetchers.oi_fetcher.asyncio.sleep", side_effect=fake_sleep), \
         patch("fetchers.oi_fetcher.remaining_dhan_pace", side_effect=[0.92, 0.0, 0.0, 0.0]):
        client = MagicMock()
        client.option_chain.side_effect = [empty_err, empty_err, empty_err, ok_chain]
        mock_dhanhq.return_value = client

        atm, rows = await OIFetcher().fetch_chain(25500, "2026-12-24")

    assert atm.spot_price == 25500.0
    assert len(rows) == 1
    assert client.option_chain.call_count == 4
    # First wait respects remaining Dhan pace; subsequent 3 waits are retry backoffs.
    assert sleep_calls == pytest.approx([0.92, 1.2, 2.4, 3.6])


@pytest.mark.asyncio
async def test_fetchers_fail_fast_on_explicit_auth_errors():
    auth_payload = {
        "status": "failure",
        "remarks": {"error_code": "DH-901", "error_type": "Invalid_Authentication", "error_message": "Invalid Token"},
        "data": {"errorType": "Invalid_Authentication"},
    }
    with patch("fetchers.oi_fetcher.dhanhq") as mock_oi_dhan, \
         patch("fetchers.oi_fetcher.asyncio.sleep", new_callable=AsyncMock) as oi_sleep:
        mock_oi_dhan.return_value.option_chain.return_value = auth_payload
        with pytest.raises(ValueError, match="Invalid Token"):
            await OIFetcher().fetch_chain(25500, "2026-12-24")
        assert mock_oi_dhan.return_value.option_chain.call_count == 1
        oi_sleep.assert_not_awaited()

    with patch("fetchers.price_fetcher.dhanhq") as mock_px_dhan, \
         patch("fetchers.price_fetcher.asyncio.sleep", new_callable=AsyncMock) as px_sleep:
        mock_px_dhan.return_value.intraday_minute_data.return_value = auth_payload
        with pytest.raises(ValueError, match="Invalid Token"):
            await PriceFetcher().fetch_latest_candle()
        assert mock_px_dhan.return_value.intraday_minute_data.call_count == 1
        px_sleep.assert_not_awaited()


def test_price_fetcher_get_missed_candles_before_respects_watermark_and_cold_start():
    with patch("fetchers.price_fetcher.dhanhq"):
        pf = PriceFetcher()

    pf.watch_candles = [
        {"timestamp": "2026-12-17T10:05:00", "open": 100.0, "high": 106.0, "low": 98.0, "close": 104.0, "volume": 10, "complete": True},
        {"timestamp": "2026-12-17T10:06:00", "open": 104.0, "high": 110.0, "low": 102.0, "close": 108.0, "volume": 20, "complete": True},
        {"timestamp": "2026-12-17T10:07:00", "open": 108.0, "high": 114.0, "low": 106.0, "close": 112.0, "volume": 30, "complete": True},
        {"timestamp": "2026-12-17T10:08:00", "open": 112.0, "high": 120.0, "low": 110.0, "close": 118.0, "volume": 40, "complete": True},
        {"timestamp": "2026-12-17T10:09:00", "open": 118.0, "high": 122.0, "low": 117.0, "close": 121.0, "volume": 50, "complete": False},
    ]
    latest = _candle(datetime(2026, 12, 17, 10, 8, 0), close=118.0, high=120.0, low=110.0)

    # Cold/late start (`after_timestamp=None`) never replays historical bars.
    assert pf.get_missed_candles_before(latest, None) == []

    missed = pf.get_missed_candles_before(latest, datetime(2026, 12, 17, 10, 5, 0, tzinfo=IST))
    assert [c.timestamp for c in missed] == [
        datetime(2026, 12, 17, 10, 6, 0),
        datetime(2026, 12, 17, 10, 7, 0),
    ]
    # Cumulative typical-price VWAP across 10:05..10:07:
    # tp(10:05)=(106+98+104)/3=102.6667*10; tp(10:06)=(110+102+108)/3=106.6667*20
    expected_vwap_1006 = (((106 + 98 + 104) / 3.0) * 10 + ((110 + 102 + 108) / 3.0) * 20) / 30
    assert missed[0].vwap == pytest.approx(expected_vwap_1006)


def test_engine_warm_candle_advances_buffer_and_breakout_age_without_signal():
    engine = AresEngine()
    c1 = OHLCVCandle(
        timestamp=datetime(2026, 12, 17, 10, 5, 0),
        open=25495.0,
        high=25510.0,
        low=25494.0,
        close=25508.0,
        volume=1000,
        vwap=25502.0,
    )
    level = ResistanceLevel(price=25500.0, source="PDH", strength=2)
    engine.breakout_detector.update(
        candle=c1,
        avg_volume=1000.0,
        iv_change_pct=None,
        atm_ce_oi=None,
        atm_ce_oi_prev=None,
        atm_pe_oi=None,
        atm_pe_oi_prev=None,
        levels=[level],
    )
    assert engine.breakout_detector.active is not None

    c2 = _candle(datetime(2026, 12, 17, 10, 6, 0), close=25507.0, high=25510.0, low=25502.0)
    engine.warm_candle(c2, levels=[level], pdh=25500.0, pdl=25400.0, pdc=25450.0)
    assert list(engine.candle_buffer) == [c2]
    assert engine._oi_wall_session_date == datetime(2026, 12, 17).date()
    assert engine.breakout_detector.active.candles_since == 1


@pytest.mark.asyncio
async def test_run_catches_up_missed_bar_and_recovers_alignment_after_transient_error(monkeypatch):
    bar_1006 = _candle(datetime(2026, 12, 17, 10, 6, 0), close=25500.0)
    bar_1007 = _candle(datetime(2026, 12, 17, 10, 7, 0), close=25470.0, high=25502.0, low=25465.0)
    bar_1008 = _candle(datetime(2026, 12, 17, 10, 8, 0), close=25490.0, high=25495.0, low=25480.0)

    call_order = []

    engine = MagicMock()
    engine.candle_buffer = [bar_1006]
    engine.latest_oi_wall_context = None
    engine.latest_iv_gate_result = None
    engine.warm_candle.side_effect = lambda c, **kw: call_order.append(("warm", c.timestamp))
    engine.tick.side_effect = lambda c, *a, **kw: call_order.append(("tick", c.timestamp)) or None
    engine.clear_cooldown.side_effect = lambda: call_order.append(("clear_cooldown", None))

    price = MagicMock()
    # Poll 1 @ 10:07:01.6 -> fetches 10:06 bar cleanly
    # Poll 2 @ 10:08:01.6 -> returns 10:07 bar, but OI fails!
    # Poll 3 @ 10:08:06.6 -> recovers; suppose 10:08 bar is returned with 10:07 in missed bars
    price.fetch_latest_candle = AsyncMock(side_effect=[bar_1006, bar_1007, bar_1008])
    price.fetch_latest_spot = AsyncMock(return_value=25500.0)
    price.fetch_previous_day_ohlc = AsyncMock(return_value=(25600.0, 25400.0))
    price.fetch_previous_day_context = AsyncMock(return_value=(25600.0, 25400.0, 25450.0))
    price.watch_candles = []
    price.get_missed_candles_before.side_effect = lambda latest, after: (
        [bar_1007] if latest == bar_1008 and after == datetime(2026, 12, 17, 10, 6, 0) else []
    )

    atm = MagicMock()
    atm.spot_price = 25500.0
    atm.ce = MagicMock(iv=12.0, strike=25500)
    atm.pe = MagicMock(iv=12.5, strike=25500)

    oi = MagicMock()
    oi.get_nearest_expiry = AsyncMock(return_value="2026-12-24")
    oi.fetch_chain = AsyncMock(
        side_effect=[
            (atm, [{"strike": 25500}]),
            ValueError("Dhan API Error (): Unknown API error"),
            (atm, [{"strike": 25500}]),
        ]
    )

    positions = MagicMock()
    positions.active_trades = []
    positions.flush_pending_trade_updates = AsyncMock(return_value=True)
    positions.reconcile_completed_candle_exits = AsyncMock(return_value=[])
    positions.retry_pending_reference_registrations = AsyncMock()

    async def fake_update_trades(spot, **kwargs):
        ts = kwargs.get("candle_timestamp")
        call_order.append(("update_trades", ts))
        if ts == bar_1007.timestamp:
            return [("trade-1", "SL_HIT")]
        return []

    positions.update_trades = AsyncMock(side_effect=fake_update_trades)

    dispatcher = MagicMock()
    dispatcher.on_snapshot = AsyncMock()
    dispatcher.on_spot = AsyncMock()
    dispatcher.dispatch = AsyncMock()
    collector = MagicMock()
    collector.check_table_exists.return_value = False
    collector.snapshot = AsyncMock()
    collector.stats = {"total_snapshots": 0, "signals_recorded": 0}
    feed = MagicMock()
    feed.is_active = False
    predictor = MagicMock()
    predictor.load_model.side_effect = ValueError("no model")
    storage = MagicMock()
    storage.log_signal = AsyncMock(return_value=True)
    level_fetcher = MagicMock()
    level_fetcher.build_levels.return_value = []
    outbox = MagicMock()
    outbox.close = AsyncMock()
    quote_service = MagicMock()
    quote_service.reconcile_selected_contract.return_value = False
    quote_service.flush = AsyncMock()
    monkeypatch.setattr("quote_service.get_quote_service", lambda: quote_service)

    settings = MagicMock()
    settings.poll_interval_seconds = 60
    settings.tick_exit_check_interval_seconds = 1
    settings.candle_buffer_size = 5
    settings.strike_step = 50

    now_times = [
        datetime(2026, 12, 17, 10, 7, 1, 500_000, tzinfo=IST),
        datetime(2026, 12, 17, 10, 8, 1, 500_000, tzinfo=IST),
        datetime(2026, 12, 17, 10, 8, 7, 0, tzinfo=IST),
        datetime(2026, 12, 17, 15, 40, 0, tzinfo=IST),
    ]
    clock = MagicMock()
    clock.now.side_effect = now_times
    sleeps = []

    async def record_sleep(total_seconds, *args, **kwargs):
        sleeps.append(total_seconds)

    mono_vals = itertools.chain([100.0, 100.1, 200.0, 200.2, 300.0, 300.1], itertools.repeat(400.0))

    for name, instance in {
        "AresEngine": engine, "PriceFetcher": price, "OIFetcher": oi,
        "LevelFetcher": level_fetcher, "Storage": storage,
        "PositionManager": positions, "SignalDispatcher": dispatcher,
        "OrderManager": MagicMock(), "MLCollector": collector,
        "TickFeed": feed, "SignalPredictor": predictor,
        "PredictionLogger": MagicMock(),
    }.items():
        monkeypatch.setattr(main, name, MagicMock(return_value=instance))
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "datetime", clock)
    monkeypatch.setattr(main, "monotonic", lambda: next(mono_vals))
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 12, 17, 10, 8, tzinfo=IST))
    monkeypatch.setattr(main, "load_dhan_credentials_from_supabase", MagicMock())
    monkeypatch.setattr(main, "is_expiry_day_from_api", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "send_startup_alert", AsyncMock())
    monkeypatch.setattr(main, "send_error_alert", AsyncMock())
    monkeypatch.setattr(main, "initialize_oi_watch_outbox", AsyncMock(return_value=outbox))
    monkeypatch.setattr(main, "dispatch_oi_wall_watch_alerts", AsyncMock())
    monkeypatch.setattr(main, "print_banner", MagicMock())
    monkeypatch.setattr(main, "_sleep_with_tick_exits", AsyncMock(side_effect=record_sleep))
    monkeypatch.setattr(main, "_monitor_rest_without_candle", AsyncMock())

    await main.run()

    # Sleep 1: aligned to 10:08:01.5 after 0.1s cycle = 59.9s
    # Sleep 2: OI failure on 10:07 bar -> same-minute retry 5.0s!
    # Sleep 3: 10:08 recovered at 10:08:07.1 -> snapped back to 10:09:01.5 = 54.4s!
    assert sleeps == pytest.approx([59.9, 5.0, 54.4], abs=0.01)

    # Missed 10:07 bar warmed the engine and processed its SL_HIT (clearing cooldown) BEFORE 10:08 tick!
    assert call_order.index(("warm", bar_1007.timestamp)) < call_order.index(("update_trades", bar_1007.timestamp))
    assert call_order.index(("update_trades", bar_1007.timestamp)) < call_order.index(("clear_cooldown", None))
    assert call_order.index(("clear_cooldown", None)) < call_order.index(("tick", bar_1008.timestamp))
