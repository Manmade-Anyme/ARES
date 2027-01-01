"""Regression tests for wall-clock polling alignment, Dhan pacing, and T2_TOUCHED alert status."""
from datetime import datetime
import itertools
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import alerts
import fetchers
import main
from fetchers.oi_fetcher import OIFetcher
from models import OHLCVCandle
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


def test_pre_market_sleep_clamps_to_09_15_sharp():
    assert main._pre_market_sleep_seconds(datetime(2026, 12, 17, 9, 14, 0, tzinfo=IST)) == pytest.approx(30.0)
    assert main._pre_market_sleep_seconds(datetime(2026, 12, 17, 9, 14, 48, tzinfo=IST)) == pytest.approx(12.0)
    assert main._pre_market_sleep_seconds(datetime(2026, 12, 17, 9, 15, 0, tzinfo=IST)) == pytest.approx(0.0)


def test_aligned_poll_delay_snaps_back_to_minute_boundary():
    on_time = datetime(2026, 12, 17, 10, 26, 3, tzinfo=IST)
    drifted = datetime(2026, 12, 17, 10, 26, 53, tzinfo=IST)
    assert main._aligned_poll_delay(on_time, 60) == pytest.approx(58.5)
    assert main._aligned_poll_delay(drifted, 60) == pytest.approx(8.5)
    # Short synthetic test intervals stay untouched for harness compatibility.
    assert main._aligned_poll_delay(on_time, 2) == pytest.approx(2.0)


def test_aligned_poll_delay_bounded_same_minute_retry_backoff():
    before_target = datetime(2026, 12, 17, 10, 26, 0, 200_000, tzinfo=IST)
    after_target = datetime(2026, 12, 17, 10, 26, 3, tzinfo=IST)
    late_in_min = datetime(2026, 12, 17, 10, 26, 54, tzinfo=IST)

    assert main._aligned_poll_delay(before_target, 60, retry_attempt=0) == pytest.approx(1.3)
    assert main._aligned_poll_delay(after_target, 60, retry_attempt=0) == pytest.approx(5.0)
    assert main._aligned_poll_delay(after_target, 60, retry_attempt=1) == pytest.approx(10.0)
    assert main._aligned_poll_delay(after_target, 60, retry_attempt=2) == pytest.approx(15.0)
    assert main._aligned_poll_delay(late_in_min, 60, retry_attempt=2) == pytest.approx(7.5)
    # Once per-minute retry budget is exhausted (e.g. market holiday / long outage), wait for :01.5 and reset.
    assert main._aligned_poll_delay(after_target, 60, retry_attempt=3) == pytest.approx(58.5)
    with patch.object(main, "monotonic", return_value=100.0):
        delay, next_attempt = main._cycle_poll_sleep(after_target, 100.0, 60, 3, retrying=True)
    assert delay == pytest.approx(58.5)
    assert next_attempt == 0


def test_dhan_pace_tracker_measures_elapsed_interval():
    assert fetchers.remaining_dhan_pace(1.05, now_mono=100.0) == pytest.approx(0.0)
    fetchers.note_dhan_request(now_mono=100.0)
    assert fetchers.remaining_dhan_pace(1.05, now_mono=100.3) == pytest.approx(0.75)
    assert fetchers.remaining_dhan_pace(1.05, now_mono=101.2) == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_oi_fetcher_paces_after_price_fetch_and_recovers_within_3_attempts():
    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    ok_chain = {
        "status": "success",
        "data": {
            "last_price": 25500.0,
            "oc": {"25500": {"ce": {"security_id": 1001, "last_price": 120.0}, "pe": {"security_id": 1002, "last_price": 110.0}}},
        },
    }
    empty_err = {"status": "failure", "remarks": {"error_code": None, "error_type": None, "error_message": None}, "data": ""}

    with patch("fetchers.oi_fetcher.dhanhq") as mock_dhanhq, \
         patch("fetchers.oi_fetcher.asyncio.sleep", side_effect=fake_sleep), \
         patch("fetchers.oi_fetcher.remaining_dhan_pace", side_effect=[0.9, 0.0, 0.0]):
        client = MagicMock()
        client.option_chain.side_effect = [empty_err, empty_err, ok_chain]
        mock_dhanhq.return_value = client

        atm, rows = await OIFetcher().fetch_chain(25500, "2026-12-24")

    assert atm.spot_price == 25500.0
    assert len(rows) == 1
    assert sleep_calls == pytest.approx([0.9, 1.2, 2.4])


@pytest.mark.asyncio
async def test_run_retries_within_minute_and_snaps_back_to_boundary(monkeypatch):
    c1 = OHLCVCandle(datetime(2026, 12, 17, 10, 6, 0), 25495.0, 25505.0, 25490.0, 25500.0, 1000, 25500.0)
    c2 = OHLCVCandle(datetime(2026, 12, 17, 10, 7, 0), 25500.0, 25508.0, 25492.0, 25502.0, 1000, 25501.0)

    engine = MagicMock(
        candle_buffer=[c1],
        latest_oi_wall_context=None,
        latest_iv_gate_result=None,
        latest_thin_liquidity_result=None,
    )
    engine.tick.return_value = None
    price = MagicMock()
    price.fetch_latest_candle = AsyncMock(side_effect=[c1, c2, c2])
    price.fetch_latest_spot = AsyncMock(return_value=25500.0)
    price.fetch_previous_day_ohlc = AsyncMock(return_value=(25600.0, 25400.0))
    price.fetch_previous_day_context = AsyncMock(return_value=(25600.0, 25400.0, 25450.0))
    price.watch_candles = []

    atm = MagicMock(spot_price=25500.0, ce=MagicMock(iv=12.0, strike=25500), pe=MagicMock(iv=12.5, strike=25500))
    oi = MagicMock(get_nearest_expiry=AsyncMock(return_value="2026-12-24"))
    oi.fetch_chain = AsyncMock(side_effect=[(atm, [{"strike": 25500}]), ValueError("Dhan API Error"), (atm, [{"strike": 25500}])])

    positions = MagicMock(active_trades=[], update_trades=AsyncMock(return_value=[]), flush_pending_trade_updates=AsyncMock(return_value=True),
                          reconcile_completed_candle_exits=AsyncMock(return_value=[]), retry_pending_reference_registrations=AsyncMock())
    dispatcher = MagicMock(on_snapshot=AsyncMock(), on_spot=AsyncMock(), dispatch=AsyncMock())
    collector = MagicMock(snapshot=AsyncMock(), stats={"total_snapshots": 0, "signals_recorded": 0})
    collector.check_table_exists.return_value = False
    predictor = MagicMock()
    predictor.load_model.side_effect = ValueError("no model")
    level_fetcher = MagicMock()
    level_fetcher.build_levels.return_value = []
    outbox = MagicMock(close=AsyncMock())
    quote_service = MagicMock(flush=AsyncMock())
    quote_service.reconcile_selected_contract.return_value = False
    monkeypatch.setattr("quote_service.get_quote_service", lambda: quote_service)

    clock = MagicMock()
    clock.now.side_effect = [
        datetime(2026, 12, 17, 10, 7, 1, 500_000, tzinfo=IST),
        datetime(2026, 12, 17, 10, 8, 1, 500_000, tzinfo=IST),
        datetime(2026, 12, 17, 10, 8, 7, 0, tzinfo=IST),
        datetime(2026, 12, 17, 15, 40, 0, tzinfo=IST),
    ]
    sleeps = []

    async def record_sleep(total_seconds, *args, **kwargs):
        sleeps.append(total_seconds)

    mono_vals = itertools.chain([100.0, 100.1, 200.0, 200.2, 300.0, 300.1], itertools.repeat(400.0))
    settings = MagicMock(poll_interval_seconds=60, tick_exit_check_interval_seconds=1, candle_buffer_size=5, strike_step=50)
    storage = MagicMock(log_signal=AsyncMock(return_value=True))
    feed = MagicMock(is_active=False)

    for name, inst in {
        "AresEngine": engine, "PriceFetcher": price, "OIFetcher": oi,
        "LevelFetcher": level_fetcher, "Storage": storage,
        "PositionManager": positions, "SignalDispatcher": dispatcher,
        "OrderManager": MagicMock(), "MLCollector": collector,
        "TickFeed": feed, "SignalPredictor": predictor, "PredictionLogger": MagicMock(),
    }.items():
        monkeypatch.setattr(main, name, MagicMock(return_value=inst))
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
    assert sleeps == pytest.approx([59.9, 5.0, 54.4], abs=0.01)


def test_t2_touched_discord_alert_displays_t2_touched_status():
    trade = {
        "display_id": "8862",
        "setup_type": "TREND_CONTINUATION",
        "direction": "BULLISH",
        "state": "T1_HIT",
        "entry_price": 25546.30,
        "stop_loss": 25546.30,
        "target_2": 25600.00,
        "market_context": {
            "target_milestones": {
                "t2": {"touched_at": "2026-12-17T05:18:06+00:00", "time_basis": "spot_observation", "target_spot": 25600.0, "spot_points_from_entry": 53.7}
            }
        },
    }
    desc = alerts.format_trade_update_payload(trade, 25600.0, "T2_TOUCHED")["embeds"][0]["description"]
    assert "Target 2 touched! ATR runner remains active." in desc
    assert "⭐ **Status**  : **T2_TOUCHED**" in desc
    assert "**T1_HIT**" not in desc
    assert trade["state"] == "T1_HIT"
