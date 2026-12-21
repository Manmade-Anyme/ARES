"""Unit tests for T2 -> T1 stop-loss promotion, ATR override precedence, and alerts."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from alerts import format_trade_update_payload, render_option_lifecycle_event
from atr_trailing import OptionATRBar, ratchet_option_stop
from models import OptionTrailingContext, OptionTrailingContract
from position_manager import PositionManager
from telegram_alerts import format_telegram_trade_update
from tests.unit.test_option_lifecycle_commit_boundary import Ledger

IST = timezone(timedelta(hours=5, minutes=30))


def _make_trade(
    *,
    direction="BULLISH",
    phase="POST_T1",
    entry_spot=23909.90,
    stop_spot=23896.20,
    t1_spot=23928.20,
    t2_spot=23963.20,
    entry_opt=167.20,
    sl_opt=161.05,
    t1_opt=182.00,
    t2_opt=210.00,
):
    is_post_t1 = phase == "POST_T1"
    ctx = OptionTrailingContext(
        policy_version="option_premium_protection_v2",
        contract=OptionTrailingContract("39961", "NSE_FNO", "2026-11-09", 23950, "CE" if direction == "BULLISH" else "PE"),
        phase=phase,
        highest_milestone=1 if is_post_t1 else 0,
        booked_fraction=0.5 if is_post_t1 else 0.0,
        remaining_fraction=0.5 if is_post_t1 else 1.0,
        original_option_sl=sl_opt,
        original_option_entry=entry_opt,
        locked_option_sl=entry_opt if is_post_t1 else sl_opt,
        protection_mode="BREAK_EVEN_COST" if is_post_t1 else "INITIAL_OPTION_SL",
        premium_stop_source="BREAK_EVEN_COST" if is_post_t1 else "INITIAL_OPTION_SL",
        index_guard_stop=entry_spot if is_post_t1 else stop_spot,
        t1_at=datetime(2026, 11, 4, 10, 6, tzinfo=IST).isoformat() if is_post_t1 else None,
        atr_enabled=True,
        atr_eligible=False,
        accounting_formula_version="one_lot_reference_v1",
        execution_status="CONFIRMED_PAPER_FILL",
    ).to_dict()
    return {
        "id": "t2-t1-trade",
        "display_id": "T2T1",
        "setup_type": "FAILED_BREAKOUT",
        "direction": direction,
        "entry_price": entry_spot,
        "stop_loss": entry_spot if is_post_t1 else stop_spot,
        "target_1": t1_spot,
        "target_2": t2_spot,
        "state": "T1_HIT" if is_post_t1 else "OPEN",
        "entry_timestamp": "2026-11-04T03:00:00+00:00",
        "market_context": {
            "tracking_mode": "SIGNAL_REFERENCE",
            "options_sizing": {
                "entry_limit": entry_opt,
                "option_sl": sl_opt,
                "target_1": t1_opt,
                "target_2": t2_opt,
                "lot_size": 25,
                "lots": 1,
                "final_lots": 1,
            },
            "option_trailing": ctx,
        },
    }


def _make_manager(trade):
    pm = object.__new__(PositionManager)
    pm.is_initialized = True
    pm.active_trades = [trade]
    pm._trade_writes = {}
    pm._context_locks = {}
    pm.analytics = Ledger()
    pm._option_available_until = defaultdict(lambda: datetime(2099, 1, 1, tzinfo=IST))
    pm._option_available_until[trade["id"]] = datetime(2099, 1, 1, tzinfo=IST)
    return pm


def _atr_bar(end_at: datetime, *, close: float, raw_line: float):
    return OptionATRBar(
        start_time=(end_at - timedelta(minutes=5)).isoformat(),
        end_time=end_at.isoformat(),
        open=close - 1.0,
        high=close + 2.0,
        low=close - 2.0,
        close=close,
        volume=100.0,
        atr=3.0,
        raw_line=raw_line,
        formula2_line=raw_line,
        ready=True,
    )


def test_ratchet_option_stop_preserves_t1_floor_until_raw_line_exceeds_t1():
    # Below or equal to T1 floor -> stay T1_FLOOR, not raised
    stop, mode, raised = ratchet_option_stop(
        182.0, 178.0, 161.05, protection_mode="T1_FLOOR", entry_premium_floor=167.20
    )
    assert (stop, mode, raised) == (182.0, "T1_FLOOR", False)

    stop, mode, raised = ratchet_option_stop(
        182.0, 182.0, 161.05, protection_mode="T1_FLOOR", entry_premium_floor=167.20
    )
    assert (stop, mode, raised) == (182.0, "T1_FLOOR", False)

    # Strictly above T1 floor -> activate ATR
    stop, mode, raised = ratchet_option_stop(
        182.0, 185.5, 161.05, protection_mode="T1_FLOOR", entry_premium_floor=167.20
    )
    assert (stop, mode, raised) == (185.5, "ATR", True)

    # Also safe when entry_premium_floor is None (v1 compatibility)
    stop_v1, mode_v1, raised_v1 = ratchet_option_stop(
        182.0, 180.0, 161.05, protection_mode="T1_FLOOR", entry_premium_floor=None
    )
    assert (stop_v1, mode_v1, raised_v1) == (182.0, "T1_FLOOR", False)


@pytest.mark.asyncio
async def test_t2_spot_hit_moves_be_sl_to_t1_and_atr_waits_until_above_t1():
    trade = _make_trade(phase="POST_T1")
    pm = _make_manager(trade)
    t2_at = datetime(2026, 11, 4, 10, 12, tzinfo=IST)

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        events = await pm.update_trades(23965.0, event_time=t2_at, market_event_time=t2_at)

    assert (trade["id"], "T2_HIT") in events
    assert trade["state"] == "T2_REACHED"
    assert trade["stop_loss"] == pytest.approx(23928.20)  # Moved from BE to T1 Spot
    opt = trade["market_context"]["option_trailing"]
    assert opt["locked_option_sl"] == pytest.approx(182.00)  # Moved from BE to T1 Option
    assert opt["protection_mode"] == "T1_FLOOR"
    assert opt["premium_stop_source"] == "T1_FLOOR"
    assert opt["atr_eligible"] is False

    # 10:15 bar has raw_line=179.0 <= 182.0 -> ATR must NOT activate
    bar_below = _atr_bar(datetime(2026, 11, 4, 10, 15, tzinfo=IST), close=195.0, raw_line=179.0)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        atr_events_1 = await pm.update_option_atr_trailing(
            {}, current_time=datetime(2026, 11, 4, 10, 15, tzinfo=IST),
            _prepared_histories={trade["id"]: [bar_below]}, _check_monitoring=False,
        )
    assert atr_events_1 == []
    assert opt["locked_option_sl"] == pytest.approx(182.00)
    assert opt["protection_mode"] == "T1_FLOOR"

    # 10:20 bar has raw_line=186.5 > 182.0 -> ATR activates above T1
    bar_above = _atr_bar(datetime(2026, 11, 4, 10, 20, tzinfo=IST), close=202.0, raw_line=186.5)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        atr_events_2 = await pm.update_option_atr_trailing(
            {}, current_time=datetime(2026, 11, 4, 10, 20, tzinfo=IST),
            _prepared_histories={trade["id"]: [bar_below, bar_above]}, _check_monitoring=False,
        )
    assert (trade["id"], "ATR_ACTIVE") in atr_events_2
    assert opt["locked_option_sl"] == pytest.approx(186.5)
    assert opt["protection_mode"] == "ATR"
    assert opt["premium_stop_source"] == "ATR_TRAILING"
    assert opt["atr_eligible"] is True


@pytest.mark.asyncio
async def test_edge_case_atr_active_below_t1_before_t2_is_promoted_to_t1_on_t2():
    trade = _make_trade(phase="POST_T1")
    opt = trade["market_context"]["option_trailing"]
    # ATR already activated at 174.0 (above BE 167.20, but BELOW T1 182.00)
    opt["locked_option_sl"] = 174.0
    opt["protection_mode"] = "ATR"
    opt["premium_stop_source"] = "ATR_TRAILING"
    opt["atr_eligible"] = True
    opt["last_processed_option_bar_end"] = datetime(2026, 11, 4, 10, 10, tzinfo=IST).isoformat()

    pm = _make_manager(trade)
    t2_at = datetime(2026, 11, 4, 10, 12, tzinfo=IST)

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm.update_trades(23964.0, event_time=t2_at, market_event_time=t2_at)

    # T1 floor (182.0) > old ATR (174.0), so SL moves up to T1 and takes precedence
    assert trade["stop_loss"] == pytest.approx(23928.20)
    assert opt["previous_locked_option_sl"] == pytest.approx(174.0)
    assert opt["locked_option_sl"] == pytest.approx(182.00)
    assert opt["protection_mode"] == "T1_FLOOR"
    assert opt["premium_stop_source"] == "T1_FLOOR"
    assert opt["atr_eligible"] is False

    # ATR bar with raw_line=178.0 (above old 174, below T1 182) stays on T1_FLOOR
    bar1 = _atr_bar(datetime(2026, 11, 4, 10, 15, tzinfo=IST), close=196.0, raw_line=178.0)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        ev1 = await pm.update_option_atr_trailing(
            {}, current_time=datetime(2026, 11, 4, 10, 15, tzinfo=IST),
            _prepared_histories={trade["id"]: [bar1]}, _check_monitoring=False,
        )
    assert ev1 == []
    assert opt["locked_option_sl"] == pytest.approx(182.00)
    assert opt["protection_mode"] == "T1_FLOOR"

    # ATR bar with raw_line=185.0 > 182.0 re-activates ATR
    bar2 = _atr_bar(datetime(2026, 11, 4, 10, 20, tzinfo=IST), close=201.0, raw_line=185.0)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        ev2 = await pm.update_option_atr_trailing(
            {}, current_time=datetime(2026, 11, 4, 10, 20, tzinfo=IST),
            _prepared_histories={trade["id"]: [bar1, bar2]}, _check_monitoring=False,
        )
    assert (trade["id"], "ATR_ACTIVE") in ev2
    assert opt["locked_option_sl"] == pytest.approx(185.0)
    assert opt["protection_mode"] == "ATR"
    assert opt["premium_stop_source"] == "ATR_TRAILING"


@pytest.mark.asyncio
async def test_edge_case_atr_active_above_t1_before_t2_is_retained_on_t2():
    trade = _make_trade(phase="POST_T1")
    opt = trade["market_context"]["option_trailing"]
    # ATR already activated at 190.0 (ABOVE T1 182.00)
    opt["locked_option_sl"] = 190.0
    opt["protection_mode"] = "ATR"
    opt["premium_stop_source"] = "ATR_TRAILING"
    opt["atr_eligible"] = True

    pm = _make_manager(trade)
    t2_at = datetime(2026, 11, 4, 10, 12, tzinfo=IST)

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        events = await pm.update_trades(23964.0, event_time=t2_at, market_event_time=t2_at)

    assert (trade["id"], "T2_HIT") in events
    assert trade["stop_loss"] == pytest.approx(23928.20)
    # Must NOT lower option SL from 190.0 down to 182.0
    assert opt["locked_option_sl"] == pytest.approx(190.0)
    assert opt["protection_mode"] == "ATR"
    assert opt["premium_stop_source"] == "ATR_TRAILING"


@pytest.mark.asyncio
async def test_option_quote_t2_hit_moves_sl_to_t1_and_breach_exits_with_floor_hit():
    trade = _make_trade(phase="POST_T1", direction="BEARISH", entry_spot=25264.35, stop_spot=25289.35, t1_spot=25239.35, t2_spot=25184.35)
    pm = _make_manager(trade)
    at_t2 = datetime(2026, 11, 4, 10, 12, tzinfo=IST)
    quote_t2 = {
        "contract": {
            "security_id": "39961", "exchange_segment": "NSE_FNO",
            "expiry": "2026-11-09", "strike": 23950, "option_type": "PE",
        },
        "price": 211.0,
        "observed_at": at_t2.isoformat(),
        "received_at": at_t2.isoformat(),
        "source": "OPTION_QUOTE",
    }

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        events_t2 = await pm.update_option_market_events(
            [], {}, current_time=at_t2, option_quotes=[quote_t2]
        )

    assert (trade["id"], "T2_HIT") in events_t2
    assert trade["stop_loss"] == pytest.approx(25239.35)
    opt = trade["market_context"]["option_trailing"]
    assert opt["locked_option_sl"] == pytest.approx(182.00)
    assert opt["protection_mode"] == "T1_FLOOR"
    assert opt["premium_stop_source"] == "T1_FLOOR"

    # Now option price pulls back to 181.5 <= 182.00 -> closes with OPTION_SL_FLOOR_HIT
    at_exit = datetime(2026, 11, 4, 10, 14, tzinfo=IST)
    quote_exit = {
        "contract": {
            "security_id": "39961", "exchange_segment": "NSE_FNO",
            "expiry": "2026-11-09", "strike": 23950, "option_type": "PE",
        },
        "price": 181.5,
        "observed_at": at_exit.isoformat(),
        "received_at": at_exit.isoformat(),
        "source": "OPTION_QUOTE",
    }
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        events_exit = await pm.update_option_market_events(
            [], {}, current_time=at_exit, option_quotes=[quote_exit]
        )

    assert (trade["id"], "OPTION_SL_FLOOR_HIT") in events_exit
    assert trade["state"] == "CLOSED"
    assert opt["exit"]["reason"] == "OPTION_SL_FLOOR_HIT"
    assert opt["exit"]["stop_source"] == "T1_FLOOR"
    assert opt["exit"]["runner_option_points"] > 0


def test_discord_and_telegram_messages_reflect_t1_sl_and_atr_retention():
    # 1. T2_HIT with T1_FLOOR
    trade_t1_floor = _make_trade(phase="POST_T1")
    trade_t1_floor["state"] = "T2_REACHED"
    trade_t1_floor["stop_loss"] = 23928.20
    trade_t1_floor["market_context"]["option_trailing"].update(
        phase="POST_T2", highest_milestone=2, booked_fraction=0.8, remaining_fraction=0.2,
        locked_option_sl=182.00, protection_mode="T1_FLOOR", premium_stop_source="T1_FLOOR",
        target_trigger_domain="SPOT_INDEX",
    )

    discord_t1 = format_trade_update_payload(trade_t1_floor, 23963.20, "T2_HIT")
    desc_t1 = discord_t1["embeds"][0]["description"]
    assert "Stop Loss moved to T1; 20% Runner active." in desc_t1
    assert "🛑 **New SL**  : **23928.20**" in desc_t1
    assert "Moved to T1 Spot 23928.20; Option SL ₹ 182.00 (ATR activates above this level)." in desc_t1

    tg_t1 = format_telegram_trade_update(trade_t1_floor, 23963.20, "T2_HIT")
    assert "Stop Loss moved to T1; 20% Runner active." in tg_t1
    assert "🛑 <b>New SL:</b> <b>23928.20</b>" in tg_t1
    assert "🛡️ <b>Option SL:</b> <b>₹ 182.00</b> (Moved to T1; ATR above)" in tg_t1

    # 2. T2_HIT with ATR retained above T1
    trade_atr = _make_trade(phase="POST_T1")
    trade_atr["state"] = "T2_REACHED"
    trade_atr["stop_loss"] = 23928.20
    trade_atr["market_context"]["option_trailing"].update(
        phase="POST_T2", highest_milestone=2, booked_fraction=0.8, remaining_fraction=0.2,
        locked_option_sl=190.50, protection_mode="ATR", premium_stop_source="ATR_TRAILING",
        target_trigger_domain="SPOT_INDEX",
    )

    discord_atr = render_option_lifecycle_event({
        "type": "T2_HIT",
        "index_price": 23963.20,
        "event_time": "2026-11-04T04:42:00Z",
        "trade": trade_atr,
        "option_trailing": trade_atr["market_context"]["option_trailing"],
    })
    desc_atr = discord_atr["embeds"][0]["description"]
    assert "20% Runner active; ATR Trailing SL retained." in desc_atr
    assert "ATR Trailing Option SL ₹ 190.50 retained (above T1 ₹ 182.00)." in desc_atr

    tg_atr = format_telegram_trade_update(trade_atr, 23963.20, "T2_HIT")
    assert "20% Runner active; ATR Trailing SL retained." in tg_atr
    assert "🛡️ <b>Option SL:</b> <b>₹ 190.50</b> (ATR Trailing retained)" in tg_atr

    # 3. OPTION_SL_FLOOR_HIT with T1_FLOOR
    trade_exit = _make_trade(phase="POST_T1")
    trade_exit["state"] = "CLOSED"
    trade_exit["stop_loss"] = 23928.20
    trade_exit["market_context"]["option_trailing"].update(
        phase="CLOSED", highest_milestone=2, booked_fraction=0.8, remaining_fraction=0.0,
        locked_option_sl=182.00, protection_mode="T1_FLOOR", premium_stop_source="T1_FLOOR",
        exit={"reason": "OPTION_SL_FLOOR_HIT", "stop_source": "T1_FLOOR", "option_close": 181.50},
    )
    discord_exit = format_trade_update_payload(trade_exit, 23928.00, "OPTION_SL_FLOOR_HIT")
    assert "T1 Trailing Stop Loss Hit. Final 20% Runner Closed (Score: 2 retained)." in discord_exit["embeds"][0]["description"]
    tg_exit = format_telegram_trade_update(trade_exit, 23928.00, "OPTION_SL_FLOOR_HIT")
    assert "T1 Trailing Stop Loss Hit. Final 20% Runner Closed (Score: 2 retained)." in tg_exit
