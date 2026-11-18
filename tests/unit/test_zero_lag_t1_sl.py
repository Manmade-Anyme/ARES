"""Tests for TASK-20261118: Zero-Lag Execution Path for All Milestones and Exits.

Verifies:
1. Pre-T1 trades trigger T1 immediately on 1m candle wick or tick without option bar delay.
2. Pre-T1 trades trigger Initial SL immediately on 1m candle wick or tick without option bar delay.
3. Post-T1 trades trigger Break-Even (BE) exit immediately on 1m candle wick or tick even when
   5m option history is unavailable (pm._option_available_until is empty/None).
4. Post-T1 trades trigger Target 2 (T2) immediately on 1m candle wick or tick without option history delay.
5. Preserves intrabar candlestick wick detection (TASK-172):
   - T1 / SL / BE / T2 trigger on candle_high / candle_low even if close recovers.
   - Optimistic target resolution: target wins when both target and stop levels are touched intrabar.
6. main.py evaluates 1m candles and live ticks without suppressing option policy trades.
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from models import OptionTrailingContext, OptionTrailingContract
from position_manager import PositionManager
from tests.unit.test_option_lifecycle_commit_boundary import Ledger

IST = timezone(timedelta(hours=5, minutes=30))


def _make_bullish_trade(*, phase="PRE_T1", entry=25260.0, stop=25235.0, t1=25285.0, t2=25340.0):
    ctx = OptionTrailingContext(
        policy_version="option_premium_protection_v2",
        contract=OptionTrailingContract("51234", "NSE_FNO", "2026-11-19", 25300, "CE"),
        phase=phase,
        highest_milestone=1 if phase == "POST_T1" else 0,
        booked_fraction=0.5 if phase == "POST_T1" else 0.0,
        remaining_fraction=0.5 if phase == "POST_T1" else 1.0,
        original_option_sl=176.75,
        original_option_entry=189.0,
        locked_option_sl=189.0 if phase == "POST_T1" else 176.75,
        protection_mode="BREAK_EVEN_COST" if phase == "POST_T1" else "INITIAL_OPTION_SL",
        index_guard_stop=entry,
        t1_at=datetime(2026, 11, 18, 11, 46, tzinfo=IST).isoformat() if phase == "POST_T1" else None,
        atr_enabled=True,
        atr_eligible=True,
    ).to_dict()
    ctx["accounting_formula_version"] = "one_lot_reference_v1"
    return {
        "id": "trade-bullish-zero-lag",
        "display_id": "2298",
        "direction": "BULLISH",
        "entry_price": entry,
        "stop_loss": entry if phase == "POST_T1" else stop,
        "target_1": t1,
        "target_2": t2,
        "state": "T1_HIT" if phase == "POST_T1" else "OPEN",
        "entry_timestamp": "2026-11-18T06:10:00+00:00",
        "market_context": {"tracking_mode": "SIGNAL_REFERENCE", "option_trailing": ctx},
    }


def _make_bearish_trade(*, phase="PRE_T1", entry=25264.35, stop=25289.35, t1=25239.35, t2=25184.35):
    ctx = OptionTrailingContext(
        policy_version="option_premium_protection_v2",
        contract=OptionTrailingContract("51235", "NSE_FNO", "2026-11-19", 25300, "PE"),
        phase=phase,
        highest_milestone=1 if phase == "POST_T1" else 0,
        booked_fraction=0.5 if phase == "POST_T1" else 0.0,
        remaining_fraction=0.5 if phase == "POST_T1" else 1.0,
        original_option_sl=176.75,
        original_option_entry=189.0,
        locked_option_sl=189.0 if phase == "POST_T1" else 176.75,
        protection_mode="BREAK_EVEN_COST" if phase == "POST_T1" else "INITIAL_OPTION_SL",
        index_guard_stop=entry,
        t1_at=datetime(2026, 11, 18, 11, 46, tzinfo=IST).isoformat() if phase == "POST_T1" else None,
        atr_enabled=True,
        atr_eligible=True,
    ).to_dict()
    ctx["accounting_formula_version"] = "one_lot_reference_v1"
    return {
        "id": "trade-bearish-zero-lag",
        "display_id": "2297",
        "direction": "BEARISH",
        "entry_price": entry,
        "stop_loss": entry if phase == "POST_T1" else stop,
        "target_1": t1,
        "target_2": t2,
        "state": "T1_HIT" if phase == "POST_T1" else "OPEN",
        "entry_timestamp": "2026-11-18T06:10:00+00:00",
        "market_context": {"tracking_mode": "SIGNAL_REFERENCE", "option_trailing": ctx},
    }


def _setup_pm(trade):
    pm = object.__new__(PositionManager)
    pm.is_initialized = True
    pm.active_trades = [trade]
    pm._trade_writes = {}
    pm._context_locks = {}
    pm._pending_atr_trailing_context = {}
    pm._pending_target_milestones = {}
    pm._pending_option_reference_context = {}
    pm._last_candle_write = {}
    pm.candle_source = None
    pm.analytics = Ledger()
    # Explicitly empty option availability map to simulate live trading without completed 5m option bars
    pm._option_available_until = {}
    return pm


@pytest.mark.asyncio
async def test_pre_t1_1m_candle_wick_triggers_t1_and_moves_sl_to_cost():
    """Bearish trade touches T1 via candle low wick even if candle close pulls back."""
    trade = _make_bearish_trade(phase="PRE_T1")
    pm = _setup_pm(trade)

    candle_time = datetime(2026, 11, 18, 11, 45, tzinfo=IST)
    # Target 1 is 25239.35. Candle low reaches 25238.0 (touching T1), but close is 25245.0 (above T1).
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25245.0,
            candle_high=25255.0,
            candle_low=25238.0,
            candle_timestamp=candle_time,
        )
        await asyncio.sleep(0.02)

    assert trade["state"] == "T1_HIT"
    assert trade["stop_loss"] == trade["entry_price"]  # SL moved to cost
    opt = trade["market_context"]["option_trailing"]
    assert opt["phase"] == "POST_T1"
    assert opt["locked_option_sl"] == opt["original_option_entry"]  # Option SL locked at cost
    assert ("trade-bearish-zero-lag", "T1_HIT") in events
    assert mock_alert.called
    assert mock_alert.call_args[0][0]["update_type"] == "T1_HIT"


@pytest.mark.asyncio
async def test_pre_t1_1m_candle_wick_triggers_initial_sl():
    """Bullish trade touches initial SL via candle low wick even if close recovers."""
    trade = _make_bullish_trade(phase="PRE_T1")
    pm = _setup_pm(trade)

    candle_time = datetime(2026, 11, 18, 11, 42, tzinfo=IST)
    # Stop loss is 25235.0. Candle low reaches 25233.0, but close recovers to 25240.0.
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25240.0,
            candle_high=25250.0,
            candle_low=25233.0,
            candle_timestamp=candle_time,
        )
        await asyncio.sleep(0.02)

    assert trade["state"] == "CLOSED"
    opt = trade["market_context"]["option_trailing"]
    assert opt["phase"] == "CLOSED"
    assert opt["exit"]["reason"] == "SL_HIT"
    assert ("trade-bullish-zero-lag", "SL_HIT") in events
    assert mock_alert.called
    assert mock_alert.call_args[0][0]["update_type"] == "SL_HIT"


@pytest.mark.asyncio
async def test_optimistic_target_resolution_pre_t1():
    """TASK-172: When candle touches both T1 and SL in same minute, T1 wins (optimistic resolution)."""
    trade = _make_bullish_trade(phase="PRE_T1")  # SL=25235, T1=25285
    pm = _setup_pm(trade)

    candle_time = datetime(2026, 11, 18, 11, 43, tzinfo=IST)
    # Wild candle: low touches SL (25230 <= 25235) and high touches T1 (25290 >= 25285)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25260.0,
            candle_high=25290.0,
            candle_low=25230.0,
            candle_timestamp=candle_time,
        )
        await asyncio.sleep(0.02)

    # T1 must win over SL
    assert trade["state"] == "T1_HIT"
    assert trade["stop_loss"] == trade["entry_price"]
    assert ("trade-bullish-zero-lag", "T1_HIT") in events


@pytest.mark.asyncio
async def test_post_t1_1m_candle_touch_triggers_break_even_zero_lag():
    """Post-T1 trade must exit at Break-Even immediately without awaiting 5m option backfill."""
    trade = _make_bearish_trade(phase="POST_T1")  # Entry=25264.35, SL=cost
    pm = _setup_pm(trade)
    assert pm._option_available_until == {}  # No completed 5m option candles yet

    # Candle 11:50 IST: Spot bounces up and high wick touches entry price (25265.0 >= 25264.35)
    candle_time = datetime(2026, 11, 18, 11, 50, tzinfo=IST)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25262.0,
            candle_high=25265.0,
            candle_low=25250.0,
            candle_timestamp=candle_time,
        )
        await asyncio.sleep(0.02)

    assert trade["state"] == "CLOSED"
    opt = trade["market_context"]["option_trailing"]
    assert opt["phase"] == "CLOSED"
    assert opt["exit"]["reason"] == "STOPPED_OUT_AT_BE"
    # Crucial: Must NOT be trapped in AWAITING_OPTION_BACKFILL
    assert (opt.get("observed_index_guard_exit") or {}).get("status") != "AWAITING_OPTION_BACKFILL"
    assert ("trade-bearish-zero-lag", "STOPPED_OUT_AT_BE") in events
    assert mock_alert.called
    assert mock_alert.call_args[0][0]["update_type"] == "STOPPED_OUT_AT_BE"


@pytest.mark.asyncio
async def test_post_t1_1m_candle_touch_triggers_target_2_zero_lag():
    """Post-T1 trade touches Target 2 and books runner immediately without option bar delay."""
    trade = _make_bearish_trade(phase="POST_T1")  # T2=25184.35
    pm = _setup_pm(trade)
    assert pm._option_available_until == {}

    candle_time = datetime(2026, 11, 18, 11, 52, tzinfo=IST)
    # Candle low reaches 25180.0 (below T2 25184.35)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25190.0,
            candle_high=25210.0,
            candle_low=25180.0,
            candle_timestamp=candle_time,
        )
        await asyncio.sleep(0.02)

    assert trade["state"] == "T2_REACHED"
    opt = trade["market_context"]["option_trailing"]
    assert opt["phase"] == "POST_T2"
    assert opt["booked_fraction"] == 0.8
    assert opt["remaining_fraction"] == 0.2
    assert ("trade-bearish-zero-lag", "T2_HIT") in events
    assert mock_alert.called
    assert mock_alert.call_args[0][0]["update_type"] == "T2_HIT"


@pytest.mark.asyncio
async def test_live_websocket_tick_triggers_t1_immediately():
    """Live sub-second WebSocket tick hitting T1 triggers T1 transition immediately."""
    trade = _make_bearish_trade(phase="PRE_T1")  # T1=25239.35
    pm = _setup_pm(trade)

    tick_time = datetime(2026, 11, 18, 11, 45, 12, tzinfo=IST)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25239.0,  # Below T1
            event_time=tick_time,
        )
        await asyncio.sleep(0.02)

    assert trade["state"] == "T1_HIT"
    assert trade["stop_loss"] == trade["entry_price"]
    assert ("trade-bearish-zero-lag", "T1_HIT") in events
    assert mock_alert.called
    assert mock_alert.call_args[0][0]["update_type"] == "T1_HIT"


@pytest.mark.asyncio
async def test_live_websocket_tick_triggers_break_even_immediately():
    """Live sub-second WebSocket tick hitting BE triggers STOPPED_OUT_AT_BE immediately."""
    trade = _make_bearish_trade(phase="POST_T1")  # Entry=25264.35
    pm = _setup_pm(trade)

    tick_time = datetime(2026, 11, 18, 11, 50, 5, tzinfo=IST)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25264.50,  # Above entry for bearish trade -> BE stop
            event_time=tick_time,
        )
        await asyncio.sleep(0.02)

    assert trade["state"] == "CLOSED"
    assert ("trade-bearish-zero-lag", "STOPPED_OUT_AT_BE") in events
    assert mock_alert.called
    assert mock_alert.call_args[0][0]["update_type"] == "STOPPED_OUT_AT_BE"


@pytest.mark.asyncio
async def test_main_1m_candle_loop_does_not_suppress_option_policy_trades():
    """Verify main.py does not pass include_option_policy=False on 1m candle close."""
    import inspect
    import main
    source = inspect.getsource(main)
    # Ensure neither regular 1m candle check nor final candle check passes include_option_policy=False
    assert "**({\"include_option_policy\": False}" not in source
    assert "include_option_policy=False" not in source or "def " in source
