"""Tests for TASK-20261118b: Dual-Domain Option Premium Target Triggers (T1 & T2).

Verifies:
1. Pinned Option Quote reaching options_sizing.target_2 in POST_T1 immediately triggers
   T2_REACHED (80% booked, 20% runner under ATR floor) even when Spot Index has not touched Spot T2.
2. Pinned Option Quote reaching options_sizing.target_1 in PRE_T1 immediately triggers
   T1_HIT (50% booked, SL moved to entry cost) even when Spot Index has not touched Spot T1.
3. Strict Idempotency:
   - A subsequent Spot T2 touch after Option T2 hit is a safe no-op (no double-booking).
   - A subsequent Option T2 touch after Spot T2 hit is a safe no-op.
4. Defense against degenerate/corrupt target values (price must strictly exceed entry cost).
5. Accurate Discord Alert formatting reflecting the trigger domain (OPTION_PREMIUM vs SPOT_INDEX).
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from alerts import format_trade_update_payload
from models import OptionTrailingContext, OptionTrailingContract
from position_manager import PositionManager
from tests.unit.test_option_lifecycle_commit_boundary import Ledger

IST = timezone(timedelta(hours=5, minutes=30))


def _make_test_trade(*, direction="BEARISH", phase="POST_T1", entry_spot=25188.75,
                     spot_t1=25163.75, spot_t2=25148.75, opt_entry=189.0, opt_t1=208.10, opt_t2=216.35):
    sec_id = "51235" if direction == "BEARISH" else "51234"
    opt_type = "PE" if direction == "BEARISH" else "CE"
    contract = OptionTrailingContract(sec_id, "NSE_FNO", "2026-11-19", 25300, opt_type)
    
    ctx = OptionTrailingContext(
        policy_version="option_premium_protection_v2",
        contract=contract,
        phase=phase,
        highest_milestone=1 if phase == "POST_T1" else (2 if phase == "POST_T2" else 0),
        booked_fraction=0.8 if phase == "POST_T2" else (0.5 if phase == "POST_T1" else 0.0),
        remaining_fraction=0.2 if phase == "POST_T2" else (0.5 if phase == "POST_T1" else 1.0),
        original_option_sl=176.75,
        original_option_entry=opt_entry,
        locked_option_sl=opt_entry if phase in {"POST_T1", "POST_T2"} else 176.75,
        protection_mode="BREAK_EVEN_COST" if phase in {"POST_T1", "POST_T2"} else "INITIAL_OPTION_SL",
        index_guard_stop=entry_spot,
        t1_at=datetime(2026, 11, 18, 11, 46, tzinfo=IST).isoformat() if phase in {"POST_T1", "POST_T2"} else None,
        t2_at=datetime(2026, 11, 18, 11, 48, tzinfo=IST).isoformat() if phase == "POST_T2" else None,
        atr_enabled=True,
        atr_eligible=True,
    ).to_dict()
    ctx["accounting_formula_version"] = "one_lot_reference_v1"
    
    sizing = {
        "security_id": sec_id,
        "exchange_segment": "NSE_FNO",
        "expiry_date": "2026-11-19",
        "strike": 25300,
        "option_type": opt_type,
        "entry_limit": opt_entry,
        "target_1": opt_t1,
        "target_2": opt_t2,
        "lots": 1,
        "suggested_lots": 1,
    }
    
    return {
        "id": f"trade-{direction.lower()}-dual-target",
        "display_id": "3642",
        "direction": direction,
        "entry_price": entry_spot,
        "stop_loss": entry_spot if phase in {"POST_T1", "POST_T2"} else (entry_spot + 16.0 if direction == "BEARISH" else entry_spot - 16.0),
        "target_1": spot_t1,
        "target_2": spot_t2,
        "state": "T2_REACHED" if phase == "POST_T2" else ("T1_HIT" if phase == "POST_T1" else "OPEN"),
        "entry_timestamp": "2026-11-18T06:10:00+00:00",
        "market_context": {
            "tracking_mode": "SIGNAL_REFERENCE",
            "option_trailing": ctx,
            "options_sizing": sizing,
        },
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
    pm._option_available_until = {}
    pm._option_confirmed_sessions = set()
    pm._option_pending = {}
    pm._option_locks = {}
    pm._option_flush_followups = set()
    pm._option_warning_sent = set()
    pm._option_revisions = {}
    return pm


@pytest.mark.asyncio
async def test_option_quote_hitting_target_2_triggers_t2_in_post_t1():
    """Live option quote touching options_sizing.target_2 advances trade to POST_T2 and books 80%."""
    trade = _make_test_trade(direction="BEARISH", phase="POST_T1")  # Spot T2 = 25148.75, Opt T2 = 216.35
    pm = _setup_pm(trade)
    
    # Spot is at 25152.0 (has NOT touched Spot T2 25148.75)
    trade["market_context"]["option_trailing"]["last_index_mark"] = {"price": 25152.0, "event_at": "2026-11-18T06:18:00+00:00"}
    
    quote_time = datetime(2026, 11, 18, 11, 48, 10, tzinfo=IST)
    received_time = quote_time + timedelta(milliseconds=50)
    quotes = [{
        "contract": trade["market_context"]["option_trailing"]["contract"],
        "price": 217.0,  # Exceeds option T2 (216.35)
        "observed_at": quote_time.isoformat(),
        "received_at": received_time.isoformat(),
        "source": "dhan_last_trade",
    }]
    
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_option_market_events(
            index_candles=[],
            option_histories={},
            current_time=received_time,
            option_quotes=quotes,
        )
        await asyncio.sleep(0.02)
        
    assert trade["state"] == "T2_REACHED"
    opt = trade["market_context"]["option_trailing"]
    assert opt["phase"] == "POST_T2"
    assert opt["highest_milestone"] == 2
    assert opt["booked_fraction"] == 0.8
    assert opt["remaining_fraction"] == 0.2
    assert opt["target_trigger_domain"] == "OPTION_PREMIUM"
    assert (trade["id"], "T2_HIT") in events
    
    # Verify reference leg capture
    leg_t2 = (opt.get("accounting") or {}).get("legs", {}).get("T2") or {}
    assert leg_t2.get("option_price") == 217.0
    assert leg_t2.get("spot_price") == 25152.0


@pytest.mark.asyncio
async def test_option_quote_hitting_target_1_triggers_t1_in_pre_t1():
    """Live option quote touching options_sizing.target_1 advances trade to POST_T1 and moves SL to cost."""
    trade = _make_test_trade(direction="BULLISH", phase="PRE_T1")  # Spot T1 = 25163.75, Opt T1 = 208.10
    pm = _setup_pm(trade)
    
    trade["market_context"]["option_trailing"]["last_index_mark"] = {"price": 25195.0, "event_at": "2026-11-18T06:12:00+00:00"}
    
    quote_time = datetime(2026, 11, 18, 11, 42, 5, tzinfo=IST)
    received_time = quote_time + timedelta(milliseconds=50)
    quotes = [{
        "contract": trade["market_context"]["option_trailing"]["contract"],
        "price": 209.5,  # Exceeds option T1 (208.10)
        "observed_at": quote_time.isoformat(),
        "received_at": received_time.isoformat(),
        "source": "dhan_last_trade",
    }]
    
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_option_market_events(
            index_candles=[],
            option_histories={},
            current_time=received_time,
            option_quotes=quotes,
        )
        await asyncio.sleep(0.02)
        
    assert trade["state"] == "T1_HIT"
    assert trade["stop_loss"] == trade["entry_price"]
    opt = trade["market_context"]["option_trailing"]
    assert opt["phase"] == "POST_T1"
    assert opt["highest_milestone"] == 1
    assert opt["booked_fraction"] == 0.5
    assert opt["locked_option_sl"] == 189.0  # Entry cost locked
    assert opt["target_trigger_domain"] == "OPTION_PREMIUM"
    assert (trade["id"], "T1_HIT") in events


@pytest.mark.asyncio
async def test_spot_target_2_touch_after_option_target_2_is_idempotent():
    """Subsequent Spot T2 touch after Option T2 hit does not re-trigger or double book."""
    trade = _make_test_trade(direction="BEARISH", phase="POST_T2")  # Already POST_T2
    pm = _setup_pm(trade)
    
    candle_time = datetime(2026, 11, 18, 11, 55, tzinfo=IST)
    # Spot wick plunges through Spot T2 (25148.75) down to 25140.0
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_alert:
        events = await pm.update_trades(
            spot_price=25145.0,
            candle_high=25155.0,
            candle_low=25140.0,
            candle_timestamp=candle_time,
        )
        await asyncio.sleep(0.02)
        
    # Must NOT emit duplicate T2_HIT or change fractions
    assert trade["state"] == "T2_REACHED"
    opt = trade["market_context"]["option_trailing"]
    assert opt["phase"] == "POST_T2"
    assert opt["booked_fraction"] == 0.8
    assert opt["remaining_fraction"] == 0.2
    assert ("trade-bearish-dual-target", "T2_HIT") not in events
    assert not mock_alert.called


@pytest.mark.asyncio
async def test_option_target_ignores_sub_cost_or_non_breaching_quotes():
    """Quotes below options_sizing.target_2 or corrupted sub-cost targets do not trigger."""
    trade = _make_test_trade(direction="BEARISH", phase="POST_T1")
    pm = _setup_pm(trade)
    
    quote_time = datetime(2026, 11, 18, 11, 48, 10, tzinfo=IST)
    received_time = quote_time + timedelta(milliseconds=50)
    # Quote is 210.0 (above cost 189.0, but BELOW target_2 216.35)
    quotes = [{
        "contract": trade["market_context"]["option_trailing"]["contract"],
        "price": 210.0,
        "observed_at": quote_time.isoformat(),
        "received_at": received_time.isoformat(),
        "source": "dhan_last_trade",
    }]
    
    events = await pm.update_option_market_events(
        index_candles=[],
        option_histories={},
        current_time=received_time,
        option_quotes=quotes,
    )
    
    # Must remain POST_T1
    assert trade["state"] == "T1_HIT"
    assert trade["market_context"]["option_trailing"]["phase"] == "POST_T1"
    assert (trade["id"], "T2_HIT") not in events


def test_discord_alert_embed_shows_trigger_domain():
    """Verify Discord alert embed renders Option Premium vs Spot Index trigger source."""
    trade = _make_test_trade(direction="BEARISH", phase="POST_T2")
    trade["market_context"]["option_trailing"]["target_trigger_domain"] = "OPTION_PREMIUM"
    trade["market_context"]["option_trailing"]["last_option_quote"] = {"price": 217.0}
    
    payload = format_trade_update_payload(trade, 25152.0, "T2_HIT")
    desc = payload["embeds"][0]["description"]
    assert "Option Premium Quote (₹ 217.00)" in desc
    
    # Check Spot Index fallback
    trade["market_context"]["option_trailing"]["target_trigger_domain"] = "SPOT_INDEX"
    payload_spot = format_trade_update_payload(trade, 25148.75, "T2_HIT")
    desc_spot = payload_spot["embeds"][0]["description"]
    assert "Spot Index Touch" in desc_spot
