"""Unit tests for Pre-T1 Time-Stop / Half-SL Tightening (0-1 DTE)."""

import asyncio
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from execution.order_manager import OrderManager
from execution.signal_dispatch import SignalDispatcher
from models import OptionOrderBracket, OptionTrailingContract, OptionTrailingContext
from position_manager import PositionManager
from tests.unit.test_option_lifecycle_commit_boundary import Ledger


IST = timezone(timedelta(hours=5, minutes=30))


class ImmutableBracketLedger(Ledger):
    """Enforces PostgreSQL apply_option_lifecycle_transition immutability invariants."""

    def __init__(self, initial_opt=None):
        super().__init__()
        self._baseline = deepcopy(initial_opt) if isinstance(initial_opt, dict) else None

    def apply_option_lifecycle_transition(self, trade_id, revision, event_id, payload):
        incoming = payload["option_trailing"]
        old = self.rows[-1]["option_trailing"] if self.rows else self._baseline
        if old is not None:
            for immutable_key in (
                "policy_version",
                "contract",
                "original_option_sl",
                "original_option_entry",
                "entry_premium_basis_source",
                "entry_premium_basis_at",
            ):
                if incoming.get(immutable_key) != old.get(immutable_key):
                    raise ValueError("Pinned contract and original premium bracket are immutable")
            if (
                old.get("locked_option_sl") is not None
                and (
                    incoming.get("locked_option_sl") is None
                    or float(incoming["locked_option_sl"]) < float(old["locked_option_sl"])
                )
            ):
                raise ValueError("Locked premium stop cannot decrease")
            if (
                incoming.get("locked_option_sl") is not None
                and float(incoming["locked_option_sl"]) < float(old["original_option_sl"])
            ):
                raise ValueError("Locked premium stop cannot be below the original floor")
        result = super().apply_option_lifecycle_transition(trade_id, revision, event_id, payload)
        self._baseline = deepcopy(result["option_trailing"])
        return result


class _StatefulSupabaseMock:
    """In-memory active_trades + trade_analytics store for restart persistence tests."""

    def __init__(self):
        self.active_trades = {}
        self.trade_analytics = {}

    def table(self, name):
        store = self.active_trades if name == "active_trades" else self.trade_analytics
        return _TableOp(store)


class _TableOp:
    def __init__(self, store):
        self._store = store
        self._mode = "select"
        self._payload = None
        self._eq_id = None
        self._in_ids = None

    def select(self, *_args, **_kwargs):
        self._mode = "select"
        return self

    def update(self, payload):
        self._mode = "update"
        self._payload = deepcopy(payload)
        return self

    def eq(self, col, val):
        if col == "id":
            self._eq_id = str(val)
        return self

    def in_(self, col, vals):
        if col == "id":
            self._in_ids = {str(v) for v in vals}
        return self

    def execute(self):
        if self._mode == "select":
            if self._eq_id is not None:
                row = self._store.get(self._eq_id)
                return SimpleNamespace(data=[deepcopy(row)] if row else [])
            if self._in_ids is not None:
                return SimpleNamespace(
                    data=[deepcopy(r) for k, r in self._store.items() if k in self._in_ids]
                )
            return SimpleNamespace(data=[deepcopy(r) for r in self._store.values()])
        if self._mode == "update" and self._eq_id is not None:
            row = self._store.setdefault(self._eq_id, {"id": self._eq_id})
            row.update(deepcopy(self._payload))
            return SimpleNamespace(data=[deepcopy(row)])
        return SimpleNamespace(data=[])


async def _drain_pm(pm):
    if pm._trade_writes:
        await asyncio.gather(*tuple(pm._trade_writes.values()))
    flush_tasks = getattr(pm, "_option_flush_tasks", None) or {}
    if flush_tasks:
        await asyncio.gather(*tuple(flush_tasks.values()))


def _make_trade(
    *,
    trade_id="trade-1",
    direction="BULLISH",
    entry_price=24000.0,
    stop_loss=23960.0,
    target_1=24080.0,
    target_2=24160.0,
    state="OPEN",
    entry_ts="2026-04-07T04:30:00+00:00",  # 10:00 IST on 2026-04-07
    expiry_date="2026-04-07",  # 0 DTE
    option_entry=200.0,
    option_sl=160.0,
    locked_option_sl=160.0,
    initial_sl=None,
    include_option_trailing=True,
):
    market_context = {
        "initial_sl": float(initial_sl if initial_sl is not None else stop_loss),
        "options_sizing": {
            "expiry_date": expiry_date,
            "entry_limit": option_entry,
            "option_sl": option_sl,
        },
    }
    if include_option_trailing:
        opt_ctx = OptionTrailingContext(
            policy_version="option_premium_protection_v2",
            contract=OptionTrailingContract(
                "12345",
                "NSE_FNO",
                expiry_date,
                24000,
                "CE" if direction == "BULLISH" else "PE",
            ),
            phase="PRE_T1" if state == "OPEN" else "POST_T1",
            highest_milestone=0 if state == "OPEN" else 1,
            booked_fraction=0.0 if state == "OPEN" else 0.5,
            remaining_fraction=1.0 if state == "OPEN" else 0.5,
            original_option_sl=option_sl,
            original_option_entry=option_entry,
            entry_premium_basis_source="REFERENCE_ENTRY_LIMIT",
            entry_premium_basis_at=entry_ts,
            locked_option_sl=locked_option_sl,
            protection_mode="INITIAL_OPTION_SL" if state == "OPEN" else "BREAK_EVEN_COST",
            premium_stop_source="INITIAL_OPTION_SL" if state == "OPEN" else "BREAK_EVEN_COST",
            index_guard_stop=stop_loss,
            activated_at=entry_ts,
        ).to_dict()
        market_context["option_trailing"] = opt_ctx
    trade = {
        "id": trade_id,
        "display_id": "T1",
        "direction": direction,
        "entry_price": entry_price,
        "stop_loss": stop_loss,
        "target_1": target_1,
        "target_2": target_2,
        "state": state,
        "entry_timestamp": entry_ts,
        "market_context": market_context,
    }
    if initial_sl is not None:
        trade["initial_sl"] = initial_sl
    return trade


def _make_pm(trade=None, *, supabase_client=None):
    """Create a PositionManager wired to ImmutableBracketLedger + stateful Supabase double."""
    db = supabase_client or _StatefulSupabaseMock()
    pm = object.__new__(PositionManager)
    pm.supabase = db
    pm._supabase_lock = None
    pm.candle_source = None
    pm.is_initialized = True
    pm.active_trades = [trade] if trade is not None else []
    pm._trade_writes = {}
    pm._trade_alerts = {}
    pm._context_locks = {}
    pm._pending_target_milestones = {}
    pm._pending_atr_trailing_context = {}
    pm._pending_reference_registrations = {}
    pm._last_candle_write = {}
    pm._last_spot = None
    pm._last_spot_at = None
    initial_opt = (
        (trade.get("market_context") or {}).get("option_trailing")
        if isinstance(trade, dict)
        else None
    )
    pm.analytics = ImmutableBracketLedger(initial_opt=initial_opt)
    pm.analytics.log_exit = MagicMock()
    pm._option_available_until = defaultdict(lambda: datetime(2099, 1, 1, tzinfo=IST))
    if trade is not None:
        tid = str(trade["id"])
        db.active_trades[tid] = deepcopy(
            {k: v for k, v in trade.items() if k != "market_context"}
        )
        db.trade_analytics[tid] = {
            "id": tid,
            "result_state": "OPEN",
            "score": None,
            "market_context": deepcopy(trade.get("market_context") or {}),
        }
    return pm


@pytest.mark.asyncio
async def test_bullish_0dte_tightens_spot_and_locked_option_sl_keeping_original_immutable():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        target_1=24080.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",  # 0 DTE
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm = _make_pm(trade)

    t_35 = entry_dt + timedelta(minutes=35)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm.update_trades(24010.0, event_time=t_35)
        await _drain_pm(pm)

    assert trade["stop_loss"] == 23980.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0  # Immutable for PostgreSQL RPC
    assert opt["previous_locked_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 180.0
    assert opt["index_guard_stop"] == 23980.0
    assert opt["pre_t1_sl_tightened"] is True
    assert trade["market_context"]["pre_t1_sl_tightened"] is True
    # Confirm RPC committed cleanly without wedging _option_pending
    assert len(pm.analytics.rows) == 1
    assert pm.analytics.rows[-1]["option_trailing"]["locked_option_sl"] == 180.0
    assert pm.analytics.rows[-1]["option_trailing"]["original_option_sl"] == 160.0
    assert not pm._option_pending.get(trade["id"])

    # Repeat ticks at 40m and 50m must NOT halve again (idempotent)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=40))
        await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=50))
        await _drain_pm(pm)
    assert trade["stop_loss"] == 23980.0
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 180.0
    assert len(pm.analytics.rows) == 1


@pytest.mark.asyncio
async def test_bearish_1dte_tightens_spot_and_locked_option_sl_and_is_idempotent():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BEARISH",
        entry_price=24000.0,
        stop_loss=24050.0,
        target_1=23900.0,
        target_2=23800.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-08",  # 1 DTE
        option_entry=180.0,
        option_sl=140.0,
        locked_option_sl=140.0,
    )
    pm = _make_pm(trade)

    t_36 = entry_dt + timedelta(minutes=36)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm.update_trades(23990.0, event_time=t_36)
        await _drain_pm(pm)

    assert trade["stop_loss"] == 24025.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 140.0
    assert opt["locked_option_sl"] == 160.0
    assert opt["index_guard_stop"] == 24025.0
    assert opt["pre_t1_sl_tightened"] is True
    assert not pm._option_pending.get(trade["id"])

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm.update_trades(23990.0, event_time=entry_dt + timedelta(minutes=45))
        await _drain_pm(pm)
    assert trade["stop_loss"] == 24025.0
    assert opt["original_option_sl"] == 140.0
    assert opt["locked_option_sl"] == 160.0


@pytest.mark.asyncio
async def test_pre_t1_option_quote_breaches_tightened_locked_option_sl():
    """Option quote between original_option_sl (160) and tightened locked_option_sl (180) triggers SL_HIT."""
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        target_1=24080.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm = _make_pm(trade)

    t_35 = entry_dt + timedelta(minutes=35)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm.update_trades(24005.0, event_time=t_35)
        await _drain_pm(pm)

    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 180.0

    def _quote(price, at_dt):
        return {
            "contract": {
                "security_id": "12345",
                "exchange_segment": "NSE_FNO",
                "expiry": "2026-04-07",
                "strike": 24000,
                "option_type": "CE",
            },
            "price": price,
            "observed_at": at_dt.isoformat(),
            "received_at": at_dt.isoformat(),
            "source": "dhan_last_trade",
        }

    # Quote above tightened locked_option_sl (185 > 180) does not exit
    t_36 = entry_dt + timedelta(minutes=36)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        events_ok = await pm.update_option_market_events(
            [], {}, current_time=t_36, option_quotes=[_quote(185.0, t_36)]
        )
        await _drain_pm(pm)
    assert events_ok == []
    assert trade["state"] == "OPEN"

    # Quote at 175 (<= tightened 180, > original 160) closes in OPTION_PREMIUM domain
    t_37 = entry_dt + timedelta(minutes=37)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        events_exit = await pm.update_option_market_events(
            [], {}, current_time=t_37, option_quotes=[_quote(175.0, t_37)]
        )
        await _drain_pm(pm)

    assert ("trade-1", "SL_HIT") in events_exit
    assert trade["state"] == "CLOSED"
    assert opt["exit"]["stop_domain"] == "OPTION_PREMIUM"
    assert opt["exit"]["option_stop"] == 180.0
    assert opt["exit_trigger"]["effective_stop"] == 180.0
    assert opt["exit"]["reason"] == "SL_HIT"
    assert not pm._option_pending.get(trade["id"])


@pytest.mark.asyncio
async def test_restart_reload_idempotency_for_option_and_spot_trades():
    """Reloading from persisted state after minute-35 tightening must NOT double-halve SL."""
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)

    # 1. Option-policy path: reload from committed Ledger snapshot + active_trades stop_loss
    opt_trade = _make_trade(
        trade_id="opt-restart",
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm_opt = _make_pm(opt_trade)
    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm_opt.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=35))
        await _drain_pm(pm_opt)

    committed = pm_opt.analytics.rows[-1]
    assert committed["stop_loss"] == 23980.0
    assert committed["option_trailing"]["pre_t1_sl_tightened"] is True

    # Simulate restart where top-level pre_t1_* was not written by RPC, only option_trailing
    db_opt = _StatefulSupabaseMock()
    db_opt.active_trades["opt-restart"] = {
        "id": "opt-restart",
        "display_id": "T1",
        "direction": "BULLISH",
        "entry_price": 24000.0,
        "stop_loss": committed["stop_loss"],
        "target_1": 24080.0,
        "target_2": 24160.0,
        "state": "OPEN",
        "entry_timestamp": entry_dt.astimezone(timezone.utc).isoformat(),
    }
    db_opt.trade_analytics["opt-restart"] = {
        "id": "opt-restart",
        "result_state": "OPEN",
        "score": None,
        "market_context": {
            "options_sizing": deepcopy(opt_trade["market_context"]["options_sizing"]),
            "option_trailing": deepcopy(committed["option_trailing"]),
        },
    }
    pm_opt_reloaded = _make_pm(supabase_client=db_opt)
    pm_opt_reloaded._initialize_db()
    reloaded_opt_trade = pm_opt_reloaded.active_trades[0]
    pm_opt_reloaded.analytics = ImmutableBracketLedger(
        initial_opt=reloaded_opt_trade["market_context"]["option_trailing"]
    )
    pm_opt_reloaded.analytics.revision = committed["option_trailing"]["revision"]

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm_opt_reloaded.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=40))
        await _drain_pm(pm_opt_reloaded)
    assert reloaded_opt_trade["stop_loss"] == 23980.0
    assert reloaded_opt_trade["market_context"]["option_trailing"]["locked_option_sl"] == 180.0

    # 2. Spot-only path: _persist_trade_context persists pre_t1_* into trade_analytics
    spot_trade = _make_trade(
        trade_id="spot-restart",
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        include_option_trailing=False,
    )
    # Remove initial_sl from top-level trade dict to mirror _initialize_db reload
    spot_trade.pop("initial_sl", None)
    db_spot = _StatefulSupabaseMock()
    pm_spot = _make_pm(spot_trade, supabase_client=db_spot)
    await pm_spot.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=35))
    await _drain_pm(pm_spot)

    assert db_spot.active_trades["spot-restart"]["stop_loss"] == 23980.0
    assert db_spot.trade_analytics["spot-restart"]["market_context"]["pre_t1_sl_tightened"] is True

    pm_spot_reloaded = _make_pm(supabase_client=db_spot)
    pm_spot_reloaded._initialize_db()
    reloaded_spot_trade = pm_spot_reloaded.active_trades[0]
    await pm_spot_reloaded.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=42))
    await _drain_pm(pm_spot_reloaded)
    assert reloaded_spot_trade["stop_loss"] == 23980.0


@pytest.mark.asyncio
async def test_signal_dispatcher_syncs_paper_active_spot_sl_on_pre_t1_tightening(tmp_path):
    """OrderRecord.active_spot_sl ratchets one-way when PositionManager tightens pre-T1 SL."""
    entry_dt = datetime(2026, 12, 8, 10, 0, tzinfo=IST)
    trade = _make_trade(
        trade_id="paper-trade-1",
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        target_1=24080.0,
        target_2=24160.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-12-08",
    )
    trade["signal_uuid"] = "sig-1"
    pm = _make_pm(trade)
    pm.sync_execution = AsyncMock(return_value=True)

    orders = OrderManager(broker=None, journal_path=tmp_path / "orders.json")
    dispatcher = SignalDispatcher(orders, pm)
    bracket = OptionOrderBracket(
        security_id="12345",
        expiry_date="2026-12-08",
        strike=24000,
        option_type="CE",
        entry_limit=200.0,
        synthetic_spot_sl=23960.0,
        catastrophic_opt_sl=160.0,
        target_1=230.0,
        target_2=260.0,
        lots=1,
        greeks=None,
        is_valid=True,
        lot_size=65,
        signal_id="sig-1",
        spot_entry=24000.0,
        spot_target_1=24080.0,
        spot_target_2=24160.0,
    )
    with patch("execution.order_manager._exchange_date", return_value=entry_dt.date()):
        record = orders.dispatch_bracket(bracket)
        orders.observe_quote(record.correlation_id, 198.0, bid=197.5, spot=24000.0)
        assert record.status == "FILLED"
        assert record.active_spot_sl == 23960.0

        sig_stub = SimpleNamespace(
            id="sig-1",
            trade_id="paper-trade-1",
            market_context=trade["market_context"],
            bracket=bracket,
        )
        dispatcher._signals[record.correlation_id] = (sig_stub, None)

        with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
            await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=35))
            await _drain_pm(pm)
        await dispatcher.on_spot(24010.0)

    assert trade["stop_loss"] == 23980.0
    assert record.active_spot_sl == 23980.0
    assert sig_stub.market_context["execution"]["active_spot_sl"] == 23980.0


@pytest.mark.asyncio
async def test_under_35_minutes_untouched():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm = _make_pm(trade)

    t_34 = entry_dt + timedelta(minutes=34, seconds=59)
    await pm.update_trades(24010.0, event_time=t_34)

    assert trade["stop_loss"] == 23960.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_over_1_dte_untouched():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-09",  # 2 DTE (> max_dte=1)
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm = _make_pm(trade)

    await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=45))

    assert trade["stop_loss"] == 23960.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_post_t1_trade_untouched():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=24000.0,
        state="T1_HIT",
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=200.0,
    )
    pm = _make_pm(trade)

    await pm.update_trades(24050.0, event_time=entry_dt + timedelta(minutes=45))

    assert trade["stop_loss"] == 24000.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["locked_option_sl"] == 200.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_existing_tighter_stop_never_loosened():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23990.0,
        initial_sl=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=190.0,
    )
    pm = _make_pm(trade)

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=40))
        await _drain_pm(pm)

    assert trade["stop_loss"] == 23990.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 190.0
    assert trade["market_context"]["pre_t1_sl_tightened"] is True
    assert not pm._option_pending.get(trade["id"])


@pytest.mark.asyncio
async def test_disabled_flag_untouched():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        option_entry=200.0,
        option_sl=160.0,
        locked_option_sl=160.0,
    )
    pm = _make_pm(trade)

    with patch("position_manager.settings.pre_t1_sl_tighten_enabled", False, create=True):
        await pm.update_trades(24010.0, event_time=entry_dt + timedelta(minutes=45))

    assert trade["stop_loss"] == 23960.0
    opt = trade["market_context"]["option_trailing"]
    assert opt["original_option_sl"] == 160.0
    assert opt["locked_option_sl"] == 160.0
    assert not trade["market_context"].get("pre_t1_sl_tightened")


@pytest.mark.asyncio
async def test_tightened_sl_triggers_sl_hit_on_breach():
    entry_dt = datetime(2026, 4, 7, 10, 0, tzinfo=IST)
    trade = _make_trade(
        direction="BULLISH",
        entry_price=24000.0,
        stop_loss=23960.0,
        entry_ts=entry_dt.astimezone(timezone.utc).isoformat(),
        expiry_date="2026-04-07",
        include_option_trailing=False,
    )
    pm = _make_pm(trade)

    with patch("position_manager.send_trade_update", new=AsyncMock()):
        events = await pm.update_trades(23975.0, event_time=entry_dt + timedelta(minutes=35))
        await _drain_pm(pm)

    assert trade["stop_loss"] == 23980.0
    assert trade["state"] == "CLOSED"
    assert ("trade-1", "SL_HIT") in events
