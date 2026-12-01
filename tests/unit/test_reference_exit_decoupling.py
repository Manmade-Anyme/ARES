"""Recorded stops close regardless of broker execution status or lot allocation."""
from copy import deepcopy
from datetime import timedelta

import pytest

from tests.unit.test_option_atr_lifecycle_comprehensive import (
    IST,
    _make_pm,
    _make_signal,
    _mock_trade_from_signal,
)


def reference_premium_trade():
    trade = _mock_trade_from_signal(_make_signal())
    trade.update(state="T1_HIT", stop_loss=trade["entry_price"])
    opt = trade["market_context"]["option_trailing"]
    event_at = "2026-11-23T05:38:09+00:00"
    opt.update(
        policy_version="option_premium_protection_v2",
        accounting_formula_version="one_lot_reference_v1",
        phase="POST_T1", highest_milestone=1, booked_fraction=.5, remaining_fraction=.5,
        original_option_entry=87.2, original_option_sl=78.0, locked_option_sl=87.2,
        protection_mode="BREAK_EVEN_COST", premium_stop_source="BREAK_EVEN_COST",
        execution_status="REFERENCE_TRIGGERED_NO_BROKER_FILL",
        monitoring_status="UNAVAILABLE",
        accounting={"legs": {"T1": {"event_at": event_at, "spot_price": 22527.1,
                                    "option_price": 101.0, "approximate": False}}},
    )
    trigger = {
        "domain": "OPTION_PREMIUM", "source": "dhan_last_trade",
        "event_at": event_at, "price": 85.8, "effective_stop": 87.2,
        "stop_source": "BREAK_EVEN_COST", "reason": "STOPPED_OUT_AT_BE",
    }
    protective = {
        "reason": "STOPPED_OUT_AT_BE", "stop_domain": "OPTION_PREMIUM",
        "source": "dhan_last_trade", "event_at": event_at,
        "option_close": 85.8, "option_stop": 87.2, "effective_stop": 87.2,
        "trigger_price": 85.8, "stop_source": "BREAK_EVEN_COST",
    }
    opt["exit_trigger"] = trigger
    opt["protective_option_exit"] = protective
    opt["ambiguous_index_touch"] = {
        "kind": "T2_ENTRY", "source_minute": "2026-11-23T05:38:00+00:00",
        "event_at": event_at, "status": "ORDER_UNKNOWN",
        "protective_option_exit": deepcopy(protective),
    }
    return trade, opt, event_at


@pytest.mark.asyncio
async def test_reference_premium_exit_finalizes_after_ambiguity_grace():
    pm = _make_pm()
    trade, opt, event_at = reference_premium_trade()
    pm.active_trades = [trade]
    event = __import__("oi_watch_context").parse_candle_timestamp(event_at)

    healed = await pm.heal_stranded_option_exits(
        apply=True, grace_seconds=60, now=event + timedelta(minutes=5))

    assert healed == [(trade["id"], "STOPPED_OUT_AT_BE")]
    assert trade["state"] == "CLOSED"
    assert opt["phase"] == "CLOSED"
    assert opt["remaining_fraction"] == 0.0
    assert opt["exit"]["reason"] == "STOPPED_OUT_AT_BE"
    assert opt["exit"]["exit_reason"] == "STOPPED_OUT_AT_BE"
    assert opt["exit"]["option_close"] == 85.8
    assert opt["exit"]["effective_stop"] == 87.2
    assert opt["accounting"]["legs"]["EXIT"]["option_price"] == 85.8
    assert opt["accounting"]["option_total_points"] == pytest.approx(6.2)
    assert opt["monitoring_detail"].startswith("Position closed at break-even cost basis")
    persisted = pm.analytics.rows[-1]
    assert persisted["active_state"] == "CLOSED"
    assert persisted["exit_reason"] == "STOPPED_OUT_AT_BE"
    assert persisted["exit_price"] is None
    assert persisted["option_pnl_points"] == pytest.approx(6.2)
    alerts = opt["alert_events"]
    assert any(item.get("snapshot", {}).get("update_type") == "STOPPED_OUT_AT_BE"
               for item in alerts.values())


@pytest.mark.asyncio
async def test_zero_lot_reference_exit_is_not_gated_by_execution_status():
    pm = _make_pm()
    trade, opt, event_at = reference_premium_trade()
    trade["market_context"]["options_sizing"] = {"lots": 0, "final_lots": 0}
    pm.active_trades = [trade]
    event = __import__("oi_watch_context").parse_candle_timestamp(event_at)

    await pm.heal_stranded_option_exits(
        apply=True, grace_seconds=0, now=event + timedelta(seconds=1))
    assert trade["state"] == "CLOSED"
    assert opt["execution_status"] == "REFERENCE_TRIGGERED_NO_BROKER_FILL"


@pytest.mark.asyncio
async def test_recorded_exit_inside_grace_is_left_for_ordered_evidence():
    pm = _make_pm()
    trade, opt, event_at = reference_premium_trade()
    pm.active_trades = [trade]
    event = __import__("oi_watch_context").parse_candle_timestamp(event_at)

    healed = await pm.heal_stranded_option_exits(
        apply=True, grace_seconds=120, now=event + timedelta(seconds=30))
    assert healed == []
    assert trade["state"] == "T1_HIT"
    assert not opt.get("exit")


class _UpdateTable:
    def __init__(self, name, writes):
        self.name, self.writes = name, writes
        self.payload = None

    def update(self, payload):
        self.payload = payload
        return self

    def eq(self, *_args):
        return self

    def execute(self):
        self.writes.append((self.name, self.payload))
        return type("Response", (), {"data": [{}]})()


class _RepairSupabase:
    def __init__(self):
        self.writes = []

    def table(self, name):
        return _UpdateTable(name, self.writes)


@pytest.mark.asyncio
async def test_half_committed_phase_closed_rows_are_reconciled_directly():
    pm = _make_pm()
    trade, opt, event_at = reference_premium_trade()
    opt.update(phase="CLOSED", remaining_fraction=0.0,
               exit={"reason": "STOPPED_OUT_AT_BE", "exit_reason": "STOPPED_OUT_AT_BE",
                     "stop_domain": "OPTION_PREMIUM", "event_at": event_at,
                     "option_close": 85.8, "effective_stop": 87.2})
    pm.active_trades = [trade]
    pm.supabase = _RepairSupabase()
    event = __import__("oi_watch_context").parse_candle_timestamp(event_at)

    healed = await pm.heal_stranded_option_exits(
        apply=True, grace_seconds=0, now=event + timedelta(seconds=1))

    assert healed == [(trade["id"], "STOPPED_OUT_AT_BE")]
    writes = {name: payload for name, payload in pm.supabase.writes}
    assert writes["active_trades"]["state"] == "CLOSED"
    assert writes["active_trades"]["exit_type"] == "STOPPED_OUT_AT_BE"
    assert writes["trade_analytics"]["result_state"] == "STOPPED_OUT_AT_BE"
    assert "exit_price" not in writes["active_trades"]
    assert "exit_price" not in writes["trade_analytics"]
    assert opt["alert_events"]


@pytest.mark.asyncio
async def test_reference_index_guard_exit_finalizes_with_recorded_index_price():
    pm = _make_pm()
    trade, opt, event_at = reference_premium_trade()
    opt.pop("protective_option_exit")
    opt.pop("ambiguous_index_touch")
    opt["exit_trigger"] = {
        "domain": "SPOT_INDEX", "event_at": event_at, "price": trade["entry_price"],
        "effective_stop": trade["entry_price"], "reason": "STOPPED_OUT_AT_BE",
    }
    opt["observed_index_guard_exit"] = {
        "event_at": event_at, "index_price": trade["entry_price"],
    }
    pm.active_trades = [trade]
    event = __import__("oi_watch_context").parse_candle_timestamp(event_at)

    await pm.heal_stranded_option_exits(
        apply=True, grace_seconds=0, now=event + timedelta(seconds=1))
    assert trade["state"] == "CLOSED"
    assert opt["exit"]["stop_domain"] == "SPOT_INDEX"
    assert opt["exit"]["index_price"] == trade["entry_price"]
    assert opt["exit"]["exited_fraction"] == 0.5
    assert pm.analytics.rows[-1]["exit_price"] == trade["entry_price"]
    assert pm.analytics.rows[-1]["exit_reason"] == "STOPPED_OUT_AT_BE"


@pytest.mark.asyncio
async def test_exit_trigger_only_premium_close_is_not_misread_as_spot_index():
    pm = _make_pm()
    trade, opt, event_at = reference_premium_trade()
    opt.pop("protective_option_exit")
    opt.pop("ambiguous_index_touch")
    # Only the exit_trigger survives: it carries `domain`/`price`, not
    # `stop_domain`/`option_close`. A reader that ignores `domain` would
    # misclassify this as a SPOT_INDEX close and write the spot entry price.
    opt["exit_trigger"] = {
        "domain": "OPTION_PREMIUM", "source": "dhan_last_trade",
        "event_at": event_at, "price": 85.8, "effective_stop": 87.2,
        "stop_source": "BREAK_EVEN_COST", "reason": "STOPPED_OUT_AT_BE",
    }
    pm.active_trades = [trade]
    event = __import__("oi_watch_context").parse_candle_timestamp(event_at)

    await pm.heal_stranded_option_exits(
        apply=True, grace_seconds=0, now=event + timedelta(seconds=1))

    assert trade["state"] == "CLOSED"
    assert opt["exit"]["stop_domain"] == "OPTION_PREMIUM"
    assert opt["exit"]["option_close"] == 85.8
    assert pm.analytics.rows[-1]["exit_price"] is None
    assert pm.analytics.rows[-1]["exit_reason"] == "STOPPED_OUT_AT_BE"
