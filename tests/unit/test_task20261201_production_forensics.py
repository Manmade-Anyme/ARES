"""Regression tests for TASK-20261201 production forensics fixes."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import time as pytime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config import settings
from config_profiles import EXPIRY_CONFIG, NON_EXPIRY_CONFIG, TuningConfig
from detectors.oi_wall_entry import OIWallEntryFilter
from engine import AresEngine
from models import (
    ATMStrikes,
    AresSignal,
    Direction,
    OHLCVCandle,
    OIWallBias,
    OptionRow,
    SetupType,
)
from options_math import attach_options_sizing, build_option_bracket, fetch_dhan_capital
from tests.unit.test_option_atr_lifecycle_comprehensive import (
    _make_pm,
    _make_signal,
    _mock_trade_from_signal,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _make_candle(
    ts: datetime,
    open_p: float,
    high: float,
    low: float,
    close: float,
    volume: int = 1000,
    vwap: float = 25900.0,
) -> OHLCVCandle:
    return OHLCVCandle(
        timestamp=ts,
        open=open_p,
        high=high,
        low=low,
        close=close,
        volume=volume,
        vwap=vwap,
    )


def _make_atm(spot: float = 25900.0, strike: int = 25900) -> ATMStrikes:
    ce = OptionRow(
        strike=strike,
        option_type="CE",
        oi=5_000_000,
        oi_prev=4_900_000,
        oi_change_pct=2.04,
        iv=14.0,
        ltp=120.0,
        delta=0.5,
    )
    pe = OptionRow(
        strike=strike,
        option_type="PE",
        oi=5_000_000,
        oi_prev=4_900_000,
        oi_change_pct=2.04,
        iv=14.0,
        ltp=115.0,
        delta=-0.5,
    )
    return ATMStrikes(spot_price=spot, ce=ce, pe=pe)


def _make_bias(
    *,
    wall_strike: float = 25950.0,
    wall_option_type: str = "CE",
    direction: Direction = Direction.BEARISH,
    trade_option_type: str = "PE",
    wall_oi: int = 6_000_000,
    wall_oi_change_pct: float = 6.0,
    persistence_snapshots: int = 3,
    ts: datetime | None = None,
) -> OIWallBias:
    t = ts or datetime(2026, 12, 1, 9, 25, tzinfo=IST)
    return OIWallBias(
        wall_key=f"{wall_option_type}:{int(wall_strike)}",
        wall_strike=wall_strike,
        wall_option_type=wall_option_type,
        direction=direction,
        trade_option_type=trade_option_type,
        wall_oi=wall_oi,
        wall_oi_change_pct=wall_oi_change_pct,
        relative_percentile=95.0,
        first_seen=t,
        last_seen=t,
        persistence_snapshots=persistence_snapshots,
        persistence_duration_seconds=180.0,
        state="RETEST_READY",
        initial_interaction_timestamp=t,
        initial_interaction_price=wall_strike - 10.0,
        favourable_excursion_pts=30.0,
        reasons=("Test wall",),
    )


def _make_chain_row(
    strike: int = 25900,
    *,
    spot: float = 25900.0,
    ce_ltp: float = 100.0,
    pe_ltp: float = 100.0,
    ce_delta: float = 0.50,
    pe_delta: float = -0.50,
    gamma: float = 0.002,
    theta: float = -15.0,
    vega: float = 8.0,
    iv: float = 14.0,
    ce_bid: float | None = 99.5,
    ce_ask: float | None = 100.5,
    pe_bid: float | None = 99.5,
    pe_ask: float | None = 100.5,
    expiry_date: str = "2026-12-03",
) -> dict:
    return {
        "strike": strike,
        "expiry_date": expiry_date,
        "underlying_spot": spot,
        "ce_ltp": ce_ltp,
        "ce_bid": ce_bid,
        "ce_ask": ce_ask,
        "ce_delta": ce_delta,
        "ce_gamma": gamma,
        "ce_theta": theta,
        "ce_vega": vega,
        "ce_iv": iv,
        "ce_oi": 5_000_000,
        "ce_oi_prev": 4_900_000,
        "ce_oi_change_pct": 2.04,
        "ce_security_id": "10001",
        "pe_ltp": pe_ltp,
        "pe_bid": pe_bid,
        "pe_ask": pe_ask,
        "pe_delta": pe_delta,
        "pe_gamma": gamma,
        "pe_theta": theta,
        "pe_vega": vega,
        "pe_iv": iv,
        "pe_oi": 5_000_000,
        "pe_oi_prev": 4_900_000,
        "pe_oi_change_pct": 2.04,
        "pe_security_id": "10002",
    }


def _make_signal_obj(
    direction: Direction = Direction.BULLISH,
    trigger: float = 25900.0,
    sl: float = 25884.0,
    t1: float = 25925.0,
    t2: float = 25940.0,
    ts: datetime | None = None,
) -> AresSignal:
    return AresSignal(
        setup_type=SetupType.OI_WALL_REJECTION,
        direction=direction,
        trigger_price=trigger,
        stop_loss=sl,
        target_1=t1,
        target_2=t2,
        confidence="HIGH",
        reasons=["Test"],
        timestamp=ts or datetime(2026, 12, 1, 10, 0, tzinfo=IST),
        strike_to_trade=25900,
        option_type="CE" if direction == Direction.BULLISH else "PE",
    )


# ---------------------------------------------------------------------------
# 1. Midday freeze: _sleep_with_tick_exits, ATR guard, OI timeout, executors, HTTP timeout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sleep_with_tick_exits_respects_wall_clock_deadline_and_skips_idle_atr():
    import main

    tick_feed = MagicMock()
    tick_feed.is_active = True
    tick_feed.get_latest_price.return_value = 25900.0
    tick_feed.get_observations_since.return_value = [
        {"price": 25900.0, "received_at": datetime.now(timezone.utc), "exchange_at": None}
    ]
    tick_feed.get_latest_observation.return_value = None

    position_manager = MagicMock()
    position_manager.active_trades = []
    position_manager._option_execution_route_trades = []
    position_manager.record_reference_spot_quote = MagicMock()

    engine = MagicMock()
    price_fetcher = MagicMock()
    price_fetcher.watch_candles = []

    atr_monitor_calls = 0

    async def slow_atr(*args, **kwargs):
        nonlocal atr_monitor_calls
        atr_monitor_calls += 1
        await asyncio.sleep(5.0)
        return False

    dispatcher = MagicMock()

    async def slow_on_spot(_spot):
        await asyncio.sleep(0.4)

    dispatcher.on_spot = slow_on_spot

    with patch.object(main, "_monitor_completed_atr", side_effect=slow_atr), \
         patch.object(main, "_resolve_reference_ambiguities", new=AsyncMock()), \
         patch.object(main, "_schedule_quote_flush"), \
         patch.object(main.settings, "tick_exit_check_interval_seconds", 0.2):
        t0 = pytime.monotonic()
        await main._sleep_with_tick_exits(
            0.8,
            tick_feed,
            position_manager,
            engine,
            dispatcher=dispatcher,
            respect_close=False,
            price_fetcher=price_fetcher,
        )
        elapsed = pytime.monotonic() - t0

    assert elapsed <= 1.3  # <= total_seconds + 0.5s
    assert atr_monitor_calls == 0


@pytest.mark.asyncio
async def test_sleep_with_tick_exits_wall_clock_bound_even_when_callback_sleeps():
    import main

    tick_feed = MagicMock()
    tick_feed.is_active = True
    tick_feed.get_latest_price.return_value = 25900.0
    tick_feed.drain_spot_ticks.return_value = []
    tick_feed.get_latest_observation.return_value = (
        25900.0,
        datetime.now(timezone.utc),
        None,
    )

    position_manager = MagicMock()
    position_manager.active_trades = [{"id": "t1", "state": "OPEN"}]
    position_manager.update_trades = AsyncMock(return_value=[])
    position_manager.record_reference_spot_quote = MagicMock()

    engine = MagicMock()
    price_fetcher = MagicMock()
    price_fetcher.watch_candles = []

    async def slow_atr(*args, **kwargs):
        await asyncio.sleep(0.6)
        return False

    with patch.object(main, "_monitor_completed_atr", side_effect=slow_atr), \
         patch.object(main, "_resolve_reference_ambiguities", new=AsyncMock()), \
         patch.object(main, "_schedule_reference_recovery"), \
         patch.object(main, "_schedule_quote_flush"), \
         patch.object(main.settings, "tick_exit_check_interval_seconds", 0.1):
        t0 = pytime.monotonic()
        await main._sleep_with_tick_exits(
            0.5,
            tick_feed,
            position_manager,
            engine,
            dispatcher=None,
            respect_close=False,
            price_fetcher=price_fetcher,
        )
        elapsed = pytime.monotonic() - t0

    assert elapsed <= 1.25  # 1 wakeup max (~0.1s sleep + 0.6s callback) instead of 5x multiplier


@pytest.mark.asyncio
async def test_sleep_with_tick_exits_skips_atr_when_only_closed_trades_present():
    import main

    tick_feed = MagicMock()
    tick_feed.is_active = True
    tick_feed.get_latest_price.return_value = 25900.0
    tick_feed.get_observations_since.return_value = [
        {"price": 25900.0, "received_at": datetime.now(timezone.utc), "exchange_at": None}
    ]
    tick_feed.get_latest_observation.return_value = None

    position_manager = MagicMock()
    position_manager.active_trades = [
        {
            "id": "closed-1",
            "state": "CLOSED",
            "market_context": {"option_trailing": {"policy_version": "option_premium_protection_v2", "phase": "CLOSED"}},
        }
    ]
    position_manager._option_execution_route_trades = []
    position_manager.record_reference_spot_quote = MagicMock()

    atr_monitor_calls = 0

    async def count_atr(*args, **kwargs):
        nonlocal atr_monitor_calls
        atr_monitor_calls += 1
        return False

    with patch.object(main, "_monitor_completed_atr", side_effect=count_atr), \
         patch.object(main, "_resolve_reference_ambiguities", new=AsyncMock()), \
         patch.object(main, "_schedule_reference_recovery"), \
         patch.object(main, "_schedule_quote_flush"), \
         patch.object(main.settings, "tick_exit_check_interval_seconds", 0.1):
        await main._sleep_with_tick_exits(
            0.25,
            tick_feed,
            position_manager,
            MagicMock(),
            dispatcher=None,
            respect_close=False,
            price_fetcher=MagicMock(watch_candles=[]),
        )

    assert atr_monitor_calls == 0


@pytest.mark.asyncio
async def test_replay_spot_atr_and_option_timeline_avoid_redundant_recomputation():
    import main
    from atr_trailing import OptionATRBar

    pm = _make_pm()
    trade = _mock_trade_from_signal(_make_signal(spot=25710.8))
    trade["state"] = "OPEN"
    trade["entry_timestamp"] = "2026-12-04T08:19:00+00:00"
    trade["market_context"]["option_trailing"]["policy_version"] = "option_premium_protection_v2"
    trade["market_context"]["option_trailing"]["phase"] = "PRE_T1"
    trade["market_context"]["option_trailing"]["activated_at"] = "2026-12-04T08:19:00+00:00"
    pm.active_trades = [trade]
    pm._reference_price_evidence = {}

    base = datetime(2026, 12, 4, 13, 50, tzinfo=IST)
    ticks = [
        {"price": 25711.0 + i * 0.1, "received_at": base + timedelta(seconds=i), "exchange_at": base + timedelta(seconds=i)}
        for i in range(40)
    ]
    with patch.object(pm, "update_atr_trailing", new=AsyncMock(return_value=[])) as mock_spot_atr:
        events = await main._replay_spot_atr_with_ticks([], pm, ticks)
    assert events == []
    mock_spot_atr.assert_not_awaited()

    bar = OptionATRBar(
        start_time=(base - timedelta(minutes=5)).isoformat(),
        end_time=base.isoformat(),
        open=150.0,
        high=155.0,
        low=148.0,
        close=152.0,
        volume=1000,
        atr=2.0,
        raw_line=145.0,
        formula2_line=145.0,
        ready=True,
    )
    with patch.object(pm, "_prepare_option_history", return_value={trade["id"]: [bar]}) as mock_prepare:
        await pm.update_option_market_events(
            [],
            {str(trade["market_context"]["option_trailing"]["contract"]["security_id"]): []},
            current_time=base + timedelta(seconds=45),
            index_ticks=ticks,
        )
    assert mock_prepare.call_count == 1


def test_append_reference_spot_quote_monotonic_and_out_of_order():
    pm = _make_pm()
    pm._reference_price_evidence = {}
    base = datetime(2026, 12, 4, 13, 50, tzinfo=IST)

    pm._append_reference_spot_quote(25710.0, base + timedelta(seconds=10), "dhan_websocket_tick")
    pm._append_reference_spot_quote(25711.0, base + timedelta(seconds=20), "dhan_websocket_tick")
    pm._append_reference_spot_quote(25711.0, base + timedelta(seconds=20), "dhan_websocket_tick")
    pm._append_reference_spot_quote(25709.5, base + timedelta(seconds=15), "dhan_websocket_tick")

    prices = [q["price"] for q in pm._reference_price_evidence["spot_quotes"]]
    assert prices == [25710.0, 25709.5, 25711.0]


@pytest.mark.asyncio
async def test_live_poll_loop_times_out_hung_oi_chain_and_recovers_next_cycle(monkeypatch):
    import main

    engine = MagicMock()
    engine.tick.return_value = None
    engine.candle_buffer = []
    engine.latest_oi_wall_context = None

    candle_1 = _make_candle(datetime(2026, 12, 1, 10, 0, tzinfo=IST), 25900.0, 25910.0, 25895.0, 25905.0)
    candle_2 = _make_candle(datetime(2026, 12, 1, 10, 1, tzinfo=IST), 25905.0, 25915.0, 25900.0, 25910.0)
    price = MagicMock()
    price.fetch_latest_candle = AsyncMock(side_effect=[candle_1, candle_2, None])
    price.fetch_previous_day_ohlc = AsyncMock(return_value=(26000.0, 25800.0))
    price.fetch_previous_day_context = AsyncMock(return_value=(26000.0, 25800.0, 25900.0))
    price.watch_candles = []

    real_sleep = asyncio.sleep
    chain_calls = 0

    async def flaky_fetch_chain(spot, expiry=None):
        nonlocal chain_calls
        chain_calls += 1
        if chain_calls == 1:
            await real_sleep(0.5)
        return _make_atm(spot), []

    oi = MagicMock()
    oi.get_nearest_expiry = AsyncMock(return_value="2026-12-03")
    oi.fetch_chain = AsyncMock(side_effect=flaky_fetch_chain)

    positions = MagicMock()
    positions.active_trades = []
    positions._option_execution_route_trades = []
    positions.update_trades = AsyncMock(return_value=[])
    positions.flush_pending_trade_updates = AsyncMock(return_value=True)
    positions.heal_stranded_option_exits = AsyncMock(return_value=[])

    collector = MagicMock()
    collector.check_table_exists.return_value = False
    collector.snapshot = AsyncMock()
    collector.stats = {"total_snapshots": 0, "signals_recorded": 0}

    feed = MagicMock()
    feed.is_active = False

    run_settings = MagicMock()
    run_settings.poll_interval_seconds = 1
    run_settings.tick_exit_check_interval_seconds = 1
    run_settings.trend_expansion_enabled = False
    run_settings.candle_buffer_size = 30
    run_settings.oi_wall_min_oi = 4_000_000

    clock = MagicMock()
    clock.now.side_effect = [
        datetime(2026, 12, 1, 10, 0),
        datetime(2026, 12, 1, 10, 1),
        datetime(2026, 12, 1, 15, 40),
    ]
    errors = AsyncMock()

    for name, instance in {
        "AresEngine": engine, "PriceFetcher": price, "OIFetcher": oi,
        "LevelFetcher": MagicMock(), "Storage": MagicMock(),
        "PositionManager": positions, "SignalDispatcher": MagicMock(on_snapshot=AsyncMock()),
        "OrderManager": MagicMock(), "MLCollector": collector,
        "TickFeed": feed, "SignalPredictor": MagicMock(),
        "PredictionLogger": MagicMock(),
    }.items():
        monkeypatch.setattr(main, name, MagicMock(return_value=instance))

    real_wait_for = asyncio.wait_for
    observed_timeouts = []

    async def fast_wait_for(coro, timeout=None):
        observed_timeouts.append(timeout)
        return await real_wait_for(coro, timeout=0.05 if timeout == 15.0 else timeout)

    monkeypatch.setattr(main, "settings", run_settings)
    monkeypatch.setattr(main, "datetime", clock)
    monkeypatch.setattr(main, "_session_now", lambda: datetime(2026, 12, 1, 10, 0))
    monkeypatch.setattr(main, "load_dhan_credentials_from_supabase", MagicMock())
    monkeypatch.setattr(main, "is_expiry_day_from_api", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "send_startup_alert", AsyncMock())
    monkeypatch.setattr(main, "send_error_alert", errors)
    monkeypatch.setattr(main, "initialize_oi_watch_outbox", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "dispatch_oi_wall_watch_alerts", AsyncMock())
    monkeypatch.setattr(main, "print_banner", MagicMock())
    monkeypatch.setattr(main.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(main.asyncio, "wait_for", fast_wait_for)

    await main.run()

    assert 15.0 in observed_timeouts
    assert chain_calls == 2
    assert engine.tick.call_count == 1
    errors.assert_awaited_once_with("Fetch cycle error - TimeoutError")


@pytest.mark.asyncio
async def test_fetch_dhan_capital_uses_dhan_executor_and_times_out_safely(monkeypatch):
    import options_math
    from fetchers import get_dhan_executor

    calls = []
    real_executor = get_dhan_executor()
    loop = asyncio.get_running_loop()
    real_run_in_executor = loop.run_in_executor

    def spy_run_in_executor(executor, func, *args):
        calls.append(executor)
        return real_run_in_executor(executor, func, *args)

    monkeypatch.setattr(loop, "run_in_executor", spy_run_in_executor)

    client = MagicMock()
    client.get_fund_limits.return_value = {"status": "success", "data": {"availabelBalance": 50000.0}}
    bal = await fetch_dhan_capital(client)
    assert bal == 50000.0
    assert calls == [real_executor]

    real_wait_for = asyncio.wait_for
    monkeypatch.setattr(
        options_math.asyncio,
        "wait_for",
        lambda coro, timeout=None: real_wait_for(coro, timeout=0.05),
    )
    slow_client = MagicMock()
    slow_client.get_fund_limits.side_effect = lambda: (pytime.sleep(0.3), {"status": "success"})[1]
    assert await fetch_dhan_capital(slow_client) is None


def test_dhan_fetchers_use_dedicated_bounded_executor(monkeypatch):
    from fetchers import get_dhan_executor
    from fetchers.oi_fetcher import OIFetcher
    from fetchers.price_fetcher import PriceFetcher

    ex = get_dhan_executor()
    assert isinstance(ex, ThreadPoolExecutor)
    assert ex._max_workers == 4
    assert ex._thread_name_prefix == "ares-dhan"

    async def _exercise():
        loop = asyncio.get_running_loop()
        used_executors = []
        real_run = loop.run_in_executor

        def spy_run(executor, func, *args):
            used_executors.append(executor)
            return real_run(executor, func, *args)

        monkeypatch.setattr(loop, "run_in_executor", spy_run)

        oi = OIFetcher.__new__(OIFetcher)
        oi._cached_expiry = None
        oi._last_expiry_fetch_date = None
        oi.dhan = MagicMock()
        oi.dhan.expiry_list.return_value = {"status": "success", "data": {"data": ["2026-12-03"]}}
        assert await oi.get_nearest_expiry() == "2026-12-03"

        pf = PriceFetcher.__new__(PriceFetcher)
        pf.dhan = MagicMock()
        pf.dhan.historical_daily_data.return_value = {
            "status": "success",
            "data": {"high": [26000.0], "low": [25800.0], "close": [25900.0], "timestamp": [1733000000]},
        }
        await pf.fetch_previous_day_context()
        assert used_executors == [ex, ex]

    asyncio.run(_exercise())


def test_supabase_clients_configure_10s_postgrest_timeout_and_http1(monkeypatch):
    import httpx
    from supabase._sync.client import create_client as real_create_client
    import storage as storage_mod
    import ml_signal.collector as collector_mod
    import quote_service as quote_mod

    recorded_options = []

    def spy_create_client(url, key, **kwargs):
        recorded_options.append((url, kwargs.get("options")))
        return real_create_client(url, key, **kwargs)

    monkeypatch.setattr(storage_mod, "create_client", spy_create_client)
    monkeypatch.setattr(collector_mod, "create_client", spy_create_client)
    monkeypatch.setattr("supabase.create_client", spy_create_client)
    monkeypatch.setattr(storage_mod.settings, "supabase_url", "https://example.supabase.co")
    monkeypatch.setattr(storage_mod.settings, "supabase_key", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiJ9.sig")
    monkeypatch.setattr(storage_mod.settings, "supabase_service_role_key", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoic2VydmljZSJ9.sig")

    s = storage_mod.Storage()
    ml = collector_mod.MLCollector(storage_mod.settings.supabase_url, storage_mod.settings.supabase_key)

    quote_mod._global_quote_service = None
    monkeypatch.setattr(storage_mod, "get_supabase_client", MagicMock(side_effect=RuntimeError("force fallback")))
    qs = quote_mod.get_quote_service()
    quote_mod._global_quote_service = None

    assert len(recorded_options) == 3
    for _url, opts in recorded_options:
        assert opts is not None
        assert opts.postgrest_client_timeout == 10

    for client in (s.supabase, ml.supabase, qs.supabase):
        session = client.postgrest.session
        try:
            assert isinstance(session, httpx.Client)
            assert session._transport._pool._http2 is False
            assert session.timeout == httpx.Timeout(10.0, connect=10.0)
        finally:
            session.close()


# ---------------------------------------------------------------------------
# 2. Option Bracket SL, Stale-Lag Rejection & Deep-ITM Guard
# ---------------------------------------------------------------------------


def test_build_option_bracket_rejects_stale_spot_crossed_or_halfway_to_sl():
    sig = _make_signal_obj(Direction.BULLISH, trigger=25900.0, sl=25884.0)  # 16 pt SL
    # Crossed SL
    bracket_crossed = build_option_bracket(
        sig, [_make_chain_row(25900, spot=25883.0)], 100000.0, TuningConfig()
    )
    assert not bracket_crossed.is_valid
    assert bracket_crossed.rejection_reason == "INVALID_BRACKET_STALE_SPOT"

    # Moved >= 50% toward SL (8 pts adverse move -> spot 25892.0)
    bracket_half = build_option_bracket(
        sig, [_make_chain_row(25900, spot=25892.0)], 100000.0, TuningConfig()
    )
    assert not bracket_half.is_valid
    assert bracket_half.rejection_reason == "INVALID_BRACKET_STALE_SPOT"


def test_build_option_bracket_removes_gamma_sl_tightening_and_applies_noise_buffers():
    sig = _make_signal_obj(Direction.BULLISH, trigger=25900.0, sl=25884.0)
    row = _make_chain_row(
        25900,
        spot=25900.0,
        ce_ltp=100.0,
        ce_bid=99.5,
        ce_ask=100.5,
        ce_delta=0.50,
        gamma=0.005,  # large gamma must NOT tighten SL
        iv=14.0,
    )
    bracket = build_option_bracket(sig, [row], 100000.0, NON_EXPIRY_CONFIG)
    assert bracket.is_valid
    # drop = 0.50 * 16 + 1.0 (spread) + 3.0 (non-expiry noise buffer) = 12.0 -> SL = 88.0
    assert bracket.catastrophic_opt_sl == pytest.approx(88.0)

    bracket_exp = build_option_bracket(sig, [row], 100000.0, EXPIRY_CONFIG)
    assert bracket_exp.is_valid
    # drop = 0.50 * 16 + 1.0 + 1.5 (expiry noise buffer) = 10.5 -> SL = 89.5
    assert bracket_exp.catastrophic_opt_sl == pytest.approx(89.5)


def test_build_option_bracket_adds_stale_iv_buffer_and_enforces_sl_too_tight():
    sig = _make_signal_obj(Direction.BULLISH, trigger=25900.0, sl=25884.0)
    # Force IV_FEED_STALE by huge IV vs tiny straddle or vice-versa
    row_stale_iv = _make_chain_row(
        25900,
        spot=25900.0,
        ce_ltp=100.0,
        pe_ltp=100.0,
        ce_bid=99.5,
        ce_ask=100.5,
        ce_delta=0.50,
        gamma=0.002,
        iv=1.0,  # huge mismatch vs straddle
    )
    bracket_stale_iv = build_option_bracket(sig, [row_stale_iv], 100000.0, NON_EXPIRY_CONFIG)
    assert bracket_stale_iv.iv_feed_warning == "IV_FEED_STALE"
    # drop = 8.0 + 1.0 + 3.0 + 1.5 = 13.5 -> SL = 86.5
    assert bracket_stale_iv.catastrophic_opt_sl == pytest.approx(86.5)

    # Minimum cushion check: entry - sl >= max(4.0, 0.08 * entry)
    # With high premium = 200.0, min cushion = 16.0.
    # If spot_sl_dist = 4 pts, delta = 0.5, spread = 0.5, noise = 3.0 => drop = 5.5 < 16.0 -> SL_TOO_TIGHT
    tight_sig = _make_signal_obj(Direction.BULLISH, trigger=25900.0, sl=25896.0)
    high_prem_row = _make_chain_row(
        25900, spot=25900.0, ce_ltp=200.0, ce_bid=199.75, ce_ask=200.25, ce_delta=0.50
    )
    bracket_tight = build_option_bracket(tight_sig, [high_prem_row], 100000.0, NON_EXPIRY_CONFIG)
    assert not bracket_tight.is_valid
    assert bracket_tight.rejection_reason == "SL_TOO_TIGHT"


def test_deep_itm_strike_guard_rejects_far_strikes_even_with_stale_row_spot():
    sig = _make_signal_obj(Direction.BEARISH, trigger=25890.45, sl=25906.45, t1=25865.45, t2=25850.45)
    # Trade #37 scenario: 27950 PE (2060 pts ITM) with corrupted row underlying_spot=27950
    deep_itm_row = _make_chain_row(
        27950,
        spot=27950.0,
        pe_ltp=4864.70,
        pe_bid=4860.0,
        pe_ask=4869.0,
        pe_delta=-0.50,  # bogus delta in chain
    )
    bracket = build_option_bracket(sig, [deep_itm_row], 100000.0, NON_EXPIRY_CONFIG)
    assert not bracket.is_valid
    assert bracket.rejection_reason == "INVALID_DATA"

    # attach_options_sizing must also not overwrite strike_to_trade with out-of-window strike
    fake_bracket = replace(bracket, strike=27950)
    attach_options_sizing(sig, fake_bracket, NON_EXPIRY_CONFIG)
    assert abs(sig.strike_to_trade - sig.trigger_price) <= (
        NON_EXPIRY_CONFIG.options_max_atm_strikes * NON_EXPIRY_CONFIG.strike_interval
    )


# ---------------------------------------------------------------------------
# 3. Opening Chop Filter, OI Wall Re-Arming, VWAP Overextension & Execution Eligibility
# ---------------------------------------------------------------------------


def test_opening_filter_warms_buffers_and_does_not_consume_oi_wall_before_0930():
    engine = AresEngine()
    atm = _make_atm(25900.0)

    # Simulate an OI wall decision reaching QUALIFIED during warmup
    bias = _make_bias(ts=datetime(2026, 12, 1, 9, 20, tzinfo=IST))
    # Pre-seed filter to RETEST_READY and feed a qualifying retest at 09:28 IST
    engine.oi_wall_filter.current_wall_key = "CE:25950"
    engine.oi_wall_filter.state = "RETEST_READY"
    engine.oi_wall_filter.initial_interaction_timestamp = datetime(2026, 12, 1, 9, 20, tzinfo=IST)
    engine.oi_wall_filter.initial_interaction_price = 25940.0
    engine.oi_wall_filter.favourable_excursion_pts = 30.0
    engine.oi_wall_filter.retest_ready_timestamp = datetime(2026, 12, 1, 9, 25, tzinfo=IST)

    ts_0928 = datetime(2026, 12, 1, 9, 28, tzinfo=IST)
    retest_candle = _make_candle(ts_0928, 25942.0, 25945.0, 25932.0, 25935.0, vwap=25920.0)

    with patch.object(engine.oi_wall_detector, "update", return_value=bias):
        res = engine.tick(retest_candle, [], atm, 0.0, [])

    assert res is None
    assert len(engine.candle_buffer) == 1
    assert "CE:25950" not in engine.oi_wall_filter.consumed_wall_keys
    assert engine.oi_wall_filter.state == "RETEST_READY"
    assert engine.latest_oi_wall_context["rejection_reason"] == "SUPPRESSED_BY_OPENING_FILTER"

    # At 09:30 IST, the same wall can qualify and emit!
    ts_0930 = datetime(2026, 12, 1, 9, 30, tzinfo=IST)
    emit_candle = _make_candle(ts_0930, 25942.0, 25945.0, 25932.0, 25935.0, vwap=25920.0)
    with patch.object(engine.oi_wall_detector, "update", return_value=bias):
        sig = engine.tick(emit_candle, [], atm, 0.0, [])

    assert sig is not None
    assert sig.setup_type == SetupType.OI_WALL_REJECTION
    assert sig.market_context["execution_eligible"] is True
    assert "CE:25950" in engine.oi_wall_filter.consumed_wall_keys


def test_oi_wall_consumed_cooldown_rearms_after_60_minutes_when_moved_min_excursion():
    flt = OIWallEntryFilter()
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=IST)
    bias = _make_bias(ts=t0)
    flt.current_wall_key = "CE:25950"
    flt.state = "RETEST_READY"
    flt.initial_interaction_timestamp = t0 - timedelta(minutes=15)
    flt.initial_interaction_price = 25940.0
    flt.favourable_excursion_pts = 25.0
    flt.retest_ready_timestamp = t0 - timedelta(minutes=5)

    c_qual = _make_candle(t0, 25942.0, 25945.0, 25932.0, 25935.0)
    dec = flt.update(bias, c_qual, [])
    assert dec.status == "QUALIFIED"
    flt.acknowledge(dec, "EMITTED")
    assert "CE:25950" in flt.consumed_wall_keys

    # Within 60 mins (30 mins later), stays CONSUMED even if far away
    t30 = t0 + timedelta(minutes=30)
    dec30 = flt.update(bias, _make_candle(t30, 25910.0, 25915.0, 25905.0, 25910.0), [])
    assert dec30.status == "CONSUMED"

    # After 60 mins, if less than oi_wall_min_excursion_pts (10 pts < 20 pts from 25950), stays CONSUMED
    t65 = t0 + timedelta(minutes=65)
    dec_inside = flt.update(bias, _make_candle(t65, 25942.0, 25945.0, 25938.0, 25940.0), [])
    assert dec_inside.status == "CONSUMED"

    # After 60 mins AND >= oi_wall_min_excursion_pts (38 pts >= 20 pts from 25950), re-arms to TRACKING
    t66 = t0 + timedelta(minutes=66)
    dec_rearm = flt.update(bias, _make_candle(t66, 25915.0, 25920.0, 25910.0, 25912.0), [])
    assert dec_rearm.status == "WAITING"
    assert "CE:25950" not in flt.consumed_wall_keys
    assert flt.state in ("TRACKING", "PERSISTENT")
    assert flt.initial_interaction_timestamp is None


def test_oi_wall_rejects_vwap_overextension_on_stale_wall():
    flt = OIWallEntryFilter()
    t0 = datetime(2026, 12, 1, 11, 0, tzinfo=IST)
    # Bearish wall at 25950 with stale OI change (< 1.0%) while VWAP is 26000 (60 pts above close)
    bias = _make_bias(wall_oi_change_pct=0.4, ts=t0)
    flt.current_wall_key = "CE:25950"
    flt.state = "RETEST_READY"
    flt.initial_interaction_timestamp = t0 - timedelta(minutes=10)
    flt.initial_interaction_price = 25940.0
    flt.favourable_excursion_pts = 25.0
    flt.retest_ready_timestamp = t0 - timedelta(minutes=5)

    # Bearish direction: vwap - close = 26000 - 25940 = 60 pts > 45.0 pts
    c_ext = _make_candle(t0, 25945.0, 25948.0, 25938.0, 25940.0, vwap=26000.0)
    dec = flt.update(bias, c_ext, [])
    assert dec.status == "WAITING"
    assert "VWAP" in (dec.rejection_reason or "")


def test_execution_eligible_gating_and_iv_breakout_defaults():
    assert NON_EXPIRY_CONFIG.iv_breakout_enabled is True
    assert EXPIRY_CONFIG.iv_breakout_enabled is True

    engine = AresEngine()
    ts = datetime(2026, 12, 1, 10, 30, tzinfo=IST)
    candle = _make_candle(ts, 25900.0, 25910.0, 25890.0, 25905.0)
    atm = _make_atm(25905.0)

    for setup, extra_ctx, expected_eligible in [
        (SetupType.OI_WALL_REJECTION, {}, True),
        (SetupType.TREND_CONTINUATION, {}, True),
        (SetupType.FAILED_BREAKOUT, {}, True),
        (SetupType.EXHAUSTION_REVERSAL, {}, True),
        (SetupType.TREND_EXPANSION_RECLAIM, {}, True),
        (SetupType.TREND_EXPANSION_BREAKOUT, {}, True),
        (SetupType.TREND_EXPANSION_RECLAIM, {"signal_mode": "MANUAL_SIGNAL_REFERENCE"}, False),
        (SetupType.TREND_EXPANSION_BREAKOUT, {"signal_mode": "MANUAL_SIGNAL_REFERENCE"}, False),
        (SetupType.IV_GATED_BREAKOUT, {}, True),
    ]:
        sig = _make_signal_obj(Direction.BULLISH, ts=ts)
        sig.setup_type = setup
        sig.market_context.update(extra_ctx)

        engine.last_signal_time = None
        with patch.object(engine.oi_wall_detector, "update", return_value=None), \
             patch.object(engine.breakout_detector, "update", return_value=sig if setup == SetupType.FAILED_BREAKOUT else None), \
             patch.object(engine.trend_expansion_detector, "update", return_value=sig if setup in (SetupType.TREND_EXPANSION_RECLAIM, SetupType.TREND_EXPANSION_BREAKOUT) else None), \
             patch.object(engine.continuation_detector, "update", return_value=sig if setup == SetupType.TREND_CONTINUATION else None), \
             patch.object(engine.exhaustion_detector, "update", return_value=sig if setup == SetupType.EXHAUSTION_REVERSAL else None), \
             patch.object(engine.iv_breakout_detector, "update", return_value=sig if setup == SetupType.IV_GATED_BREAKOUT else None):
            if setup == SetupType.OI_WALL_REJECTION:
                with patch.object(engine.oi_wall_detector, "update", return_value=sig):
                    out = engine.tick(candle, [], atm, 0.0, [])
            else:
                out = engine.tick(candle, [], atm, 0.0, [])

        if setup != SetupType.OI_WALL_REJECTION:
            assert out is not None
        if out is not None:
            assert out.market_context["execution_eligible"] is expected_eligible


# ---------------------------------------------------------------------------
# 4. Spot exit_price invariant on OPTION_PREMIUM STOPPED_OUT_AT_BE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stranded_and_reconciled_option_be_exits_never_write_option_premium_as_spot_exit_price():
    pm = _make_pm()
    trade = _mock_trade_from_signal(_make_signal())
    trade.update(state="T1_HIT", stop_loss=trade["entry_price"])
    opt = trade["market_context"]["option_trailing"]
    event_at = "2026-12-01T05:38:09+00:00"
    opt.update(
        policy_version="option_premium_protection_v2",
        accounting_formula_version="one_lot_reference_v1",
        phase="POST_T1",
        highest_milestone=1,
        booked_fraction=0.5,
        remaining_fraction=0.5,
        original_option_entry=87.2,
        original_option_sl=78.0,
        locked_option_sl=87.2,
        protection_mode="BREAK_EVEN_COST",
        premium_stop_source="BREAK_EVEN_COST",
        execution_status="REFERENCE_TRIGGERED_NO_BROKER_FILL",
        accounting={"legs": {"T1": {"event_at": event_at, "spot_price": 22527.1, "option_price": 101.0}}},
    )
    opt["protective_option_exit"] = {
        "reason": "STOPPED_OUT_AT_BE",
        "stop_domain": "OPTION_PREMIUM",
        "source": "dhan_last_trade",
        "event_at": event_at,
        "option_close": 85.8,
        "option_stop": 87.2,
        "effective_stop": 87.2,
        "trigger_price": 85.8,
        "stop_source": "BREAK_EVEN_COST",
    }
    pm.active_trades = [trade]
    event_dt = datetime.fromisoformat(event_at)

    await pm.heal_stranded_option_exits(apply=True, grace_seconds=0, now=event_dt + timedelta(seconds=5))
    persisted = pm.analytics.rows[-1]
    # Must NEVER write option premium 85.8 into spot exit_price!
    assert persisted["exit_price"] != 85.8
    assert persisted["exit_price"] is None or persisted["exit_price"] > 1000.0
    assert opt["exit"]["option_close"] == 85.8


@pytest.mark.asyncio
async def test_reconcile_closed_option_rows_never_writes_option_premium_as_spot_exit_price():
    pm = _make_pm()
    trade = _mock_trade_from_signal(_make_signal())
    trade.update(state="T1_HIT", stop_loss=trade["entry_price"])
    opt = trade["market_context"]["option_trailing"]
    event_at = "2026-12-01T05:38:09+00:00"
    opt.update(
        policy_version="option_premium_protection_v2",
        accounting_formula_version="one_lot_reference_v1",
        phase="CLOSED",
        remaining_fraction=0.0,
        exit={
            "reason": "STOPPED_OUT_AT_BE",
            "exit_reason": "STOPPED_OUT_AT_BE",
            "stop_domain": "OPTION_PREMIUM",
            "event_at": event_at,
            "option_close": 85.8,
            "effective_stop": 87.2,
        },
        protective_option_exit={
            "reason": "STOPPED_OUT_AT_BE",
            "stop_domain": "OPTION_PREMIUM",
            "event_at": event_at,
            "option_close": 85.8,
            "effective_stop": 87.2,
        },
    )
    writes = []

    class _Table:
        def __init__(self, name):
            self.name = name
            self.payload = None

        def update(self, payload):
            self.payload = payload
            return self

        def eq(self, *_args):
            return self

        def execute(self):
            writes.append((self.name, self.payload))
            return type("Resp", (), {"data": [{}]})()

    class _Supa:
        def table(self, name):
            return _Table(name)

    pm.active_trades = [trade]
    pm.supabase = _Supa()
    event_dt = datetime.fromisoformat(event_at)
    await pm.heal_stranded_option_exits(apply=True, grace_seconds=0, now=event_dt + timedelta(seconds=5))
    written = {name: payload for name, payload in writes}
    assert written["active_trades"].get("exit_price") != 85.8
    assert written["trade_analytics"].get("exit_price") != 85.8
