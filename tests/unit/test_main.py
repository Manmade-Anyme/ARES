import pytest
"""
Tests for TASK-173 audit P2 item 18: main.py's tick-driven exit sleep helper.

`_sleep_with_tick_exits` replaces the plain 60s `asyncio.sleep` between REST
poll cycles. When the WebSocket TickFeed is active, it wakes every
`tick_exit_check_interval_seconds` to run a tick-driven exit check
(position_manager.update_trades against the latest WS LTP) so SL/T1/T2 hits
are caught between candle closes, not just at the 60s boundary. Falls back
to a single plain sleep when the feed isn't active — zero behavior change
from the pre-TASK-173 loop in that case.
"""
import asyncio
import signal
import subprocess
import sys
import unittest
from datetime import datetime
from unittest.mock import MagicMock, AsyncMock, patch

import main


@pytest.mark.asyncio
async def test_sigterm_cancels_run_once_and_allows_cleanup(monkeypatch):
    loop = asyncio.get_running_loop()
    handlers = {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, callback: handlers.update({sig: callback}))
    remove = MagicMock()
    monkeypatch.setattr(loop, "remove_signal_handler", remove)
    cleanup = []

    async def run(shutdown_started):
        try:
            loop.call_soon(handlers[signal.SIGTERM])
            await asyncio.Event().wait()
        finally:
            shutdown_started.set()
            handlers[signal.SIGTERM]()
            await asyncio.sleep(0)
            cleanup.append("complete")

    monkeypatch.setattr(main, "run", run)
    await main._run_with_sigterm()
    assert cleanup == ["complete"]
    remove.assert_called_once_with(signal.SIGTERM)


@pytest.mark.asyncio
async def test_sigterm_does_not_interrupt_natural_shutdown(monkeypatch):
    loop = asyncio.get_running_loop()
    handlers = {}
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, callback: handlers.update({sig: callback}))
    monkeypatch.setattr(loop, "remove_signal_handler", MagicMock())
    cleanup = []

    async def run(shutdown_started):
        shutdown_started.set()
        loop.call_soon(handlers[signal.SIGTERM])
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        cleanup.append("complete")

    monkeypatch.setattr(main, "run", run)
    await main._run_with_sigterm()
    assert cleanup == ["complete"]


def test_real_sigterm_runs_async_cleanup():
    program = """
import asyncio
import os
import signal
import main

async def fake_run(shutdown_started):
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.Event().wait()
    finally:
        shutdown_started.set()
        await asyncio.sleep(0.01)
        print("cleanup complete", flush=True)

main.run = fake_run
asyncio.run(main._run_with_sigterm())
"""
    result = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert "cleanup complete" in result.stdout


class TestSleepWithTickExits(unittest.IsolatedAsyncioTestCase):

    async def test_signal_snapshot_is_durable_before_cycle_continues(self):
        collector = MagicMock()
        insert_finished = asyncio.get_running_loop().create_future()
        collector.snapshot.return_value = insert_finished

        task = asyncio.create_task(main._record_ml_snapshot(collector, object(), spot=24000.0))
        await asyncio.sleep(0)

        self.assertFalse(task.done())
        insert_finished.set_result(None)
        await task
        collector.snapshot.assert_called_once()

    async def test_non_signal_snapshot_does_not_block_cycle(self):
        collector = MagicMock()
        insert_finished = asyncio.get_running_loop().create_future()
        collector.snapshot.return_value = insert_finished

        await main._record_ml_snapshot(collector, None, spot=24000.0)

        self.assertFalse(insert_finished.done())
        insert_finished.cancel()

    async def test_non_signal_snapshot_with_wait_for_completion_awaits(self):
        collector = MagicMock()
        insert_finished = asyncio.get_running_loop().create_future()
        collector.snapshot.return_value = insert_finished

        task = asyncio.create_task(
            main._record_ml_snapshot(collector, None, wait_for_completion=True, spot=24000.0)
        )
        await asyncio.sleep(0)

        self.assertFalse(task.done())
        insert_finished.set_result(None)
        await task
        collector.snapshot.assert_called_once_with(
            signal=None, wait_for_completion=True, spot=24000.0
        )


    async def test_default_snapshot_accepts_existing_strict_signature(self):
        from types import SimpleNamespace
        recorded = []

        async def snapshot(*, signal, spot):
            recorded.append((signal, spot))

        await main._record_ml_snapshot(SimpleNamespace(snapshot=snapshot), None, spot=24000.0)
        await asyncio.sleep(0)
        self.assertEqual(recorded, [(None, 24000.0)])

    async def test_record_ml_snapshot_catches_exception(self):
        # 1. Sync exception from snapshot() call
        collector = MagicMock()
        collector.snapshot = MagicMock(side_effect=Exception("sync error"))
        with patch("builtins.print") as mock_print:
            await main._record_ml_snapshot(collector, object(), spot=24000.0)
            mock_print.assert_called_with("[-] _record_ml_snapshot failed: sync error")

        # 2. Async exception from awaiting insert_coro
        collector = MagicMock()
        collector.snapshot.return_value = AsyncMock(side_effect=Exception("async error"))()
        with patch("builtins.print") as mock_print:
            await main._record_ml_snapshot(collector, object(), spot=24000.0)
            mock_print.assert_called_with("[-] _record_ml_snapshot failed: async error")

    async def test_inactive_feed_sleeps_once_for_full_duration(self):
        tick_feed = MagicMock()
        tick_feed.is_active = False
        position_manager = MagicMock()
        engine = MagicMock()

        with patch('main.asyncio.sleep', new=AsyncMock()) as mock_sleep:
            await main._sleep_with_tick_exits(60, tick_feed, position_manager, engine)

        mock_sleep.assert_awaited_once_with(60)
        position_manager.update_trades.assert_not_called()

    async def test_active_feed_checks_exits_at_each_interval(self):
        tick_feed = MagicMock()
        tick_feed.is_active = True
        tick_feed.get_latest_price.return_value = 24000.0
        position_manager = MagicMock()
        position_manager.active_trades = [{"id": "t1"}]
        position_manager.update_trades = AsyncMock(return_value=[])
        engine = MagicMock()

        with patch('main.asyncio.sleep', new=AsyncMock()) as mock_sleep, \
             patch('main.settings') as mock_settings:
            mock_settings.tick_exit_check_interval_seconds = 2.0
            await main._sleep_with_tick_exits(6, tick_feed, position_manager, engine)

        self.assertEqual(mock_sleep.await_count, 3)  # 6s / 2s steps
        self.assertEqual(position_manager.update_trades.await_count, 3)
        position_manager.update_trades.assert_awaited_with(24000.0, allow_t2_milestone=False)

    async def test_sl_hit_preserves_engine_cooldown(self):
        tick_feed = MagicMock()
        tick_feed.is_active = True
        tick_feed.get_latest_price.return_value = 23900.0
        position_manager = MagicMock()
        position_manager.active_trades = [{"id": "t1"}]
        position_manager.update_trades = AsyncMock(return_value=[("t1", "SL_HIT")])
        engine = MagicMock()

        with patch('main.asyncio.sleep', new=AsyncMock()), \
             patch('main.settings') as mock_settings:
            mock_settings.tick_exit_check_interval_seconds = 2.0
            await main._sleep_with_tick_exits(2, tick_feed, position_manager, engine)

        position_manager.update_trades.assert_awaited_once()
        engine.clear_cooldown.assert_not_called()

    async def test_skips_update_when_no_active_trades(self):
        tick_feed = MagicMock()
        tick_feed.is_active = True
        tick_feed.get_latest_price.return_value = 24000.0
        position_manager = MagicMock()
        position_manager.active_trades = []
        position_manager.update_trades = AsyncMock(return_value=[])
        engine = MagicMock()

        with patch('main.asyncio.sleep', new=AsyncMock()), \
             patch('main.settings') as mock_settings:
            mock_settings.tick_exit_check_interval_seconds = 2.0
            await main._sleep_with_tick_exits(2, tick_feed, position_manager, engine)

        position_manager.update_trades.assert_not_called()

    async def test_skips_update_when_price_unavailable(self):
        tick_feed = MagicMock()
        tick_feed.is_active = True
        tick_feed.get_latest_price.return_value = None
        position_manager = MagicMock()
        position_manager.active_trades = [{"id": "t1"}]
        position_manager.update_trades = AsyncMock(return_value=[])
        engine = MagicMock()

        with patch('main.asyncio.sleep', new=AsyncMock()), \
             patch('main.settings') as mock_settings:
            mock_settings.tick_exit_check_interval_seconds = 2.0
            await main._sleep_with_tick_exits(2, tick_feed, position_manager, engine)

        position_manager.update_trades.assert_not_called()

    async def test_update_trades_exception_is_caught(self):
        tick_feed = MagicMock()
        tick_feed.is_active = True
        tick_feed.get_latest_price.return_value = 24000.0
        position_manager = MagicMock()
        position_manager.active_trades = [{"id": "t1"}]
        position_manager.update_trades = AsyncMock(side_effect=Exception("db down"))
        engine = MagicMock()

        with patch('main.asyncio.sleep', new=AsyncMock()), \
             patch('main.settings') as mock_settings:
            mock_settings.tick_exit_check_interval_seconds = 2.0
            await main._sleep_with_tick_exits(2, tick_feed, position_manager, engine)  # must not raise

        engine.clear_cooldown.assert_not_called()

    async def test_final_partial_step_is_clamped(self):
        """5s total with a 2s interval steps 2,2,1 -> 3 sleeps summing to 5,
        never overshooting the REST poll cadence."""
        tick_feed = MagicMock()
        tick_feed.is_active = True
        tick_feed.get_latest_price.return_value = 24000.0
        position_manager = MagicMock()
        position_manager.active_trades = [{"id": "t1"}]
        position_manager.update_trades = AsyncMock(return_value=[])
        engine = MagicMock()

        with patch('main.asyncio.sleep', new=AsyncMock()) as mock_sleep, \
             patch('main.settings') as mock_settings:
            mock_settings.tick_exit_check_interval_seconds = 2.0
            await main._sleep_with_tick_exits(5, tick_feed, position_manager, engine)

        called_with = [c.args[0] for c in mock_sleep.await_args_list]
        self.assertEqual(called_with, [2.0, 2.0, 1.0])


    @patch("main.AresEngine")
    @patch("main.PriceFetcher")
    @patch("main.OIFetcher")
    @patch("main.LevelFetcher")
    @patch("main.Storage")
    @patch("main.PositionManager")
    @patch("main.MLCollector")
    @patch("main.TickFeed")
    @patch("main.SignalPredictor")
    @patch("main.is_expiry_day_from_api", return_value=False)
    @patch("main.load_dhan_credentials_from_supabase")
    @patch("main.asyncio.sleep", side_effect=Exception("StopLoop"))
    async def test_main_loop_passes_candle_timestamp(
        self, mock_sleep, mock_load, mock_is_expiry,
        MockPredictor, MockFeed, MockML, MockPM, MockStorage, MockLevel, MockOI, MockPrice, MockEngine
    ):
        pm_instance = MockPM.return_value
        pm_instance.update_trades = AsyncMock(return_value=[])
        pm_instance.flush_pending_trade_updates = AsyncMock(return_value=True)
        
        price_instance = MockPrice.return_value
        import types
        from datetime import datetime, timezone
        fake_candle = types.SimpleNamespace(timestamp=datetime(2026, 9, 1, 10, 5, 0, tzinfo=timezone.utc),
                       open=24000.0, high=24010.0, low=23990.0, close=24000.0, volume=100)
        price_instance.fetch_latest_candle = AsyncMock(return_value=fake_candle)
        
        oi_instance = MockOI.return_value
        oi_instance.get_nearest_expiry = AsyncMock(return_value="2026-09-01")
        mock_atm = MagicMock()
        mock_atm.ce.iv = 15.0
        oi_instance.fetch_chain = AsyncMock(return_value=(mock_atm, MagicMock()))
        
        engine_instance = MockEngine.return_value
        engine_instance.is_cooldown = False
        engine_instance.tick.return_value = None
        
        with patch("main.settings") as mock_settings, \
             patch("main.datetime") as mock_dt:
            
            mock_dt.now.return_value = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
            mock_dt.side_effect = lambda *args, **kw: datetime(*args, **kw)
            
            mock_settings.trading_start_time = "00:00"
            mock_settings.trading_end_time = "23:59"
            mock_settings.system_mode = "LIVE"
            mock_settings.tick_exit_check_interval_seconds = 2.0
            mock_settings.signal_cooldown_minutes = 5.0
            mock_settings.yahoo_symbol = "^NSEI"
            mock_settings.poll_interval_seconds = 60.0
            try:
                await main.run()
            except Exception as e:
                if str(e) != "StopLoop":
                    raise
        
        pm_instance.update_trades.assert_awaited_with(
            24000.0,
            candle_high=24010.0,
            candle_low=23990.0,
            candle_timestamp=fake_candle.timestamp
        )

    @patch("main.AresEngine")
    @patch("main.PriceFetcher")
    @patch("main.OIFetcher")
    @patch("main.LevelFetcher")
    @patch("main.Storage")
    @patch("main.PositionManager")
    @patch("main.MLCollector")
    @patch("main.TickFeed")
    @patch("main.SignalPredictor")
    @patch("main.is_expiry_day_from_api", return_value=False)
    @patch("main.load_dhan_credentials_from_supabase")
    @patch("main.asyncio.sleep", side_effect=Exception("StopLoop"))
    async def test_main_loop_handles_missing_atm_iv(
        self, mock_sleep, mock_load, mock_is_expiry,
        MockPredictor, MockFeed, MockML, MockPM, MockStorage, MockLevel, MockOI, MockPrice, MockEngine
    ):
        pm_instance = MockPM.return_value
        pm_instance.update_trades = AsyncMock(return_value=[])
        pm_instance.flush_pending_trade_updates = AsyncMock(return_value=True)

        price_instance = MockPrice.return_value
        import types
        from datetime import datetime, timezone
        fake_candle = types.SimpleNamespace(
            timestamp=datetime(2026, 9, 1, 10, 5, 0, tzinfo=timezone.utc),
            open=24000.0, high=24010.0, low=23990.0, close=24000.0, volume=100
        )
        price_instance.fetch_latest_candle = AsyncMock(return_value=fake_candle)

        oi_instance = MockOI.return_value
        oi_instance.get_nearest_expiry = AsyncMock(return_value="2026-09-01")
        mock_atm = MagicMock()
        mock_atm.ce.iv = None  # Missing IV from Dhan payload
        oi_instance.fetch_chain = AsyncMock(return_value=(mock_atm, MagicMock()))

        engine_instance = MockEngine.return_value
        engine_instance.is_cooldown = False
        engine_instance.tick.return_value = None

        with patch("main.settings") as mock_settings, \
             patch("main.datetime") as mock_dt:

            mock_dt.now.return_value = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
            mock_dt.side_effect = lambda *args, **kw: datetime(*args, **kw)

            mock_settings.trading_start_time = "00:00"
            mock_settings.trading_end_time = "23:59"
            mock_settings.system_mode = "LIVE"
            mock_settings.tick_exit_check_interval_seconds = 2.0
            mock_settings.signal_cooldown_minutes = 5.0
            mock_settings.yahoo_symbol = "^NSEI"
            mock_settings.poll_interval_seconds = 60.0
            try:
                await main.run()
            except Exception as e:
                if str(e) != "StopLoop":
                    raise

        engine_instance.tick.assert_called_once()
        # Verify iv_change_pct is None when current_iv is None
        call_args = engine_instance.tick.call_args[0]
        # engine.tick(candle, full_chain, atm, iv_change_pct, levels, pdh, pdl)
        self.assertIsNone(call_args[3])


@pytest.mark.asyncio
async def test_selected_option_quote_uses_exact_security_id_when_expiry_differs(monkeypatch):
    from datetime import datetime, timezone

    selected = {
        "expiry": "2026-11-12", "strike": 23400.0,
        "option_type": "PE", "security_id": "53941",
    }
    stamp = datetime.now(timezone.utc).isoformat()
    position_manager = MagicMock()
    position_manager.get_selected_option_contract.return_value = selected
    price_fetcher = MagicMock()
    price_fetcher.fetch_option_observation = AsyncMock(return_value={
        "price": 151.25, "bid": 151.1, "ask": 151.4,
        "observed_at": stamp, "received_at": stamp, "source": "dhan_last_trade",
    })
    quote_service = MagicMock()
    dispatcher = MagicMock()
    dispatcher.on_option_observations = AsyncMock()
    matcher = MagicMock()
    monkeypatch.setattr("quote_service.match_option_quote_from_chain", matcher)

    await main._record_selected_option_quote(
        position_manager, price_fetcher, quote_service, "2026-11-05", [{"nearest": True}],
        dispatcher=dispatcher,
    )

    price_fetcher.fetch_option_observation.assert_awaited_once_with({
        **selected, "exchange_segment": "NSE_FNO",
    })
    matcher.assert_not_called()
    quote_service.reconcile_selected_contract.assert_called_once_with(selected)
    quote_service.record_option_quote.assert_called_once_with(
        selected, 151.25, stamp, source="dhan_last_trade",
    )
    dispatcher.on_option_observations.assert_awaited_once()
    execution_observation = dispatcher.on_option_observations.await_args.args[0][0]
    assert execution_observation["bid"] == 151.1
    assert execution_observation["ask"] == 151.4
    assert execution_observation["contract"] == {**selected, "exchange_segment": "NSE_FNO"}


@pytest.mark.asyncio
async def test_selected_option_quote_skips_unvalidated_contract_mocks(monkeypatch):
    position_manager = MagicMock()
    quote_service = MagicMock()
    price_fetcher = MagicMock()
    price_fetcher.fetch_option_observation = AsyncMock()
    matcher = MagicMock()
    monkeypatch.setattr("quote_service.match_option_quote_from_chain", matcher)

    await main._record_selected_option_quote(
        position_manager, price_fetcher, quote_service, "2026-11-05", []
    )

    quote_service.reconcile_selected_contract.assert_called_once()
    matcher.assert_not_called()
    price_fetcher.fetch_option_observation.assert_not_awaited()
    quote_service.record_option_quote.assert_not_called()


@pytest.mark.asyncio
async def test_selected_option_quote_keeps_nearest_expiry_chain_path(monkeypatch):
    selected = {
        "expiry": "2026-11-05", "strike": 23400.0,
        "option_type": "PE", "security_id": "53941",
    }
    quote = {"price": 148.5, "observed_at": "2026-11-03T04:55:01+00:00"}
    position_manager = MagicMock()
    position_manager.get_selected_option_contract.return_value = selected
    price_fetcher = MagicMock()
    price_fetcher.fetch_option_observation = AsyncMock()
    quote_service = MagicMock()
    matcher = MagicMock(return_value=quote)
    monkeypatch.setattr("quote_service.match_option_quote_from_chain", matcher)
    chain = [{"expiry_date": "2026-11-05"}]

    await main._record_selected_option_quote(
        position_manager, price_fetcher, quote_service, "2026-11-05", chain
    )

    matcher.assert_called_once()
    assert matcher.call_args.args[:2] == (selected, chain)
    price_fetcher.fetch_option_observation.assert_not_awaited()
    quote_service.record_option_quote.assert_called_once_with(
        selected, 148.5, "2026-11-03T04:55:01+00:00", source="dhan_option_chain",
    )


@pytest.mark.asyncio
async def test_selected_option_quote_tolerates_protective_request_priority(monkeypatch):
    from fetchers.price_fetcher import ReferencePriceDeferred

    selected = {
        "expiry": "2026-11-12", "strike": 23400.0,
        "option_type": "PE", "security_id": "53941",
    }
    position_manager = MagicMock()
    position_manager.get_selected_option_contract.return_value = selected
    price_fetcher = MagicMock()
    price_fetcher.fetch_option_observation = AsyncMock(
        side_effect=ReferencePriceDeferred("protective request active")
    )
    quote_service = MagicMock()

    await main._record_selected_option_quote(
        position_manager, price_fetcher, quote_service, "2026-11-05", []
    )

    quote_service.reconcile_selected_contract.assert_called_once_with(selected)
    quote_service.record_option_quote.assert_not_called()


class TestComputeIVChangePct(unittest.TestCase):
    def test_both_none(self):
        iv_change, next_prev = main.compute_iv_change_pct(None, None)
        self.assertIsNone(iv_change)
        self.assertIsNone(next_prev)

    def test_current_none_preserves_prev(self):
        iv_change, next_prev = main.compute_iv_change_pct(None, 14.5)
        self.assertIsNone(iv_change)
        self.assertEqual(next_prev, 14.5)

    def test_prev_none_initializes_to_zero_change(self):
        iv_change, next_prev = main.compute_iv_change_pct(15.0, None)
        self.assertEqual(iv_change, 0.0)
        self.assertEqual(next_prev, 15.0)

    def test_prev_zero_or_negative_returns_zero_change(self):
        iv_change, next_prev = main.compute_iv_change_pct(15.0, 0.0)
        self.assertEqual(iv_change, 0.0)
        self.assertEqual(next_prev, 15.0)

        iv_change_neg, next_prev_neg = main.compute_iv_change_pct(15.0, -1.0)
        self.assertEqual(iv_change_neg, 0.0)
        self.assertEqual(next_prev_neg, 15.0)

    def test_normal_percentage_calculation(self):
        # 15.0 -> 16.5 = +10.0%
        iv_change, next_prev = main.compute_iv_change_pct(16.5, 15.0)
        self.assertAlmostEqual(iv_change, 10.0)
        self.assertEqual(next_prev, 16.5)

        # 15.0 -> 13.5 = -10.0%
        iv_change_down, next_prev_down = main.compute_iv_change_pct(13.5, 15.0)
        self.assertAlmostEqual(iv_change_down, -10.0)
        self.assertEqual(next_prev_down, 13.5)

    def test_strike_roll_reseeds_iv_without_comparing_different_contracts(self):
        iv_change, next_prev = main.compute_iv_change_pct(
            13.8, 14.5, current_strike=24400, prev_strike=24350
        )
        self.assertEqual(iv_change, 0.0)
        self.assertEqual(next_prev, 13.8)

    def test_same_strike_iv_drop_is_preserved(self):
        iv_change, next_prev = main.compute_iv_change_pct(
            14.4, 14.5, current_strike=24400, prev_strike=24400
        )
        self.assertLess(iv_change, 0.0)
        self.assertEqual(next_prev, 14.4)

    def test_missing_strike_identity_reseeds_live_iv_comparison(self):
        iv_change, next_prev = main.compute_iv_change_pct(
            14.4, 14.5, require_strike_match=True
        )
        self.assertEqual(iv_change, 0.0)
        self.assertEqual(next_prev, 14.4)



@pytest.mark.asyncio
@pytest.mark.parametrize('failed', [None, 'spot', 'paper'])
async def test_completed_atr_monitors_both_run_independently(failed):
    positions = MagicMock()
    dispatcher = MagicMock()
    positions.update_atr_trailing = AsyncMock(side_effect=RuntimeError('down') if failed == 'spot' else None)
    dispatcher.on_candles = AsyncMock(side_effect=RuntimeError('down') if failed == 'paper' else None)
    candles = [{'complete': True}]
    await main._monitor_completed_atr(candles, positions, dispatcher)
    positions.update_atr_trailing.assert_awaited_once_with(candles)
    dispatcher.on_candles.assert_awaited_once_with(candles)


@pytest.mark.asyncio
async def test_ensure_performance_reports_sent_delivers_on_friday_when_unsent():
    from datetime import datetime
    now_friday = datetime(2026, 11, 6, 15, 30, 0)
    mock_supabase = MagicMock()
    
    with patch("main.send_performance_report", new_callable=AsyncMock) as mock_send, \
         patch("main.is_last_trading_day_of_month", return_value=False):
        mock_send.return_value = True
        report_sent = {"weekly": False, "monthly": False}
        await main._ensure_performance_reports_sent(mock_supabase, now_friday, report_sent)
        mock_send.assert_awaited_once_with(mock_supabase, now_friday, "weekly")
        assert report_sent == {"weekly": True, "monthly": False}


@pytest.mark.asyncio
async def test_ensure_performance_reports_sent_skips_when_already_sent():
    from datetime import datetime
    now_friday = datetime(2026, 11, 6, 15, 30, 0)
    mock_supabase = MagicMock()
    
    with patch("main.send_performance_report", new_callable=AsyncMock) as mock_send:
        report_sent = {"weekly": True, "monthly": True}
        await main._ensure_performance_reports_sent(mock_supabase, now_friday, report_sent)
        mock_send.assert_not_called()
        assert report_sent == {"weekly": True, "monthly": True}


@pytest.mark.asyncio
async def test_ensure_performance_reports_sent_preserves_weekly_success_on_cancellation():
    now_month_end_friday = datetime(2026, 10, 30, 15, 29)
    report_sent = {"weekly": False, "monthly": False}

    with patch("main.send_performance_report", new_callable=AsyncMock) as mock_send:
        mock_send.side_effect = [True, asyncio.CancelledError()]
        with pytest.raises(asyncio.CancelledError):
            await main._ensure_performance_reports_sent(None, now_month_end_friday, report_sent)

    assert report_sent == {"weekly": True, "monthly": False}


@pytest.mark.asyncio
async def test_run_in_session_report_scheduler_triggers_at_1538(monkeypatch):
    from datetime import datetime
    now_friday_1538 = datetime(2026, 11, 6, 15, 38, 5)
    monkeypatch.setattr(main, "_session_now", lambda: now_friday_1538)
    monkeypatch.setattr(main, "is_last_trading_day_of_month", lambda _: False)

    mock_supabase = MagicMock()
    with patch("main.send_performance_report", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = True
        report_sent = {"weekly": False, "monthly": False}

        await main._run_in_session_report_scheduler(mock_supabase, report_sent)

        mock_send.assert_awaited_once_with(mock_supabase, now_friday_1538, "weekly")
        assert report_sent == {"weekly": True, "monthly": False}


@pytest.mark.asyncio
async def test_run_in_session_report_scheduler_sleeps_until_1538(monkeypatch):
    from datetime import datetime
    times = [
        datetime(2026, 11, 6, 9, 15, 0),
        datetime(2026, 11, 6, 15, 38, 0),
        datetime(2026, 11, 6, 15, 38, 0),
    ]
    monkeypatch.setattr(main, "_session_now", lambda: times.pop(0) if times else datetime(2026, 11, 6, 15, 38, 0))
    monkeypatch.setattr(main, "is_last_trading_day_of_month", lambda _: False)

    mock_sleep = AsyncMock()
    monkeypatch.setattr(main.asyncio, "sleep", mock_sleep)

    mock_supabase = MagicMock()
    with patch("main.send_performance_report", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = True
        report_sent = {"weekly": False, "monthly": False}

        await main._run_in_session_report_scheduler(mock_supabase, report_sent)

        # 15:38:00 - 09:15:00 = 6h 23m = 22,980 seconds
        mock_sleep.assert_awaited_once_with(22980.0)
        mock_send.assert_awaited_once_with(mock_supabase, datetime(2026, 11, 6, 15, 38, 0), "weekly")
        assert report_sent == {"weekly": True, "monthly": False}


@pytest.mark.asyncio
async def test_run_in_session_report_scheduler_exits_after_1540(monkeypatch):
    from datetime import datetime
    now_past_close = datetime(2026, 11, 6, 15, 40, 30)
    monkeypatch.setattr(main, "_session_now", lambda: now_past_close)

    mock_supabase = MagicMock()
    with patch("main.send_performance_report", new_callable=AsyncMock) as mock_send:
        report_sent = {"weekly": False, "monthly": False}
        await main._run_in_session_report_scheduler(mock_supabase, report_sent)
        mock_send.assert_not_called()
        assert report_sent == {"weekly": False, "monthly": False}


def test_tick_feed_is_live_false_when_real_feed_stalled():
    from datetime import datetime, timedelta, timezone
    from fetchers.tick_feed import TickFeed

    feed = TickFeed()
    feed._feed = MagicMock()
    t0 = datetime(2026, 11, 27, 6, 18, 0, tzinfo=timezone.utc)
    with patch.object(feed, "_now_utc", return_value=t0):
        feed._on_ticks(MagicMock(), {"LTP": 25716.95})
    with patch.object(feed, "_now_utc", return_value=t0 + timedelta(seconds=60)):
        assert main._tick_feed_is_live(feed) is False

    # Legacy mock feeds without a boolean has_fresh_ticks stay compatible.
    legacy_mock = MagicMock()
    legacy_mock.is_active = True
    assert main._tick_feed_is_live(legacy_mock) is True


def _patch_run_dependencies(monkeypatch, *, candle_result=None, candle_error=None, feed=None):
    from datetime import datetime
    fixed_now = datetime(2026, 11, 27, 11, 30, 0, tzinfo=main.IST)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FixedDatetime)
    monkeypatch.setattr(main, "_session_now", lambda: fixed_now)
    monkeypatch.setattr(main, "load_dhan_credentials_from_supabase", MagicMock())
    monkeypatch.setattr(main, "is_expiry_day_from_api", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "send_startup_alert", AsyncMock())
    monkeypatch.setattr(main, "send_error_alert", AsyncMock())
    watch_outbox = MagicMock()
    watch_outbox.close = AsyncMock()
    monkeypatch.setattr(main, "initialize_oi_watch_outbox", AsyncMock(return_value=watch_outbox))
    monkeypatch.setattr(main, "AresEngine", MagicMock())
    monkeypatch.setattr(main, "OIFetcher", MagicMock())
    monkeypatch.setattr(main, "LevelFetcher", MagicMock())
    monkeypatch.setattr(main, "Storage", MagicMock())
    monkeypatch.setattr(main, "MLCollector", MagicMock())
    monkeypatch.setattr(main, "SignalPredictor", MagicMock())
    monkeypatch.setattr(main, "PredictionLogger", MagicMock())

    pm = MagicMock()
    pm.active_trades = [{"id": "t-675", "state": "T1_HIT"}]
    pm.get_selected_option_contract.return_value = None
    pm.heal_stranded_option_exits = AsyncMock(return_value=[])
    pm.retry_option_lifecycle_writes = AsyncMock()
    pm.retry_reference_registrations = AsyncMock()
    pm.update_atr_trailing = AsyncMock(return_value=[])
    pm.update_option_market_events = AsyncMock(return_value=[])
    pm.flush_pending_trade_updates = AsyncMock(return_value=True)
    monkeypatch.setattr(main, "PositionManager", MagicMock(return_value=pm))

    pf = MagicMock()
    pf.watch_candles = []
    pf.fetch_previous_day_context = AsyncMock(return_value=(25800.0, 25600.0, 25700.0))
    if candle_error is not None:
        pf.fetch_latest_candle = AsyncMock(side_effect=candle_error)
    else:
        pf.fetch_latest_candle = AsyncMock(return_value=candle_result)
    monkeypatch.setattr(main, "PriceFetcher", MagicMock(return_value=pf))

    if feed is None:
        feed = MagicMock()
        feed.is_active = True
        feed.has_fresh_ticks.return_value = False
    feed.start.return_value = True
    monkeypatch.setattr(main, "TickFeed", MagicMock(return_value=feed))

    rest_mock = AsyncMock()
    monkeypatch.setattr(main, "_monitor_rest_without_candle", rest_mock)
    monkeypatch.setattr(main, "_sleep_with_tick_exits", AsyncMock(side_effect=asyncio.CancelledError()))
    monkeypatch.setattr(main, "_run_in_session_report_scheduler", AsyncMock())
    return rest_mock, pf, pm


@pytest.mark.asyncio
async def test_main_loop_runs_rest_spot_fallback_when_candle_fetch_raises_and_feed_stalled(monkeypatch):
    rest_mock, pf, pm = _patch_run_dependencies(
        monkeypatch, candle_error=ValueError("Malformed intraday OHLCV values for a completed current-session candle."),
    )
    with pytest.raises(asyncio.CancelledError):
        await main.run()

    rest_mock.assert_awaited_once()
    assert rest_mock.await_args.args[0] is pf
    assert rest_mock.await_args.args[1] is None
    assert rest_mock.await_args.args[2] is pm
    assert rest_mock.await_args.kwargs == {"run_atr_monitor": False}


@pytest.mark.asyncio
async def test_main_loop_runs_rest_spot_fallback_when_candle_none_and_feed_stalled(monkeypatch):
    rest_mock, pf, pm = _patch_run_dependencies(monkeypatch, candle_result=None)
    with pytest.raises(asyncio.CancelledError):
        await main.run()

    rest_mock.assert_awaited_once()
    assert rest_mock.await_args.args[0] is pf
    assert rest_mock.await_args.args[2] is pm


@pytest.mark.asyncio
async def test_main_loop_skips_rest_fallback_when_chain_fails_after_candle_fetch(monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    candle = SimpleNamespace(
        timestamp=datetime(2026, 11, 27, 11, 30, 0, tzinfo=timezone.utc),
        open=25700.0, high=25710.0, low=25695.0, close=25705.0, volume=100,
    )
    rest_mock, _, _ = _patch_run_dependencies(monkeypatch, candle_result=candle)
    main.OIFetcher.return_value.get_nearest_expiry = AsyncMock(return_value="2026-12-03")
    main.OIFetcher.return_value.fetch_chain = AsyncMock(side_effect=RuntimeError("chain down"))

    with pytest.raises(asyncio.CancelledError):
        await main.run()

    rest_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_main_loop_catches_rest_fallback_error_after_fetch_exception(monkeypatch):
    rest_mock, _, _ = _patch_run_dependencies(
        monkeypatch, candle_error=ValueError("bad candle"),
    )
    rest_mock.side_effect = RuntimeError("ltp down")

    with pytest.raises(asyncio.CancelledError):
        await main.run()

    rest_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_monitor_rest_without_candle_skips_atr_monitor_when_disabled(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 11, 27, 11, 30, 0))
    atr_mock = AsyncMock()
    monkeypatch.setattr(main, "_monitor_completed_atr", atr_mock)
    monkeypatch.setattr(main, "_schedule_reference_recovery", MagicMock())

    pf = SimpleNamespace(watch_candles=[], fetch_latest_spot=AsyncMock(return_value=25680.0))
    pm = MagicMock()
    pm.active_trades = [{"id": "t-675", "market_context": {"option_trailing": {"policy_version": "option_premium_protection_v2"}}}]
    pm.update_trades = AsyncMock(return_value=[])
    dispatcher = MagicMock()
    dispatcher.on_spot = AsyncMock()

    await main._monitor_rest_without_candle(
        pf, None, pm, None, dispatcher, run_atr_monitor=False,
    )

    atr_mock.assert_not_awaited()
    pm.update_trades.assert_awaited_once_with(25680.0)
    dispatcher.on_spot.assert_awaited_once_with(25680.0)


