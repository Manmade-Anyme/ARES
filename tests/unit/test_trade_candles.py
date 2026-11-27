"""Unit tests for SpanQuant candle payload building (index + option)."""
import threading
from copy import deepcopy
from types import SimpleNamespace

import pytest

from position_manager import PositionManager
from trade_candles import build_trade_candles, parse_ohlc_rows

ENTRY = "2026-11-16T09:30:30+05:30"
EXIT = "2026-11-16T09:32:10+05:30"


def candle(minutes, open_=100, high=105, low=95, close=101, volume=1000):
    # minutes offset from 09:30
    ts = f"2026-11-16T09:{30 + minutes:02d}:00+05:30"
    return {"timestamp": ts, "open": open_, "high": high, "low": low,
            "close": close, "volume": volume}


def _prices(values):
    return [{"timestamp": f"2026-11-16T09:{30 + m:02d}:00+05:30",
             "open": o, "high": h, "low": l, "close": c, "volume": v}
            for m, (o, h, l, c, v) in enumerate(values)]


def test_parse_ohlc_rows_reshapes_dhan_arrays():
    data = {
        "start_Time": ["2026-11-16T09:30:00+05:30"],
        "open": [100], "high": [105], "low": [95], "close": [101], "volume": [1234],
    }
    rows = parse_ohlc_rows(data)
    assert rows == [{"timestamp": "2026-11-16T09:30:00+05:30", "open": 100,
                     "high": 105, "low": 95, "close": 101, "volume": 1234}]


def test_parse_ohlc_rows_rejects_unequal_arrays():
    data = {"timestamp": ["a", "b"], "open": [1], "high": [2], "low": [3],
            "close": [4], "volume": [5]}
    assert parse_ohlc_rows(data) == []


def test_build_trade_candles_marks_entry_and_exit():
    rows = _prices([(100, 105, 95, 101, 10), (101, 106, 100, 103, 11), (103, 108, 101, 104, 12)])
    out = build_trade_candles(rows, ENTRY, EXIT, "sig-1", terminal=True)
    assert [c["id"] for c in out] == ["c-sig-1-1", "c-sig-1-2", "c-sig-1-3"]
    assert out[0]["is_marker"] is True and out[0]["marker_text"] == "E"
    assert out[1]["is_marker"] is False and out[1]["marker_text"] is None
    assert out[2]["is_marker"] is True and out[2]["marker_text"] == "X"
    assert all(c["timestamp"].endswith("+05:30") for c in out)


def test_build_trade_candles_mid_candle_entry_keeps_overlap():
    # Entry at 09:30:30 must still include the 09:30 candle that started before it.
    rows = _prices([(100, 105, 95, 101, 10), (101, 106, 100, 103, 11)])
    out = build_trade_candles(rows, ENTRY, None, "sig-1", terminal=False)
    assert out[0]["timestamp"] == "2026-11-16T09:30:00+05:30"
    assert out[0]["marker_text"] == "E"
    assert all(c["marker_text"] != "X" for c in out)


def test_build_trade_candles_same_minute_entry_exit():
    rows = _prices([(100, 105, 95, 101, 10)])
    out = build_trade_candles(rows, "2026-11-16T09:30:10+05:30",
                              "2026-11-16T09:30:50+05:30", "sig-1", terminal=True)
    assert len(out) == 1
    assert out[0]["marker_text"] == "E/X"


def test_build_trade_candles_drops_malformed_rows():
    rows = [
        candle(0, open_=0, high=105, low=95, close=101),  # open <= 0
        candle(1, open_=101, high=90, low=95, close=103),  # high < low
        candle(2, open_=103, high=108, low=101, close=104),
        {"timestamp": "not-a-time", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 0},
    ]
    out = build_trade_candles(rows, ENTRY, None, "sig-1", terminal=False)
    assert [c["timestamp"] for c in out] == ["2026-11-16T09:32:00+05:30"]


def test_build_trade_candles_returns_empty_for_bad_timestamps():
    assert build_trade_candles([], "garbage", None, "sig-1") == []
    assert build_trade_candles([], ENTRY, "garbage", "sig-1", terminal=True) == []


def test_build_trade_candles_exit_before_entry():
    rows = _prices([(100, 105, 95, 101, 10)])
    assert build_trade_candles(rows, EXIT, ENTRY, "sig-1", terminal=True) == []


class FakeSupabase:
    def __init__(self, context):
        self.context = deepcopy(context)
        self.writes = []

    def table(self, name):
        return self

    def select(self, cols):
        return self

    def eq(self, *args):
        return self

    def execute(self):
        class _Result:
            pass
        _Result.data = [{"market_context": deepcopy(self.context)}]
        return _Result

    def update(self, data):
        self.writes.append(deepcopy(data))
        return self


def _bare_manager(fake_supabase):
    pm = PositionManager.__new__(PositionManager)
    pm.supabase = fake_supabase
    pm._supabase_lock = threading.RLock()
    pm._context_locks = {}
    pm.candle_source = None
    return pm


def test_persist_trade_context_keeps_existing_keys():
    fake = FakeSupabase({
        "options_sizing": {"suggested_lots": 1},
        "atr_trailing": {"phase": "POST_T1"},
        "option_trailing": {"phase": "ACTIVE"},
    })
    pm = _bare_manager(fake)
    pm._persist_trade_context("t1", candles=[{"id": "c-1-1"}], option_candles=[{"id": "c-1-1"}], live_spot=24100.5)
    written = fake.writes[0]["market_context"]
    assert written["options_sizing"] == {"suggested_lots": 1}
    assert written["atr_trailing"] == {"phase": "POST_T1"}
    assert written["option_trailing"] == {"phase": "ACTIVE"}
    assert written["candles"] == [{"id": "c-1-1"}]
    assert written["option_candles"] == [{"id": "c-1-1"}]
    assert written["live_spot"] == 24100.5


def test_persist_trade_context_empty_values_do_not_overwrite():
    fake = FakeSupabase({"candles": [{"id": "existing"}], "live_spot": 1.0})
    pm = _bare_manager(fake)
    pm._persist_trade_context("t1", candles=None, option_candles=None, live_spot=None)
    # Nothing changed: the early-return guard skipped the write entirely.
    assert fake.writes == []


def test_candle_option_contract_resolves_from_sizing():
    trade = {"market_context": {"options_sizing": {
        "security_id": "51333", "expiry_date": "2026-11-26", "strike": 23150,
        "option_type": "CE",
    }}}
    contract = PositionManager._candle_option_contract(trade)
    assert contract == {"security_id": "51333", "exchange_segment": "NSE_FNO",
                        "expiry_date": "2026-11-26", "strike": 23150, "option_type": "CE"}


def test_candle_option_contract_prefers_lifecycle_contract():
    trade = {"market_context": {
        "option_trailing": {"contract": {
            "security_id": "51333", "exchange_segment": "NSE_FNO", "expiry": "2026-11-26",
            "strike": 23150, "option_type": "PE",
        }},
        "options_sizing": {"security_id": "999", "expiry_date": "2026-11-26",
                           "strike": 23000, "option_type": "CE"},
    }}
    contract = PositionManager._candle_option_contract(trade)
    assert contract["option_type"] == "PE"


def test_candle_option_contract_none_for_spot_trade():
    assert PositionManager._candle_option_contract({"market_context": {}}) is None


def test_candle_payload_active_uses_cache_and_option_fetch():
    source = SimpleNamespace(
        watch_candles=_prices([(100, 105, 95, 101, 10), (101, 106, 100, 103, 11)]),
        fetch_spot_range=lambda *a, **k: [],
        fetch_option_range=lambda contract, start, end, force=False: _prices(
            [(50, 55, 45, 51, 5), (51, 56, 50, 53, 6)]),
    )
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source
    contract = {"security_id": "51333", "exchange_segment": "NSE_FNO",
                "expiry_date": "2026-11-26", "strike": 23150, "option_type": "CE"}
    candles, option_candles, live = pm._candle_payload(ENTRY, None, "sig-1", False, contract, 24100.0)
    assert candles[0]["marker_text"] == "E"
    assert all(c["marker_text"] != "X" for c in candles)
    assert option_candles[0]["marker_text"] == "E"
    assert live == 24100.0


def test_candle_payload_terminal_merges_api_and_cache():
    api_rows = _prices([(100, 105, 95, 101, 10), (101, 106, 100, 103, 11)])
    cache_rows = [candle(2, open_=103, high=108, low=101, close=104, volume=12)]
    source = SimpleNamespace(
        watch_candles=cache_rows,
        fetch_spot_range=lambda start, end, force=False: api_rows,
        fetch_option_range=lambda contract, start, end, force=False: [],
    )
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source
    candles, option_candles, live = pm._candle_payload(ENTRY, EXIT, "sig-1", True, None, 24100.0)
    # Three candles merged: 09:30, 09:31, 09:32.
    assert [c["timestamp"] for c in candles] == [
        "2026-11-16T09:30:00+05:30", "2026-11-16T09:31:00+05:30", "2026-11-16T09:32:00+05:30"]
    assert candles[0]["marker_text"] == "E"
    assert candles[-1]["marker_text"] == "X"
    assert option_candles is None


def test_candle_payload_failure_degrades_to_none():
    def boom(*a, **k):
        raise RuntimeError("down")
    source = SimpleNamespace(watch_candles=[], fetch_spot_range=boom, fetch_option_range=boom)
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source
    contract = {"security_id": "51333", "exchange_segment": "NSE_FNO",
                "expiry_date": "2026-11-26", "strike": 23150, "option_type": "CE"}
    candles, option_candles, live = pm._candle_payload(ENTRY, EXIT, "sig-1", True, contract, 24100.0)
    assert candles is None
    assert option_candles is None
    assert live == 24100.0


def test_candle_payload_no_source_returns_none():
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = None
    assert pm._candle_payload(ENTRY, EXIT, "sig-1", True, None, 24100.0) == (None, None, None)


def test_valid_spot_rejects_non_spot_values():
    assert PositionManager._valid_spot(None) is None
    assert PositionManager._valid_spot(True) is None
    assert PositionManager._valid_spot("not-a-number") is None
    assert PositionManager._valid_spot(0.0) is None
    assert PositionManager._valid_spot(-5.0) is None
    assert PositionManager._valid_spot(24100.5) == 24100.5
    assert PositionManager._valid_spot("24100.5") == 24100.5


def test_build_trade_candles_no_entry_marker_when_history_missing():
    # Entry days before the only available bar: never mislabel a non-entry bar "E".
    rows = _prices([(100, 105, 95, 101, 10)])
    out = build_trade_candles(rows, "2026-11-10T09:30:30+05:30", None, "sig-1", False)
    assert all(c["marker_text"] != "E" for c in out)


def test_candle_payload_multi_day_carry_fetches_history():
    entry_ts = "2026-11-10T09:30:30+05:30"
    prior_rows = [{"timestamp": "2026-11-10T09:30:00+05:30", "open": 100, "high": 105,
                   "low": 95, "close": 101, "volume": 10}]
    source = SimpleNamespace(
        watch_candles=[],  # current session only (empty here)
        fetch_spot_range=lambda start, end, force=False: prior_rows,
        fetch_option_range=lambda contract, start, end, force=False: [],
    )
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source
    candles, option_candles, live = pm._candle_payload(entry_ts, None, "sig-1", False, None, 24100.0)
    assert candles[0]["timestamp"] == "2026-11-10T09:30:00+05:30"
    assert candles[0]["marker_text"] == "E"
    assert option_candles is None
    assert live == 24100.0


def _bar(ts_iso, open_, high, low, close, volume=100):
    return {"timestamp": ts_iso, "open": open_, "high": high, "low": low,
            "close": close, "volume": volume}


def test_candle_payload_active_fetches_spot_range_when_watch_candles_stale(monkeypatch):
    from datetime import datetime
    from unittest.mock import MagicMock
    from oi_watch_context import IST

    fixed_ist = datetime(2026, 11, 27, 11, 47, 30, tzinfo=IST)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_ist.astimezone(tz) if tz else fixed_ist.replace(tzinfo=None)

    monkeypatch.setattr("position_manager.datetime", FixedDatetime)
    monkeypatch.setattr("trade_candles.datetime", FixedDatetime)

    entry_ts = "2026-11-27T11:17:00+05:30"
    stale_watch = [
        _bar("2026-11-27T11:17:00+05:30", 25730, 25735, 25720, 25725),
        _bar("2026-11-27T11:18:00+05:30", 25725, 25728, 25716.45, 25717),
    ]
    api_spot = [
        *stale_watch,
        # Malformed poison-pill bar at 11:19 must be dropped without freezing later bars.
        _bar("2026-11-27T11:19:00+05:30", 0, 0, 0, 0),
        _bar("2026-11-27T11:20:00+05:30", 25717, 25720, 25690, 25695),
        _bar("2026-11-27T11:47:00+05:30", 25660, 25665, 25645, 25650),
    ]
    opt_rows = [
        _bar("2026-11-27T11:17:00+05:30", 180, 185, 178, 182),
        _bar("2026-11-27T11:47:00+05:30", 195, 200, 194, 197.4),
    ]
    spot_fetch = MagicMock(return_value=api_spot)
    source = SimpleNamespace(
        watch_candles=stale_watch,
        fetch_spot_range=spot_fetch,
        fetch_option_range=lambda contract, start, end, force=False: opt_rows,
    )
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source
    contract = {"security_id": "51333", "exchange_segment": "NSE_FNO",
                "expiry_date": "2026-12-03", "strike": 25750, "option_type": "PE"}

    candles, option_candles, live = pm._candle_payload(entry_ts, None, "sig-675", False, contract, 25716.95)

    spot_fetch.assert_called_once()
    assert [c["timestamp"] for c in candles] == [
        "2026-11-27T11:17:00+05:30",
        "2026-11-27T11:18:00+05:30",
        "2026-11-27T11:20:00+05:30",
        "2026-11-27T11:47:00+05:30",
    ]
    assert [c["timestamp"] for c in option_candles] == [
        "2026-11-27T11:17:00+05:30",
        "2026-11-27T11:47:00+05:30",
    ]
    assert live == 25716.95  # _last_spot_at unset -> caller-provided live_spot preserved


def test_candle_payload_updates_live_spot_when_last_spot_stale(monkeypatch):
    from datetime import datetime
    from oi_watch_context import IST

    fixed_ist = datetime(2026, 11, 27, 11, 47, 30, tzinfo=IST)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_ist.astimezone(tz) if tz else fixed_ist.replace(tzinfo=None)

    monkeypatch.setattr("position_manager.datetime", FixedDatetime)
    monkeypatch.setattr("trade_candles.datetime", FixedDatetime)

    entry_ts = "2026-11-27T11:17:00+05:30"
    api_spot = [
        _bar("2026-11-27T11:17:00+05:30", 25730, 25735, 25720, 25725),
        _bar("2026-11-27T11:18:00+05:30", 25725, 25728, 25716.45, 25717),
        _bar("2026-11-27T11:47:00+05:30", 25660, 25665, 25645, 25650.0),
    ]
    source = SimpleNamespace(
        watch_candles=api_spot[:2],
        fetch_spot_range=lambda start, end, force=False: api_spot,
        fetch_option_range=lambda *a, **k: [],
    )
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source
    stale_at = datetime(2026, 11, 27, 11, 18, 30, tzinfo=IST)
    pm._last_spot = 25716.95
    pm._last_spot_at = stale_at

    candles, _, live = pm._candle_payload(entry_ts, None, "sig-675", False, None, 25716.95)

    assert candles[-1]["close"] == 25650.0
    assert live == 25650.0
    # Executor worker must not mutate live PositionManager state without locking.
    assert pm._last_spot == 25716.95
    assert pm._last_spot_at == stale_at


def test_candle_payload_stale_cache_lets_api_row_overwrite_partial_bar(monkeypatch):
    from datetime import datetime
    from oi_watch_context import IST

    fixed_ist = datetime(2026, 11, 27, 11, 47, 30, tzinfo=IST)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_ist.astimezone(tz) if tz else fixed_ist.replace(tzinfo=None)

    monkeypatch.setattr("position_manager.datetime", FixedDatetime)
    monkeypatch.setattr("trade_candles.datetime", FixedDatetime)

    stale_watch = [
        _bar("2026-11-27T11:17:00+05:30", 25730, 25735, 25720, 25725),
        _bar("2026-11-27T11:18:00+05:30", 25725, 25728, 25716.45, 25717),
    ]
    api_spot = [
        _bar("2026-11-27T11:17:00+05:30", 25730, 25735, 25720, 25725),
        _bar("2026-11-27T11:18:00+05:30", 25725, 25728, 25710.0, 25712.0),
        _bar("2026-11-27T11:47:00+05:30", 25660, 25665, 25645, 25650.0),
    ]
    source = SimpleNamespace(
        watch_candles=stale_watch,
        fetch_spot_range=lambda start, end, force=False: api_spot,
        fetch_option_range=lambda *a, **k: [],
    )
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source

    candles, _, _ = pm._candle_payload("2026-11-27T11:17:00+05:30", None, "sig-675", False, None, 25716.95)

    bar_1118 = next(c for c in candles if c["timestamp"] == "2026-11-27T11:18:00+05:30")
    assert bar_1118["low"] == 25710.0
    assert bar_1118["close"] == 25712.0


def test_candle_payload_refreshes_live_spot_when_none_or_stale_seeded(monkeypatch):
    from datetime import datetime, timezone
    from oi_watch_context import IST

    fixed_ist = datetime(2026, 11, 27, 11, 47, 30, tzinfo=IST)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_ist.astimezone(tz) if tz else fixed_ist.replace(tzinfo=None)

    monkeypatch.setattr("position_manager.datetime", FixedDatetime)
    monkeypatch.setattr("trade_candles.datetime", FixedDatetime)

    api_spot = [
        _bar("2026-11-27T11:17:00+05:30", 25730, 25735, 25720, 25725),
        _bar("2026-11-27T11:47:00+05:30", 25660, 25665, 25645, 25650.0),
    ]
    source = SimpleNamespace(
        watch_candles=[],
        fetch_spot_range=lambda start, end, force=False: api_spot,
        fetch_option_range=lambda *a, **k: [],
    )
    pm = PositionManager.__new__(PositionManager)
    pm.candle_source = source

    _, _, live_from_none = pm._candle_payload("2026-11-27T11:17:00+05:30", None, "sig-675", False, None, None)
    assert live_from_none == 25650.0

    pm._last_spot_at = datetime.min.replace(tzinfo=timezone.utc)
    _, _, live_from_seed = pm._candle_payload("2026-11-27T11:17:00+05:30", None, "sig-675", False, None, 25716.95)
    assert live_from_seed == 25650.0


@pytest.mark.asyncio
async def test_stale_tick_update_trades_does_not_clobber_fresher_last_spot():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock
    from oi_watch_context import IST

    pm = PositionManager.__new__(PositionManager)
    pm.is_initialized = True
    pm.active_trades = []
    pm._trade_writes = {}
    pm._context_locks = {}
    pm._pending_target_milestones = {}
    pm._pending_option_reference_context = {}
    pm._pending_atr_trailing_context = {}
    pm._option_pending = {}
    pm._last_spot = None
    pm._last_spot_at = None
    pm.retry_option_lifecycle_writes = AsyncMock()

    # Initial stale tick seeds _last_spot with min timestamp so recovery or fresh ticks can replace it.
    await pm.update_trades(25716.95, allow_t2_milestone=False)
    assert pm._last_spot == 25716.95
    assert pm._last_spot_at == datetime.min.replace(tzinfo=timezone.utc)

    t_fresh = datetime(2026, 11, 27, 11, 25, 0, tzinfo=IST)
    t_old_candle = datetime(2026, 11, 27, 11, 18, 0, tzinfo=IST)

    await pm.update_trades(25680.0, event_time=t_fresh)
    assert pm._last_spot == 25680.0
    assert pm._last_spot_at == t_fresh

    # Stale WebSocket fallback (allow_t2_milestone=False without timestamps) must not overwrite newer spot.
    await pm.update_trades(25716.95, allow_t2_milestone=False)
    assert pm._last_spot == 25680.0
    assert pm._last_spot_at == t_fresh

    # Future provider market_event_time (> receipt + 5s) must be rejected before poisoning _last_spot_at.
    t_next = t_fresh + timedelta(seconds=10)
    await pm.update_trades(25675.0, event_time=t_next, market_event_time=t_next + timedelta(hours=5, minutes=30))
    assert pm._last_spot == 25675.0
    assert pm._last_spot_at == t_next

    # Subsequent tick right after t_next must still update _last_spot.
    t_after = t_next + timedelta(seconds=5)
    await pm.update_trades(25672.0, event_time=t_after, market_event_time=t_after)
    assert pm._last_spot == 25672.0
    assert pm._last_spot_at == t_after

    # Older completed candle must not regress _last_spot behind newer tick.
    await pm.update_trades(25717.0, candle_timestamp=t_old_candle)
    assert pm._last_spot == 25672.0

    # Fresh REST LTP (default allow_t2_milestone=True) updates _last_spot.
    await pm.update_trades(25670.0)
    assert pm._last_spot == 25670.0


