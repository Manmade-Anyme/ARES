"""Regression tests for immediate closed-trade exit price & P&L persistence."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import main
import position_manager as pm_module
from execution.reference_recovery import run_reference_recovery
from models import Direction, OptionTrailingContext, OptionTrailingContract
from tests.unit.test_option_atr_lifecycle_comprehensive import _make_pm, _make_signal

IST = timezone(timedelta(hours=5, minutes=30))


def _make_v2_post_t1_trade(
    *,
    trade_id="trade-667",
    entry_spot=25896.95,
    t1_spot=25879.85,
    option_entry=234.0,
    t1_option=349.4,
    locked_option_sl=340.1509,
    exit_spot_target=25800.0,
):
    signal = _make_signal(
        signal_id="667",
        display_id="667",
        direction=Direction.BEARISH,
        spot=entry_spot,
        sl=entry_spot + 50.0,
        t1=t1_spot,
        t2=exit_spot_target,
        strike=25900,
        option_type="PE",
        opt_premium=option_entry,
        opt_sl=option_entry - 30.0,
    )
    contract = OptionTrailingContract(
        security_id="58724",
        exchange_segment="NSE_FNO",
        expiry="2026-12-01",
        strike=25900,
        option_type="PE",
    )
    opt_ctx = OptionTrailingContext(
        policy_version="option_premium_protection_v2",
        accounting_formula_version="one_lot_reference_v1",
        revision=5,
        contract=contract,
        phase="POST_T1",
        highest_milestone=1,
        booked_fraction=0.5,
        remaining_fraction=0.5,
        original_option_sl=option_entry - 30.0,
        original_option_entry=option_entry,
        locked_option_sl=locked_option_sl,
        protection_mode="ATR",
        premium_stop_source="ATR_TRAILING",
        atr_enabled=True,
        index_guard_enabled=True,
        index_guard_stop=entry_spot,
        t1_at="2026-11-25T12:30:15+05:30",
        activated_at="2026-11-25T12:00:00+05:30",
        last_index_event_at="2026-11-25T13:30:07+05:30",
        last_processed_option_bar_end="2026-11-25T13:30:00+05:30",
        accounting={
            "legs": {
                "T1": {
                    "event_at": "2026-11-25T12:30:15+05:30",
                    "spot_price": t1_spot,
                    "spot_source": "touched_level",
                    "option_price": t1_option,
                    "option_source": "dhan_last_trade",
                    "approximate": False,
                }
            }
        },
    ).to_dict()
    return {
        "id": trade_id,
        "signal_id": str(signal.id),
        "display_id": signal.display_id,
        "setup_type": signal.setup_type.value,
        "direction": signal.direction.value,
        "entry_price": float(entry_spot),
        "stop_loss": float(entry_spot),
        "target_1": float(t1_spot),
        "target_2": float(exit_spot_target),
        "state": "T1_HIT",
        "entry_timestamp": "2026-11-25T06:30:00+00:00",
        "market_context": {"option_trailing": opt_ctx},
    }


def test_record_reference_spot_candles_merges_valid_bars_without_aging():
    pm = _make_pm()
    minute = datetime(2026, 11, 25, 13, 30, tzinfo=IST)
    incomplete = {
        "timestamp": minute.isoformat(),
        "sampled_at": (minute + timedelta(seconds=45)).isoformat(),
        "complete": False,
        "open": 25730.0,
        "high": 25735.0,
        "low": 25725.0,
        "close": 25728.0,
        "volume": 100,
    }
    complete = {
        "timestamp": minute.isoformat(),
        "sampled_at": (minute + timedelta(minutes=1, seconds=2)).isoformat(),
        "complete": True,
        "open": 25730.0,
        "high": 25735.0,
        "low": 25725.0,
        "close": 25727.4,
        "volume": 100,
    }

    assert pm.record_reference_spot_candles(MagicMock()) is False
    assert pm.record_reference_spot_candles([incomplete]) is True
    assert pm.record_reference_spot_candles([complete]) is True
    spot_minutes = pm._reference_price_evidence["spot_minutes"]
    assert len(spot_minutes) == 1
    assert spot_minutes[0]["complete"] is True
    assert spot_minutes[0]["close"] == pytest.approx(25727.4)

    # A newer incomplete/invalid revision must supersede rather than stay stale-complete.
    superseded = {
        "timestamp": minute.isoformat(),
        "sampled_at": (minute + timedelta(minutes=2)).isoformat(),
        "complete": False,
        "open": 25730.0,
        "high": 25735.0,
        "low": 25725.0,
        "close": 25729.0,
        "volume": 100,
    }
    assert pm.record_reference_spot_candles([superseded]) is True
    assert pm._reference_price_evidence["spot_minutes"][0]["complete"] is False
    # Unchanged candle snapshot short-circuits cleanly on subsequent ticks.
    assert pm.record_reference_spot_candles([superseded]) is False


@pytest.mark.asyncio
async def test_intra_minute_option_quote_exit_populates_exit_price_and_pnl_immediately_from_watch_candles(monkeypatch):
    pm = _make_pm()
    pm.analytics._option_backend_configured = True
    trade = _make_v2_post_t1_trade()
    pm.active_trades = [trade]
    pm._option_revisions = {trade["id"]: 5}
    pm.analytics.revision = 5

    sender = AsyncMock(return_value="DELIVERED")
    monkeypatch.setattr(pm_module, "send_option_lifecycle_event", sender, raising=False)

    minute = datetime(2026, 11, 25, 13, 30, tzinfo=IST)
    exit_at = minute + timedelta(seconds=57)
    received_at = minute + timedelta(minutes=1, seconds=1)
    freshness_at = minute + timedelta(minutes=1, seconds=3)
    now = minute + timedelta(minutes=1, seconds=24)

    # Replicate the #667 state: last WS spot quote was 50s earlier (outside +/-5s),
    # while the 13:30:00 1m candle already completed before closure at 13:31:02+.
    pm.record_reference_spot_quote(25740.0, minute + timedelta(seconds=7), "dhan_websocket_tick")
    watch_candles = [
        {
            "timestamp": minute.isoformat(),
            "sampled_at": (minute + timedelta(minutes=1, seconds=2)).isoformat(),
            "complete": True,
            "open": 25732.0,
            "high": 25736.0,
            "low": 25725.0,
            "close": 25727.4,
            "volume": 1200,
        }
    ]
    option_quote = {
        "contract": deepcopy(trade["market_context"]["option_trailing"]["contract"]),
        "price": 334.7,
        "observed_at": exit_at.isoformat(),
        "received_at": received_at.isoformat(),
        "source": "dhan_last_trade",
    }

    events = await pm.update_option_market_events(
        watch_candles,
        {},
        current_time=now,
        option_quotes=[option_quote],
        quote_freshness_at=freshness_at,
    )

    assert events == [(trade["id"], "ATR_SL_HIT")]
    assert trade["state"] == "CLOSED"
    opt = trade["market_context"]["option_trailing"]
    assert opt["exit"]["index_price"] == pytest.approx(25727.4)
    assert opt["accounting"]["legs"]["EXIT"]["spot_price"] == pytest.approx(25727.4)
    assert opt["accounting"]["spot_total_points"] == pytest.approx(93.325)
    assert opt["accounting"]["option_total_points"] == pytest.approx(108.05)

    committed = pm.analytics.rows[-1]
    assert committed["exit_price"] == pytest.approx(25727.4)
    assert committed["pnl_points"] == pytest.approx(93.325)
    assert committed["option_pnl_points"] == pytest.approx(108.05)
    assert sender.await_args.args[0]["index_price"] == pytest.approx(25727.4)


@pytest.mark.asyncio
async def test_sleep_with_tick_exits_records_non_batch_spot_observation_before_option_monitoring(monkeypatch):
    observed_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
    call_order = []

    pm = _make_pm()
    pm._reference_price_evidence = {}
    trade = _make_v2_post_t1_trade()
    pm.active_trades = [trade]
    pm.resolve_reference_ambiguities_from_feed = AsyncMock(return_value=0)

    original_record = pm.record_reference_spot_quote

    def track_record(*args, **kwargs):
        call_order.append(("record", args, kwargs))
        return original_record(*args, **kwargs)

    async def track_update(*args, **kwargs):
        call_order.append(("monitor", deepcopy(pm._reference_price_evidence)))
        return []

    pm.record_reference_spot_quote = track_record
    pm.update_option_market_events = track_update

    mock_qs = MagicMock()
    mock_qs.flush = AsyncMock(return_value=True)
    monkeypatch.setattr("quote_service.get_quote_service", lambda *args, **kwargs: mock_qs)
    monkeypatch.setattr(main.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(main.settings, "tick_exit_check_interval_seconds", 1.0)
    monkeypatch.setattr(main, "_schedule_reference_recovery", lambda *_: None)

    feed = MagicMock()
    feed.is_active = True
    feed.get_observations_since.return_value = []
    feed.get_latest_price.return_value = 25727.4
    feed.get_latest_observation.return_value = (25727.4, observed_at, observed_at)

    fetcher = MagicMock()
    fetcher.watch_candles = []
    fetcher.fetch_option_observations = AsyncMock(return_value=[])
    fetcher.fetch_option_candles = AsyncMock(return_value=[])

    await main._sleep_with_tick_exits(
        1.0, feed, pm, MagicMock(), dispatcher=None, price_fetcher=fetcher
    )
    if getattr(pm, "_quote_flush_task", None) is not None:
        await pm._quote_flush_task

    assert [item[0] for item in call_order[:2]] == ["record", "monitor"]
    assert call_order[1][1]["spot_quotes"][-1]["price"] == pytest.approx(25727.4)
    assert feed.get_latest_observation.call_count == 1


@pytest.mark.asyncio
async def test_monitor_rest_without_candle_records_rest_spot_and_schedules_recovery(monkeypatch):
    mock_qs = MagicMock()
    mock_qs.flush = AsyncMock(return_value=True)
    monkeypatch.setattr("quote_service.get_quote_service", lambda *args, **kwargs: mock_qs)
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 11, 25, 13, 35, tzinfo=IST))
    scheduled = []
    monkeypatch.setattr(
        main,
        "_schedule_reference_recovery",
        lambda pm, fetcher: scheduled.append((pm, fetcher)),
    )

    pm = MagicMock()
    pm.active_trades = []
    pm._option_execution_route_trades = []
    pm.update_trades = AsyncMock(return_value=[])
    pm.record_reference_spot_quote = MagicMock(return_value=True)
    pm.record_reference_spot_candles = MagicMock(return_value=False)

    fetcher = MagicMock()
    fetcher.watch_candles = []
    fetcher.fetch_latest_spot = AsyncMock(return_value=25727.4)

    dispatcher = MagicMock()
    dispatcher.on_spot = AsyncMock()

    await main._monitor_rest_without_candle(fetcher, None, pm, None, dispatcher)
    if getattr(pm, "_quote_flush_task", None) is not None:
        await pm._quote_flush_task

    pm.record_reference_spot_quote.assert_called_once()
    assert pm.record_reference_spot_quote.call_args.args[0] == pytest.approx(25727.4)
    assert pm.record_reference_spot_quote.call_args.args[2] == "dhan_rest_ltp"
    assert scheduled == [(pm, fetcher)]


@pytest.mark.asyncio
async def test_premature_exit_recovers_immediately_on_next_completed_candle_using_watch_candles(monkeypatch):
    import execution.reference_recovery as recovery

    pm = _make_pm()
    pm.analytics._option_backend_configured = True
    trade = _make_v2_post_t1_trade()
    minute = datetime(2026, 11, 25, 13, 30, tzinfo=IST)
    exit_at = minute + timedelta(seconds=57)
    premature_now = exit_at + timedelta(seconds=1)

    opt = trade["market_context"]["option_trailing"]
    opt.update(
        phase="CLOSED",
        remaining_fraction=0.0,
        exit={
            "reason": "ATR_SL_HIT",
            "stop_domain": "OPTION_PREMIUM",
            "event_at": exit_at.isoformat(),
            "detected_at": premature_now.isoformat(),
            "option_close": 334.7,
            "index_price": None,
        },
    )
    opt["accounting"]["legs"]["EXIT"] = {
        "event_at": exit_at.isoformat(),
        "source_minute": None,
        "spot_price": None,
        "spot_source": None,
        "option_price": 334.7,
        "option_source": "dhan_last_trade",
        "option_observed_at": exit_at.isoformat(),
        "option_approximate": False,
        "trigger_price": 334.7,
        "effective_stop": 340.1509,
        "stop_source": "ATR_TRAILING",
    }
    trade["state"] = "CLOSED"
    pm.active_trades = [trade]
    pm._option_revisions = {trade["id"]: opt["revision"]}

    calls = []

    async def fake_worker(manager, fetcher, analytics):
        calls.append(list(getattr(fetcher, "watch_candles", [])))

    monkeypatch.setattr(recovery, "run_reference_recovery", fake_worker)

    import asyncio as std_asyncio
    real_loop = std_asyncio.get_running_loop()
    fake_clock = [100.0]
    loop = SimpleNamespace(time=lambda: fake_clock[0], create_task=real_loop.create_task)
    monkeypatch.setattr(main.asyncio, "get_running_loop", lambda: loop)
    monkeypatch.setattr(main, "_schedule_option_reference_capture", lambda *args: None)
    monkeypatch.setattr(main, "_schedule_stranded_exit_heal", lambda *args: None)

    fetcher = SimpleNamespace(
        watch_candles=[],
        fetch_option_observation=AsyncMock(return_value=None),
        fetch_option_minutes=AsyncMock(return_value=[]),
        fetch_spot_minutes=AsyncMock(return_value=[]),
    )

    main._schedule_reference_recovery(pm, fetcher)
    await pm._reference_recovery_task
    assert len(calls) == 1

    # 3 seconds later (< 60s), the 13:30:00 candle finishes in watch_candles.
    # Scheduler must trigger recovery immediately rather than waiting 60s.
    fake_clock[0] = 103.0
    fetcher.watch_candles = [
        {
            "timestamp": minute.isoformat(),
            "sampled_at": (minute + timedelta(minutes=1, seconds=2)).isoformat(),
            "complete": True,
            "open": 25732.0,
            "high": 25736.0,
            "low": 25725.0,
            "close": 25727.4,
            "volume": 1200,
        }
    ]
    main._schedule_reference_recovery(pm, fetcher)
    await pm._reference_recovery_task
    assert len(calls) == 2

    # Now verify real run_reference_recovery uses watch_candles without slow REST fetch
    # and syncs the closed trade in manager.active_trades.
    monkeypatch.undo()
    correction_calls = []
    closed_row = {
        "active_trade": deepcopy(trade),
        "option_trailing": deepcopy(opt),
        "result_state": "ATR_SL_HIT",
        "pnl_points": None,
        "option_pnl_points": 108.05,
    }
    pm.analytics = SimpleNamespace(
        _option_backend_configured=True,
        list_incomplete_option_accounting=MagicMock(return_value=[closed_row]),
        apply_option_accounting_correction=MagicMock(
            side_effect=lambda *args: (
                correction_calls.append(args),
                {"success": True, "revision": args[1] + 1},
            )[1]
        ),
        sync_option_reference_ml_label=MagicMock(return_value={"success": True, "matched": 1}),
    )

    result = await run_reference_recovery(pm, fetcher, pm.analytics)
    assert result == {"rows_seen": 1, "corrected": 1}
    fetcher.fetch_spot_minutes.assert_not_awaited()
    assert len(correction_calls) == 1
    assert correction_calls[0][4] == pytest.approx(93.325)
    assert correction_calls[0][3]["legs"]["EXIT"]["spot_price"] == pytest.approx(25727.4)

    # In-memory closed trade must be synchronized so scheduler doesn't stay incomplete.
    assert trade["market_context"]["option_trailing"]["accounting"]["legs"]["EXIT"]["spot_price"] == pytest.approx(25727.4)
    assert trade["market_context"]["option_trailing"]["exit"]["index_price"] == pytest.approx(25727.4)
    assert trade["market_context"]["option_trailing"]["revision"] == 6
    assert pm._option_revisions[trade["id"]] == 6


@pytest.mark.asyncio
async def test_incomplete_closed_trade_retries_after_short_cooldown_without_waiting_60s(monkeypatch):
    import execution.reference_recovery as recovery

    pm = _make_pm()
    pm.analytics._option_backend_configured = True
    trade = _make_v2_post_t1_trade()
    opt = trade["market_context"]["option_trailing"]
    opt.update(phase="CLOSED", remaining_fraction=0.0, exit={"reason": "ATR_SL_HIT", "stop_domain": "OPTION_PREMIUM"})
    opt["accounting"]["legs"]["EXIT"] = {
        "event_at": "2026-11-25T13:30:57+05:30",
        "spot_price": None,
        "option_price": 334.7,
        "option_source": "dhan_last_trade",
    }
    trade["state"] = "CLOSED"
    pm.active_trades = [trade]

    calls = []
    monkeypatch.setattr(
        recovery,
        "run_reference_recovery",
        AsyncMock(side_effect=lambda *args: calls.append(1)),
    )
    import asyncio as std_asyncio
    real_loop = std_asyncio.get_running_loop()
    fake_clock = [100.0]
    loop = SimpleNamespace(time=lambda: fake_clock[0], create_task=real_loop.create_task)
    monkeypatch.setattr(main.asyncio, "get_running_loop", lambda: loop)
    monkeypatch.setattr(main, "_schedule_option_reference_capture", lambda *args: None)
    monkeypatch.setattr(main, "_schedule_stranded_exit_heal", lambda *args: None)

    fetcher = object()
    main._schedule_reference_recovery(pm, fetcher)
    await pm._reference_recovery_task
    assert len(calls) == 1

    # Within 2s -> throttled
    fake_clock[0] = 102.0
    main._schedule_reference_recovery(pm, fetcher)
    assert len(calls) == 1

    # At 6s (much shorter than 60s) -> retried for incomplete closed trade
    fake_clock[0] = 106.0
    main._schedule_reference_recovery(pm, fetcher)
    await pm._reference_recovery_task
    assert len(calls) == 2

    # After the 65s fast burst window expires without new bar changes, cooldown returns to 60s.
    fake_clock[0] = 172.0
    main._schedule_reference_recovery(pm, fetcher)
    await pm._reference_recovery_task
    assert len(calls) == 3

    fake_clock[0] = 180.0
    main._schedule_reference_recovery(pm, fetcher)
    assert len(calls) == 3

    fake_clock[0] = 233.0
    main._schedule_reference_recovery(pm, fetcher)
    await pm._reference_recovery_task
    assert len(calls) == 4
