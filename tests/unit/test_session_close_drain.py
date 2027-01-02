"""Exercise no-new-bar monitoring and final-bar draining through the run loop."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

import main
from models import AresSignal, Direction, OHLCVCandle, SetupType


def candle(hour=15, minute=38, day=19):
    return OHLCVCandle(datetime(2026, 10, day, hour, minute), 24000, 24020, 23980, 24000, 100, 24000)


@pytest.fixture
def loop(monkeypatch):
    def install(candles, times, signals=None):
        engine = MagicMock()
        engine.tick.side_effect = signals or [None] * len(candles)
        engine.candle_buffer = []
        price = MagicMock()
        price.fetch_latest_candle = AsyncMock(side_effect=candles)
        price.fetch_latest_spot = AsyncMock(return_value=24000.0)
        price.fetch_previous_day_ohlc = AsyncMock(return_value=(24100.0, 23900.0))
        price.fetch_previous_day_context = AsyncMock(return_value=(24100.0, 23900.0, 24000.0))
        oi = MagicMock()
        oi.get_nearest_expiry = AsyncMock(return_value="2099-01-01")
        oi.fetch_chain = AsyncMock(return_value=(None, []))
        positions = MagicMock()
        positions.update_trades = AsyncMock(return_value=[])
        positions.flush_pending_trade_updates = AsyncMock(return_value=True)
        dispatcher = MagicMock()
        dispatcher.on_snapshot = AsyncMock()
        dispatcher.on_spot = AsyncMock()
        dispatcher.dispatch = AsyncMock()
        collector = MagicMock()
        collector.check_table_exists.return_value = False
        collector.snapshot = AsyncMock()
        collector.stats = {"total_snapshots": 0, "signals_recorded": 0}
        feed = MagicMock(is_active=False)
        settings = MagicMock(poll_interval_seconds=1, tick_exit_check_interval_seconds=1, candle_buffer_size=10)
        level_fetcher = MagicMock()
        clock = MagicMock()
        clock.now.side_effect = times
        storage = MagicMock()
        storage.log_signal = AsyncMock(return_value=True)
        predictor = MagicMock()
        predictor.load_model.side_effect = ValueError("no model")
        errors, sizing, alerts, watches = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
        outbox = MagicMock()
        outbox.close = AsyncMock()
        quote_service = MagicMock()
        quote_service.reconcile_selected_contract.return_value = False
        quote_service.flush = AsyncMock()
        monkeypatch.setattr("quote_service.get_quote_service", lambda: quote_service)
        for name, instance in {
            "AresEngine": engine, "PriceFetcher": price, "OIFetcher": oi,
            "LevelFetcher": level_fetcher, "Storage": storage,
            "PositionManager": positions, "SignalDispatcher": dispatcher,
            "OrderManager": MagicMock(), "MLCollector": collector,
            "TickFeed": feed, "SignalPredictor": predictor, "PredictionLogger": MagicMock(),
        }.items():
            monkeypatch.setattr(main, name, MagicMock(return_value=instance))
        for name, value in {
            "settings": settings, "datetime": clock,
            "_session_now": MagicMock(return_value=times[0]),
            "load_dhan_credentials_from_supabase": MagicMock(),
            "is_expiry_day_from_api": AsyncMock(return_value=False),
            "send_startup_alert": AsyncMock(), "send_error_alert": errors,
            "send_discord": alerts, "process_options_calculation": sizing,
            "dispatch_oi_wall_watch_alerts": watches,
            "initialize_oi_watch_outbox": AsyncMock(return_value=outbox),
            "print_banner": MagicMock(), "format_signal_console": MagicMock(),
        }.items():
            monkeypatch.setattr(main, name, value)
        monkeypatch.setattr(main.asyncio, "sleep", AsyncMock())
        return SimpleNamespace(**locals())
    return install


@pytest.mark.asyncio
async def test_final_bar_reaches_detector_snapshot_and_intrabar_exits(loop):
    first, final = candle(), candle(minute=39)
    ctx = loop([first, final], [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)])
    await main.run()
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [first, final]
    assert ctx.collector.snapshot.call_args.kwargs["candle"] is final
    ctx.positions.update_trades.assert_awaited_with(final.close, candle_high=final.high,
                                                  candle_low=final.low, candle_timestamp=final.timestamp)
    assert ctx.dispatcher.on_snapshot.await_count == 1
    ctx.outbox.close.assert_awaited_once()
    ctx.positions.flush_pending_trade_updates.assert_awaited_once()
    ctx.feed.stop.assert_called()


@pytest.mark.asyncio
async def test_missing_startup_pdc_is_retried_before_regime_and_levels(loop):
    final_candle = candle(hour=10, minute=30)
    ctx = loop(
        [final_candle],
        [datetime(2026, 10, 19, 10, 31), datetime(2026, 10, 19, 15, 40)],
    )
    ctx.price.fetch_previous_day_context.side_effect = [
        (24100.0, 23900.0, None),
        (24200.0, 24000.0, 24150.0),
    ]

    await main.run()

    assert ctx.price.fetch_previous_day_context.await_count == 2
    ctx.level_fetcher.set_previous_day_levels.assert_has_calls([
        call(high=24100.0, low=23900.0),
        call(high=24200.0, low=24000.0),
    ])
    ctx.level_fetcher.build_levels.assert_called_once()
    level_calls = [entry[0] for entry in ctx.level_fetcher.mock_calls]
    assert level_calls.index("set_previous_day_levels") < level_calls.index("build_levels")
    ctx.engine.tick.assert_called_once()
    assert ctx.engine.tick.call_args.args[-3:] == (24200.0, 24000.0, 24150.0)


@pytest.mark.asyncio
async def test_failed_previous_day_context_retry_keeps_pdc_missing(loop):
    final_candle = candle(hour=10, minute=30)
    ctx = loop(
        [final_candle],
        [datetime(2026, 10, 19, 10, 31), datetime(2026, 10, 19, 15, 40)],
    )
    ctx.price.fetch_previous_day_context.side_effect = [
        (24100.0, 23900.0, None),
        RuntimeError("previous-day context unavailable"),
    ]

    await main.run()

    assert ctx.price.fetch_previous_day_context.await_count == 2
    ctx.engine.tick.assert_called_once()
    assert ctx.engine.tick.call_args.args[-1] is None


@pytest.mark.asyncio
async def test_final_bar_drains_delayed_t2_alert_exit_alert_and_write(loop, monkeypatch):
    from position_manager import PositionManager

    first, final = candle(), candle(minute=39)
    ctx = loop([first, final], [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)])
    manager = object.__new__(PositionManager)
    manager._trade_writes = {}
    manager._trade_alerts = {}
    sent = []
    persisted = []
    release = asyncio.Event()

    async def delayed_alert(trade, price, kind):
        if kind == "T2_TOUCHED":
            asyncio.get_running_loop().call_soon(release.set)
            await release.wait()
        sent.append((kind, trade["state"]))

    monkeypatch.setattr("position_manager.send_trade_update", delayed_alert)
    ctx.positions.flush_pending_trade_updates = manager.flush_pending_trade_updates

    async def record_final(spot, **kwargs):
        if kwargs.get("candle_timestamp") == final.timestamp:
            trade = {"id": "final", "state": "T1_HIT"}
            manager._queue_trade_write("final", lambda: persisted.append("saved"))
            manager._queue_trade_alert(trade, 24100, "T2_TOUCHED")
            trade["state"] = "CLOSED"
            manager._queue_trade_alert(trade, 24000, "ATR_SL_HIT")
        return []

    ctx.positions.update_trades.side_effect = record_final
    await main.run()

    assert persisted == ["saved"]
    assert sent == [("T2_TOUCHED", "T1_HIT"), ("ATR_SL_HIT", "CLOSED")]
    assert not manager._trade_writes and not manager._trade_alerts
    ctx.feed.stop.assert_called()


@pytest.mark.asyncio
async def test_final_candidate_is_analysis_without_sizing_or_new_order(loop):
    signal = AresSignal(SetupType.TREND_CONTINUATION, Direction.BULLISH, 24000,
                        23990, 24020, 24040, "MEDIUM", [],
                        datetime(2026, 10, 19, 15, 39), 24000, "CE")
    ctx = loop([candle(), candle(minute=39)],
               [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)], [None, signal])
    await main.run()
    assert signal.options_sizing_status == "SESSION_CLOSED"
    assert signal.trade_binding_status == "SESSION_CLOSED"
    assert signal.suggested_lots == 0 and signal.bracket is None
    assert signal.market_context["options_sizing"]["rejection_reason"] == "SESSION_CLOSED"
    assert any("analysis" in reason.lower() and "closed" in reason.lower() for reason in signal.reasons)
    ctx.storage.log_signal.assert_awaited_once_with(signal, 24000)
    ctx.sizing.assert_not_awaited()
    ctx.dispatcher.dispatch.assert_not_awaited()
    ctx.alerts.assert_not_awaited()
    assert ctx.collector.snapshot.call_args.kwargs["signal"] is signal
    assert ctx.watches.await_count == 2  # Normal poll plus terminal cleanup.


@pytest.mark.parametrize("final", [None, ValueError("provider malformed"), candle(), candle(hour=9, minute=15), candle(minute=39, day=16)])
@pytest.mark.asyncio
async def test_final_attempt_is_bounded_and_ignores_unavailable_or_stale_bar(loop, final):
    ctx = loop([candle(), final], [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)])
    await main.run()
    assert ctx.price.fetch_latest_candle.await_count == 2
    assert ctx.engine.tick.call_count == 1
    ctx.outbox.close.assert_awaited_once()
    ctx.feed.stop.assert_called()


@pytest.mark.parametrize("at", [
    datetime(2026, 10, 19, 15, 40),
    datetime(2026, 10, 19, 16),
    datetime(2026, 11, 6, 15, 40),  # Friday weekly-report day
    datetime(2026, 11, 30, 15, 40),  # Last trading day of the month
])
@pytest.mark.asyncio
async def test_after_hours_cold_start_never_replays_session_or_sends_reports(loop, at, monkeypatch):
    ctx = loop([], [at])
    ensure_reports = AsyncMock()
    monkeypatch.setattr(main, "_ensure_performance_reports_sent", ensure_reports)
    await main.run()
    ctx.price.fetch_latest_candle.assert_not_awaited()
    ctx.engine.tick.assert_not_called()
    ensure_reports.assert_not_awaited()
    ctx.outbox.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_fallback_sends_reports_after_observing_todays_session(loop, monkeypatch):
    final_candle = OHLCVCandle(datetime(2026, 11, 6, 15, 39), 24000, 24020, 23980, 24000, 100, 24000)
    ctx = loop(
        [final_candle],
        [datetime(2026, 11, 6, 15, 39), datetime(2026, 11, 6, 15, 40)],
    )
    ensure_reports = AsyncMock()
    monkeypatch.setattr(main, "_ensure_performance_reports_sent", ensure_reports)
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 11, 6, 15, 40))

    await main.run()

    ensure_reports.assert_awaited_once_with(
        ctx.storage.supabase, datetime(2026, 11, 6, 15, 40),
        {"weekly": False, "monthly": False}, client_lock=ctx.storage._client_lock(),
    )


@pytest.mark.asyncio
async def test_report_fallback_runs_even_when_shutdown_drain_fails(loop, monkeypatch):
    final_candle = OHLCVCandle(datetime(2026, 11, 6, 15, 39), 24000, 24020, 23980, 24000, 100, 24000)
    ctx = loop(
        [final_candle],
        [datetime(2026, 11, 6, 15, 37), datetime(2026, 11, 6, 15, 40)],
    )
    ctx.positions.flush_pending_trade_updates.side_effect = RuntimeError("trade drain failed")
    ensure_reports = AsyncMock()
    monkeypatch.setattr(main, "_ensure_performance_reports_sent", ensure_reports)
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 11, 6, 15, 40))

    await main.run()

    assert ensure_reports.await_count == 1
    ensure_reports.assert_awaited_with(
        ctx.storage.supabase, datetime(2026, 11, 6, 15, 40),
        {"weekly": False, "monthly": False},
        client_lock=ctx.storage._client_lock(),
    )
    ctx.feed.stop.assert_called()


@pytest.mark.asyncio
async def test_close_report_waits_for_drain_and_uses_fresh_cutoff(loop, monkeypatch):
    start = datetime(2026, 11, 6, 15, 37)
    closed = datetime(2026, 11, 6, 15, 41)
    drained_at = datetime(2026, 11, 6, 15, 42)
    ctx = loop([None], [start, closed])
    monkeypatch.setattr(main, "_session_now", lambda: drained_at)

    async def send(supabase, now, report_sent, *, client_lock=None):
        ctx.positions.flush_pending_trade_updates.assert_awaited_once()
        ctx.feed.stop.assert_not_called()
        assert now == drained_at
        assert report_sent == {"weekly": False, "monthly": False}
        assert client_lock is ctx.storage._client_lock()

    reports = AsyncMock(side_effect=send)
    monkeypatch.setattr(main, "_ensure_performance_reports_sent", reports)
    await main.run()
    reports.assert_awaited_once_with(
        ctx.storage.supabase, drained_at, {"weekly": False, "monthly": False},
        client_lock=ctx.storage._client_lock(),
    )
    ctx.feed.stop.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_fallback_uses_fresh_date_for_session_guard(loop, monkeypatch):
    start = datetime(2026, 11, 6, 15, 37)
    ctx = loop([None], [start, datetime(2026, 11, 6, 15, 41)])
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 11, 7, 0, 1))
    reports = AsyncMock()
    monkeypatch.setattr(main, "_ensure_performance_reports_sent", reports)
    await main.run()
    reports.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_session_drains_before_early_report(loop, monkeypatch):
    now = datetime(2026, 11, 6, 14, 58)
    ctx = loop([None], [now])
    monkeypatch.setattr(main, "_sleep_with_tick_exits", AsyncMock(side_effect=asyncio.CancelledError))

    async def report(supabase, report_time, report_sent, *, client_lock=None):
        ctx.positions.flush_pending_trade_updates.assert_awaited_once()
        ctx.feed.stop.assert_not_called()
        assert report_sent == {"weekly": False, "monthly": False}
        assert client_lock is ctx.storage._client_lock()

    reports = AsyncMock(side_effect=report)
    monkeypatch.setattr(main, "_ensure_performance_reports_sent", reports)
    with pytest.raises(asyncio.CancelledError):
        await main.run()
    reports.assert_awaited_once_with(
        ctx.storage.supabase, now, {"weekly": False, "monthly": False},
        client_lock=ctx.storage._client_lock(),
    )
    ctx.feed.stop.assert_called_once()


@pytest.mark.asyncio
async def test_rest_exit_runs_while_monthly_report_pending_and_shutdown_retries_only_monthly(loop, monkeypatch):
    now = datetime(2026, 10, 30, 15, 39)
    ctx = loop([None], [now, now.replace(minute=41)])
    monkeypatch.setattr(main, "is_last_trading_day_of_month", lambda _: True)
    monthly_started = asyncio.Event()
    monthly_cancelled = asyncio.Event()
    exit_checked_during_report = asyncio.Event()

    async def send_report(_db, _time, period, **kwargs):
        if period == "monthly" and not monthly_started.is_set():
            monthly_started.set()
            try:
                await asyncio.Future()
            finally:
                monthly_cancelled.set()
        return True

    async def check_exit(spot):
        await monthly_started.wait()
        if not monthly_cancelled.is_set():
            exit_checked_during_report.set()
        return [("trade", "SL_HIT")]

    send = AsyncMock(side_effect=send_report)
    ctx.positions.update_trades.side_effect = check_exit
    monkeypatch.setattr(main, "send_performance_report", send)

    await asyncio.wait_for(main.run(), timeout=3)

    ctx.positions.update_trades.assert_awaited_once_with(24000.0)
    assert exit_checked_during_report.is_set()
    assert monthly_cancelled.is_set()
    assert [entry.args[2] for entry in send.await_args_list] == ["weekly", "monthly", "monthly"]
    ctx.feed.stop.assert_called_once()


@pytest.mark.asyncio
async def test_no_new_bar_gets_fresh_rest_exit_and_option_quote_without_detector(loop):
    ctx = loop([None], [datetime(2026, 10, 19, 10), datetime(2026, 10, 19, 15, 40)])
    await main.run()
    ctx.price.fetch_latest_spot.assert_awaited_once()
    ctx.positions.update_trades.assert_awaited_once_with(24000.0)
    ctx.dispatcher.on_snapshot.assert_awaited_once_with([], 24000.0)
    ctx.engine.tick.assert_not_called()
    ctx.collector.snapshot.assert_not_called()


@pytest.mark.asyncio
async def test_rest_exit_survives_chain_failure_and_keeps_cooldown(loop):
    ctx = loop([None], [datetime(2026, 10, 19, 10), datetime(2026, 10, 19, 15, 40)])
    ctx.price.fetch_latest_spot.return_value = 23989.0
    ctx.positions.update_trades.return_value = [("trade", "SL_HIT")]
    async def unavailable(*args, **kwargs):
        ctx.positions.update_trades.assert_awaited_once_with(23989.0)
        raise ValueError("option chain unavailable")
    ctx.oi.fetch_chain.side_effect = unavailable
    await main.run()
    ctx.positions.update_trades.assert_awaited_once_with(23989.0)
    ctx.engine.clear_cooldown.assert_not_called()
    ctx.dispatcher.on_spot.assert_awaited_once_with(23989.0)
    ctx.dispatcher.on_snapshot.assert_not_awaited()
    ctx.engine.tick.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_crossing_close_never_fills_pending_quote_or_enters(loop, monkeypatch):
    signal = AresSignal(SetupType.TREND_CONTINUATION, Direction.BULLISH, 24000,
                        23990, 24020, 24040, "MEDIUM", [],
                        datetime(2026, 10, 19, 15, 39), 24000, "CE")
    ctx = loop([candle(minute=39)],
               [datetime(2026, 10, 19, 15, 39, 59), datetime(2026, 10, 19, 15, 40)], [signal])
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 10, 19, 15, 40))
    await main.run()
    assert signal.trade_binding_status == "SESSION_CLOSED"
    ctx.sizing.assert_not_awaited()
    ctx.dispatcher.on_snapshot.assert_not_awaited()
    ctx.dispatcher.dispatch.assert_not_awaited()
    ctx.alerts.assert_not_awaited()
    ctx.positions.update_trades.assert_awaited_once()


@pytest.mark.asyncio
async def test_final_chain_failure_keeps_final_candle_exit_checks(loop):
    ctx = loop([candle(), candle(minute=39)],
               [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)])
    ctx.oi.fetch_chain.side_effect = [(None, []), ValueError("chain unavailable")]
    await main.run()
    final = candle(minute=39)
    ctx.positions.update_trades.assert_awaited_with(final.close, candle_high=final.high,
                                                  candle_low=final.low, candle_timestamp=final.timestamp)
    ctx.outbox.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_hanging_final_fetch_is_cancelled_and_cleanup_still_runs(loop, monkeypatch):
    import asyncio
    ctx = loop([candle()], [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)])
    cancelled = []
    calls = []
    async def fetch(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            return candle()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    ctx.price.fetch_latest_candle.side_effect = fetch
    original_wait_for = asyncio.wait_for
    async def short_wait_for(awaitable, timeout):
        return await original_wait_for(awaitable, timeout=.01)
    monkeypatch.setattr(main.asyncio, "wait_for", short_wait_for)
    await main.run()
    assert calls == [True, True] and cancelled == [True]
    assert ctx.engine.tick.call_count == 1
    ctx.outbox.close.assert_awaited_once()
    ctx.feed.stop.assert_called()


@pytest.mark.asyncio
async def test_normal_session_samebar_retry_after_chain_failure(loop):
    c10 = candle(hour=10, minute=0)
    ctx = loop([], [
        datetime(2026, 10, 19, 10, 0),
        datetime(2026, 10, 19, 10, 1),
        datetime(2026, 10, 19, 15, 40),
    ])
    # Mimic actual fetcher dedup behavior
    last_acked = None
    async def fetch_dedup(auto_ack=True):
        nonlocal last_acked
        if last_acked is not None and c10.timestamp <= last_acked:
            return None
        if auto_ack:
            last_acked = c10.timestamp
        return c10

    def ack(c):
        nonlocal last_acked
        if c is not None:
            ts = getattr(c, "timestamp", c)
            if last_acked is None or ts > last_acked:
                last_acked = ts

    ctx.price.fetch_latest_candle.side_effect = fetch_dedup
    ctx.price.acknowledge_candle.side_effect = ack
    ctx.engine.tick.side_effect = None
    ctx.engine.tick.return_value = None

    # Chain fails on first poll, succeeds on second poll
    ctx.oi.fetch_chain.side_effect = [
        RuntimeError("transient option chain outage"),
        (None, []),
    ]

    await main.run()

    # Engine tick must be called exactly once for c10 after retry
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [c10]
    assert last_acked == c10.timestamp


@pytest.mark.asyncio
async def test_cross_close_1539_chain_failure_followed_by_successful_final_drain(loop):
    c28 = candle(minute=38)
    c29 = candle(minute=39)
    ctx = loop([], [
        datetime(2026, 10, 19, 15, 38),
        datetime(2026, 10, 19, 15, 39, 30),
        datetime(2026, 10, 19, 15, 40, 5),
    ])
    provider_candles = [c28, c29, c29]
    poll_idx = 0
    last_acked = None

    async def fetch_dedup(auto_ack=True):
        nonlocal poll_idx, last_acked
        if poll_idx >= len(provider_candles):
            return None
        c = provider_candles[poll_idx]
        poll_idx += 1
        if last_acked is not None and c.timestamp <= last_acked:
            return None
        if auto_ack:
            last_acked = c.timestamp
        return c

    def ack(c):
        nonlocal last_acked
        if c is not None:
            ts = getattr(c, "timestamp", c)
            if last_acked is None or ts > last_acked:
                last_acked = ts

    ctx.price.fetch_latest_candle.side_effect = fetch_dedup
    ctx.price.acknowledge_candle.side_effect = ack

    # Poll 1 (15:28) succeeds.
    # Poll 2 (15:29:30) chain fails.
    # Poll 3 (15:30:05 final drain) chain succeeds.
    ctx.oi.fetch_chain.side_effect = [
        (None, []),
        RuntimeError("chain failure at 15:29 across close"),
        (None, []),
    ]

    signal = AresSignal(
        SetupType.TREND_CONTINUATION, Direction.BULLISH, 24000,
        23990, 24020, 24040, "MEDIUM", [],
        datetime(2026, 10, 19, 15, 39), 24000, "CE",
    )
    ctx.engine.tick.side_effect = [None, signal]

    await main.run()

    # Both c28 and c29 must reach engine.tick
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [c28, c29]
    # Final protective wick exits must be checked for 15:29
    ctx.positions.update_trades.assert_any_await(
        c29.close, candle_high=c29.high, candle_low=c29.low, candle_timestamp=c29.timestamp
    )
    # No after-close entry
    assert signal.trade_binding_status == "SESSION_CLOSED"
    ctx.dispatcher.dispatch.assert_not_awaited()
    assert last_acked == c29.timestamp


@pytest.mark.asyncio
async def test_post_engine_failure_does_not_repeat_engine_tick(loop):
    c10 = candle(hour=10, minute=0)
    ctx = loop([], [
        datetime(2026, 10, 19, 10, 0),
        datetime(2026, 10, 19, 10, 1),
        datetime(2026, 10, 19, 15, 40),
    ])
    last_acked = None
    async def fetch_dedup(auto_ack=True):
        nonlocal last_acked
        if last_acked is not None and c10.timestamp <= last_acked:
            return None
        if auto_ack:
            last_acked = c10.timestamp
        return c10

    def ack(c):
        nonlocal last_acked
        if c is not None:
            ts = getattr(c, "timestamp", c)
            if last_acked is None or ts > last_acked:
                last_acked = ts

    ctx.price.fetch_latest_candle.side_effect = fetch_dedup
    ctx.price.acknowledge_candle.side_effect = ack

    # Signal produced, but storage raises error after engine.tick
    signal = AresSignal(
        SetupType.TREND_CONTINUATION, Direction.BULLISH, 24000,
        23990, 24020, 24040, "MEDIUM", [],
        datetime(2026, 10, 19, 10, 0), 24000, "CE",
    )
    ctx.engine.tick.side_effect = [signal, None]
    ctx.storage.log_signal.side_effect = RuntimeError("post-engine persistence explosion")

    await main.run()

    # Engine tick called only once; subsequent cycle does not duplicate engine tick
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [c10]


@pytest.mark.asyncio
async def test_final_snapshot_completed_before_run_returns_causal(loop, monkeypatch):
    first, final = candle(minute=38), candle(minute=39)
    ctx = loop([first, final], [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)])
    monkeypatch.setattr(main, "initialize_oi_watch_outbox", AsyncMock(return_value=None))
    completed = []

    async def yielding_snapshot(*args, **kwargs):
        future = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(future.set_result, None)
        await future
        completed.append(kwargs["candle"].timestamp)

    def check_final_completed_at_stop():
        assert final.timestamp in completed

    ctx.collector.snapshot.side_effect = yielding_snapshot
    ctx.feed.stop.side_effect = check_final_completed_at_stop
    await main.run()
    assert final.timestamp in completed
    final_call = [call for call in ctx.collector.snapshot.call_args_list
                  if call.kwargs["candle"].timestamp == final.timestamp]
    assert len(final_call) == 1
    assert final_call[0].kwargs["wait_for_completion"] is True


@pytest.mark.asyncio
async def test_snapshot_completed_on_fresh_clock_crossing_close_causal(loop, monkeypatch):
    final = candle(minute=39)
    ctx = loop([final], [datetime(2026, 10, 19, 15, 39, 59), datetime(2026, 10, 19, 15, 40, 2)])
    monkeypatch.setattr(main, "initialize_oi_watch_outbox", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 10, 19, 15, 40, 2))
    completed = []

    async def yielding_snapshot(*args, **kwargs):
        future = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(future.set_result, None)
        await future
        completed.append(kwargs["candle"].timestamp)

    def check_final_completed_at_stop():
        assert completed == [final.timestamp]

    ctx.collector.snapshot.side_effect = yielding_snapshot
    ctx.feed.stop.side_effect = check_final_completed_at_stop
    await main.run()
    assert completed == [final.timestamp]
    assert ctx.collector.snapshot.call_args.kwargs["wait_for_completion"] is True


@pytest.mark.asyncio
async def test_rest_poll_updates_real_pending_paper_order_without_new_detector_bar(loop, monkeypatch):
    from execution.order_manager import OrderManager
    from execution.signal_dispatch import SignalDispatcher
    from models import OptionGreeks, OptionOrderBracket
    signal = AresSignal(SetupType.TREND_CONTINUATION, Direction.BULLISH, 24000,
                        23990, 24020, 24040, "MEDIUM", [],
                        datetime(2026, 10, 19, 10), 24000, "CE")
    signal.bracket = OptionOrderBracket(
        security_id="123", expiry_date="2099-01-01", strike=24000, option_type="CE",
        entry_limit=100, synthetic_spot_sl=23990, catastrophic_opt_sl=95,
        target_1=110, target_2=120, lots=1, greeks=OptionGreeks(.5, .001, -10, 2, 15),
        is_valid=True, signal_id=signal.id, spot_entry=24000,
        spot_target_1=24020, spot_target_2=24040,
    )
    def chain(ask):
        return [{"strike": 24000, "expiry_date": "2099-01-01", "ce_security_id": "123",
                 "ce_ask": ask, "ce_bid": ask - .05, "underlying_spot": 24000}]
    ctx = loop([None], [datetime(2026, 10, 19, 10), datetime(2026, 10, 19, 15, 40)])
    ctx.positions.find_duplicate_trade.return_value = False
    ctx.positions.active_trades = []
    ctx.positions.add_trade = AsyncMock(return_value=("pending-trade", "BOUND"))
    ctx.positions.sync_execution = AsyncMock(return_value=True)
    dispatcher = SignalDispatcher(OrderManager(), ctx.positions)
    await dispatcher.dispatch(signal, 24000, chain(101))
    ctx.positions.add_trade.assert_not_awaited()
    monkeypatch.setattr(main, "SignalDispatcher", MagicMock(return_value=dispatcher))
    ctx.oi.fetch_chain.return_value = (None, chain(99.95))
    await main.run()
    assert signal.trade_id == "pending-trade"
    ctx.positions.add_trade.assert_awaited_once_with(signal, 24000, atm=None)
    ctx.engine.tick.assert_not_called()
    ctx.collector.snapshot.assert_not_called()


@pytest.mark.asyncio
async def test_outbox_close_failure_still_stops_tick_feed(loop):
    ctx = loop([], [datetime(2026, 10, 19, 15, 40)])
    ctx.outbox.close.side_effect = RuntimeError("outbox close failed")
    with pytest.raises(RuntimeError, match="outbox close failed"):
        await main.run()
    ctx.feed.stop.assert_called_once()


@pytest.mark.asyncio
async def test_terminal_watch_failure_still_closes_outbox_and_stops_feed(loop):
    ctx = loop([candle(), candle(minute=39)],
               [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 19, 15, 40)])
    ctx.watches.side_effect = [None, RuntimeError("terminal watch cleanup failed")]
    with pytest.raises(RuntimeError, match="terminal watch cleanup failed"):
        await main.run()
    ctx.outbox.close.assert_awaited_once()
    ctx.feed.stop.assert_called_once()


@pytest.mark.asyncio
async def test_prior_bar_request_crossing_close_drains_final_bar_without_poll_sleep(loop, monkeypatch):
    first, final = candle(), candle(minute=39)
    ctx = loop([first, final], [datetime(2026, 10, 19, 15, 39, 59), datetime(2026, 10, 19, 15, 40, 2)])
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 10, 19, 15, 40, 2))
    await main.run()
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [first, final]
    main.asyncio.sleep.assert_not_awaited()
    ctx.dispatcher.on_snapshot.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_real_engine_failure_never_appends_same_candle_twice(loop, monkeypatch):
    from datetime import timezone
    from unittest.mock import patch
    from engine import AresEngine
    from fetchers.price_fetcher import PriceFetcher

    with patch("fetchers.price_fetcher.dhanhq"):
        real_price = PriceFetcher()
    real_price.dhan.intraday_minute_data.return_value = {
        "status": "success", "data": {
            "timestamp": ["2026-10-19 11:33:00"], "open": [24000],
            "high": [24020], "low": [23980], "close": [24000], "volume": [100],
        },
    }
    real_price.fetch_previous_day_ohlc = AsyncMock(return_value=(24100, 23900))
    real_price.fetch_latest_spot = AsyncMock(return_value=24000)
    real_engine = AresEngine()
    ctx = loop([], [datetime(2026, 10, 19, 11, 34), datetime(2026, 10, 19, 11, 35),
                    datetime(2026, 10, 19, 15, 40)])
    monkeypatch.setattr(main, "PriceFetcher", lambda: real_price)
    monkeypatch.setattr(main, "AresEngine", lambda: real_engine)
    # The real engine appends the candle, then missing ATM data raises at the
    # detector boundary. Retrying would mutate its actual rolling buffer twice.
    ctx.oi.fetch_chain.return_value = (None, [])
    with patch("fetchers.price_fetcher.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 10, 19, 6, 5, tzinfo=timezone.utc)
        await main.run()
        assert [bar.timestamp for bar in real_engine.candle_buffer] == [datetime(2026, 10, 19, 11, 33)]
        assert await real_price.fetch_latest_candle(auto_ack=False) is None


@pytest.mark.asyncio
async def test_chain_failure_crossing_close_drains_without_second_poll_sleep(loop, monkeypatch):
    first, final = candle(minute=38), candle(minute=39)
    ctx = loop([first, final, final], [datetime(2026, 10, 19, 15, 39),
                                    datetime(2026, 10, 19, 15, 39, 59),
                                    datetime(2026, 10, 19, 15, 40, 2)])
    ctx.settings.poll_interval_seconds = 60
    current = [datetime(2026, 10, 19, 15, 39)]
    monkeypatch.setattr(main, "_session_now", lambda: current[0])
    calls = []

    async def chain_with_crossing_failure(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            current[0] = datetime(2026, 10, 19, 15, 40, 2)
            raise RuntimeError("chain request crossed market close")
        return None, []

    ctx.oi.fetch_chain.side_effect = chain_with_crossing_failure
    await main.run()
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [first, final]
    main.asyncio.sleep.assert_awaited_once_with(60)
    ctx.positions.update_trades.assert_any_await(final.close, candle_high=final.high,
                                               candle_low=final.low, candle_timestamp=final.timestamp)


@pytest.mark.parametrize("failure_at", ["expiry", "chain", "levels"])
@pytest.mark.asyncio
async def test_first_preclose_preparation_failure_still_drains_final_bar(loop, monkeypatch, failure_at):
    first, final = candle(minute=38), candle(minute=39)
    start, closed = datetime(2026, 10, 19, 15, 39, 59), datetime(2026, 10, 19, 15, 40, 2)
    signal = AresSignal(SetupType.TREND_CONTINUATION, Direction.BULLISH, 24000,
                        23990, 24020, 24040, "MEDIUM", [],
                        final.timestamp, 24000, "CE")
    ctx = loop([first, final], [start, closed], [signal])
    current = [start]
    monkeypatch.setattr(main, "_session_now", lambda: current[0])
    calls = []
    snapshot_times = []

    async def record_pending_snapshot(*args, **kwargs):
        snapshot_times.append(current[0])

    ctx.dispatcher.on_snapshot.side_effect = record_pending_snapshot

    def prepare(value):
        calls.append(True)
        if len(calls) == 1:
            current[0] = closed
            raise RuntimeError(f"first {failure_at} request crossed close")
        return value

    if failure_at == "expiry":
        async def expiry():
            return prepare("2099-01-01")
        ctx.oi.get_nearest_expiry.side_effect = expiry
    elif failure_at == "chain":
        async def chain(*args, **kwargs):
            return prepare((None, []))
        ctx.oi.fetch_chain.side_effect = chain
    else:
        main.LevelFetcher.return_value.build_levels.side_effect = lambda **kwargs: prepare([])

    await main.run()
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [final]
    assert ctx.price.fetch_latest_candle.await_count == 2
    ctx.positions.update_trades.assert_awaited_once_with(final.close, candle_high=final.high,
                                                        candle_low=final.low, candle_timestamp=final.timestamp)
    assert ctx.collector.snapshot.call_args.kwargs["candle"] is final
    assert ctx.collector.snapshot.call_args.kwargs["wait_for_completion"] is True
    assert all(at < closed.replace(second=0) for at in snapshot_times)
    assert signal.trade_binding_status == "SESSION_CLOSED"
    ctx.sizing.assert_not_awaited()
    ctx.dispatcher.dispatch.assert_not_awaited()
    ctx.alerts.assert_not_awaited()
    main.asyncio.sleep.assert_not_awaited()


@pytest.mark.parametrize("unavailable", ["none", "error", "auth"])
@pytest.mark.asyncio
async def test_first_preclose_price_poll_without_data_still_drains_final_bar(loop, monkeypatch, unavailable):
    final = candle(minute=39)
    start, closed = datetime(2026, 10, 19, 15, 39, 59), datetime(2026, 10, 19, 15, 40, 2)
    ctx = loop([None, final], [start, closed])
    current = [start]
    monkeypatch.setattr(main, "_session_now", lambda: current[0])
    calls = []

    async def price(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            current[0] = closed
            if unavailable == "error":
                raise RuntimeError("first price request crossed close")
            if unavailable == "auth":
                raise RuntimeError("401 authentication request crossed close")
            return None
        return final

    ctx.price.fetch_latest_candle.side_effect = price
    if unavailable == "auth":
        monkeypatch.setattr("dhanhq.DhanContext", MagicMock())
        monkeypatch.setattr("dhanhq.dhanhq", MagicMock())
    await main.run()
    assert calls == [True, True]
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == [final]
    ctx.positions.update_trades.assert_any_await(final.close, candle_high=final.high,
                                               candle_low=final.low, candle_timestamp=final.timestamp)
    assert ctx.collector.snapshot.call_args.kwargs["candle"] is final
    assert ctx.collector.snapshot.call_args.kwargs["wait_for_completion"] is True
    ctx.dispatcher.on_snapshot.assert_not_awaited()
    ctx.dispatcher.dispatch.assert_not_awaited()
    ctx.alerts.assert_not_awaited()
    main.asyncio.sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_prior_day_poll_activity_never_enables_today_final_drain(loop):
    ctx = loop([None], [datetime(2026, 10, 19, 15, 39), datetime(2026, 10, 20, 15, 40)])
    await main.run()
    ctx.price.fetch_latest_candle.assert_awaited_once()
    ctx.engine.tick.assert_not_called()


@pytest.mark.parametrize("path", ["auth", "ordinary", "no_new_bar"])
@pytest.mark.asyncio
async def test_near_close_wait_is_clipped_so_scheduling_overhead_cannot_skip_final_bar(loop, monkeypatch, path):
    from datetime import timedelta
    start = datetime(2026, 10, 19, 15, 39, 58 if path == "auth" else 59)
    first, final = candle(minute=38), candle(minute=39)
    ctx = loop([first, final], [start])
    ctx.settings.poll_interval_seconds = 60
    current = [start]
    sleeps = []
    fetched = []
    ctx.clock.now.side_effect = lambda _tz=None: current[0]
    monkeypatch.setattr(main, "_session_now", lambda: current[0])

    async def price(*args, **kwargs):
        fetched.append(True)
        if len(fetched) == 1:
            if path == "auth":
                current[0] = datetime(2026, 10, 19, 15, 39, 59)
                raise RuntimeError("401 authentication failed before close")
            if path == "no_new_bar":
                return None
            return first
        return final

    async def sleep_with_scheduling_overhead(seconds):
        sleeps.append(seconds)
        current[0] += timedelta(seconds=seconds + 1.1)

    ctx.price.fetch_latest_candle.side_effect = price
    monkeypatch.setattr(main.asyncio, "sleep", sleep_with_scheduling_overhead)
    if path == "auth":
        monkeypatch.setattr("dhanhq.DhanContext", MagicMock())
        monkeypatch.setattr("dhanhq.dhanhq", MagicMock())
    await main.run()
    expected = [first, final] if path == "ordinary" else [final]
    assert [call.args[0] for call in ctx.engine.tick.call_args_list] == expected
    assert sleeps == [1.0]
    assert fetched == [True, True]
    assert ctx.collector.snapshot.call_args.kwargs["candle"] is final
    assert ctx.collector.snapshot.call_args.kwargs["wait_for_completion"] is True
    ctx.positions.update_trades.assert_any_await(final.close, candle_high=final.high,
                                               candle_low=final.low, candle_timestamp=final.timestamp)
    ctx.dispatcher.dispatch.assert_not_awaited()
    ctx.alerts.assert_not_awaited()


@pytest.mark.asyncio
async def test_close_aware_tick_sleep_finishes_protective_callbacks_without_another_delay(loop, monkeypatch):
    from datetime import timedelta
    ctx = loop([], [datetime(2026, 10, 19, 15, 39, 58)])
    ctx.feed.is_active = True
    ctx.feed.get_latest_price.return_value = 24000
    ctx.positions.active_trades = [{"id": "existing"}]
    current = [datetime(2026, 10, 19, 15, 39, 58)]
    sleeps = []
    protected = []
    monkeypatch.setattr(main, "_session_now", lambda: current[0])

    async def sleep(seconds):
        sleeps.append(seconds)
        current[0] += timedelta(seconds=seconds)

    async def pending_update(spot):
        current[0] = datetime(2026, 10, 19, 15, 40, 10)

    async def protect_position(spot, **kwargs):
        protected.append(spot)
        return [("existing", "SL_HIT")]

    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    ctx.dispatcher.on_spot.side_effect = pending_update
    ctx.positions.update_trades.side_effect = protect_position
    await main._sleep_with_tick_exits(60, ctx.feed, ctx.positions, ctx.engine,
                                     ctx.dispatcher, respect_close=True)
    assert sleeps == [1]
    assert protected == [24000]
    ctx.engine.clear_cooldown.assert_not_called()


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.asyncio
async def test_close_aware_daytime_wait_keeps_existing_cadence(loop, monkeypatch, active):
    from datetime import timedelta
    ctx = loop([], [datetime(2026, 10, 19, 10)])
    ctx.feed.is_active = active
    ctx.feed.get_latest_price.return_value = None
    ctx.settings.tick_exit_check_interval_seconds = 2
    current = [datetime(2026, 10, 19, 10)]
    sleeps = []
    monkeypatch.setattr(main, "_session_now", lambda: current[0])

    async def sleep(seconds):
        sleeps.append(seconds)
        current[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    await main._sleep_with_tick_exits(6, ctx.feed, ctx.positions, ctx.engine,
                                     ctx.dispatcher, respect_close=True)
    assert sleeps == ([2, 2, 2] if active else [6])
