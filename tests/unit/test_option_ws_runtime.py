"""Runtime integration tests for option WebSocket streaming in main._monitor_completed_atr."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fetchers.tick_feed import TickFeed
from options_candles import IST


def _v2_trade(*, state="T1_HIT", phase="POST_T1", security_id="47838", pending_exec=False):
    contract = {
        "security_id": security_id,
        "exchange_segment": "NSE_FNO",
        "expiry": "2026-12-01",
        "strike": 25750,
        "option_type": "PE",
    }
    execution = {"mode": "PAPER", "status": "EXIT_PENDING"} if pending_exec else {}
    return {
        "id": "trade-2034",
        "state": state,
        "market_context": {
            "execution": execution,
            "option_trailing": {
                "policy_version": "option_premium_protection_v2",
                "atr_enabled": False,
                "phase": phase,
                "contract": contract,
                "execution_route_pending": pending_exec,
            },
        },
    }, contract


@pytest.mark.asyncio
async def test_ws_option_wick_reaches_position_manager_and_skips_rest_when_fresh():
    import main

    now_utc = datetime(2026, 11, 27, 6, 8, 2, tzinfo=timezone.utc)
    now_ist = now_utc.astimezone(IST)
    trade, contract = _v2_trade()

    feed = TickFeed()
    feed._feed = MagicMock()
    feed._feed.subscribe_symbols = MagicMock()
    feed._feed.unsubscribe_symbols = MagicMock()

    positions = SimpleNamespace(
        active_trades=[trade],
        update_atr_trailing=AsyncMock(return_value=[]),
        update_option_market_events=AsyncMock(return_value=[("trade-2034", "STOPPED_OUT_AT_BE")]),
        mark_option_quote_unavailable=AsyncMock(),
    )
    dispatcher = SimpleNamespace(on_candles=AsyncMock(), on_option_observations=AsyncMock())
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(return_value=[]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    # First pass subscribes 47838 and falls back to REST (no WS ticks yet).
    await main._monitor_completed_atr(
        [], positions, dispatcher, price_fetcher=fetcher, current_time=now_ist, tick_feed=feed,
    )
    feed._feed.subscribe_symbols.assert_called_once()
    fetcher.fetch_option_observations.assert_awaited_once()

    # Sub-2s wick arrives over WebSocket and bounces before next wakeup.
    fetcher.fetch_option_observations.reset_mock()
    positions.update_option_market_events.reset_mock()
    with patch.object(feed, "_now_utc", return_value=now_utc + timedelta(seconds=1)):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "182.85", "LTT": "06:08:03"})
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "184.50", "LTT": "06:08:03"})
        await main._monitor_completed_atr(
            [], positions, dispatcher, price_fetcher=fetcher,
            current_time=(now_utc + timedelta(seconds=2)).astimezone(IST), tick_feed=feed,
        )

    fetcher.fetch_option_observations.assert_not_awaited()
    passed_quotes = positions.update_option_market_events.await_args.kwargs["option_quotes"]
    assert [q["price"] for q in passed_quotes] == [182.85, 184.50]

    # Once trade closes, subscription is removed.
    trade["state"] = "CLOSED"
    await main._monitor_completed_atr(
        [], positions, dispatcher, price_fetcher=fetcher,
        current_time=(now_utc + timedelta(seconds=4)).astimezone(IST), tick_feed=feed,
    )
    feed._feed.unsubscribe_symbols.assert_called_once()


@pytest.mark.asyncio
async def test_pending_paper_execution_still_queries_rest_for_bid_ask_depth():
    import main

    now_utc = datetime(2026, 11, 27, 6, 8, 2, tzinfo=timezone.utc)
    trade, contract = _v2_trade(pending_exec=True)

    feed = TickFeed()
    feed._feed = MagicMock()
    feed.sync_option_subscriptions({contract["security_id"]: contract})
    with patch.object(feed, "_now_utc", return_value=now_utc):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "182.85", "LTT": "06:08:02"})

    rest_quote = {
        "contract": contract,
        "price": 182.90,
        "bid": 182.75,
        "ask": 183.00,
        "observed_at": now_utc.astimezone(IST).isoformat(),
        "received_at": now_utc.astimezone(IST).isoformat(),
        "source": "dhan_last_trade",
    }
    positions = SimpleNamespace(
        active_trades=[trade],
        update_atr_trailing=AsyncMock(return_value=[]),
        update_option_market_events=AsyncMock(return_value=[]),
        mark_option_quote_unavailable=AsyncMock(),
    )
    dispatcher = SimpleNamespace(on_candles=AsyncMock(), on_option_observations=AsyncMock())
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(return_value=[rest_quote]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    with patch.object(feed, "_now_utc", return_value=now_utc + timedelta(seconds=1)):
        await main._monitor_completed_atr(
            [], positions, dispatcher, price_fetcher=fetcher,
            current_time=(now_utc + timedelta(seconds=1)).astimezone(IST), tick_feed=feed,
        )

    fetcher.fetch_option_observations.assert_awaited_once_with([contract])
    passed_quotes = positions.update_option_market_events.await_args.kwargs["option_quotes"]
    assert [q["price"] for q in passed_quotes] == [182.85, 182.90]


@pytest.mark.asyncio
async def test_stale_ltt_ws_tick_does_not_suppress_rest_fallback():
    import main

    now_utc = datetime(2026, 11, 27, 6, 8, 10, tzinfo=timezone.utc)
    trade, contract = _v2_trade()

    feed = TickFeed()
    feed._feed = MagicMock()
    feed.sync_option_subscriptions({contract["security_id"]: contract})
    # Stale LTT (10s older than receipt) must be dropped by WS drain & fall back to REST.
    with patch.object(feed, "_now_utc", return_value=now_utc):
        feed._on_ticks(MagicMock(), {
            "exchange_segment": 2, "security_id": 47838, "LTP": "182.00",
            "LTT": (now_utc - timedelta(seconds=10)).isoformat(),
        })

    rest_quote = {
        "contract": contract, "price": 183.10, "bid": 183.00, "ask": 183.20,
        "observed_at": now_utc.astimezone(IST).isoformat(),
        "received_at": now_utc.astimezone(IST).isoformat(),
        "source": "dhan_last_trade",
    }
    positions = SimpleNamespace(
        active_trades=[trade],
        update_atr_trailing=AsyncMock(return_value=[]),
        update_option_market_events=AsyncMock(return_value=[]),
        mark_option_quote_unavailable=AsyncMock(),
    )
    dispatcher = SimpleNamespace(on_candles=AsyncMock(), on_option_observations=AsyncMock())
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(return_value=[rest_quote]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    await main._monitor_completed_atr(
        [], positions, dispatcher, price_fetcher=fetcher,
        current_time=(now_utc + timedelta(seconds=1)).astimezone(IST), tick_feed=feed,
    )
    fetcher.fetch_option_observations.assert_awaited_once_with([contract])
    passed_quotes = positions.update_option_market_events.await_args.kwargs["option_quotes"]
    assert [q["price"] for q in passed_quotes] == [183.10]


@pytest.mark.asyncio
async def test_mixed_ws_and_rest_fetches_backup_rest_for_near_stale_ws_contract():
    import main

    now_utc = datetime(2026, 11, 27, 6, 8, 10, tzinfo=timezone.utc)
    trade_a, contract_a = _v2_trade(security_id="47838")
    trade_b, contract_b = _v2_trade(security_id="47839")
    trade_b["id"] = "trade-2035"

    feed = TickFeed()
    feed._feed = MagicMock()
    feed.sync_option_subscriptions({"47838": contract_a, "47839": contract_b})
    # Contract A tick is 4.0s old (< 5s, > 3s margin); Contract B has no WS ticks yet.
    with patch.object(feed, "_now_utc", return_value=now_utc - timedelta(seconds=4)):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "184.10"})

    rest_a = {
        "contract": contract_a, "price": 184.20, "bid": 184.10, "ask": 184.30,
        "observed_at": now_utc.astimezone(IST).isoformat(),
        "received_at": now_utc.astimezone(IST).isoformat(),
        "source": "dhan_last_trade",
    }
    rest_b = {
        "contract": contract_b, "price": 112.00, "bid": 111.90, "ask": 112.10,
        "observed_at": now_utc.astimezone(IST).isoformat(),
        "received_at": now_utc.astimezone(IST).isoformat(),
        "source": "dhan_last_trade",
    }
    positions = SimpleNamespace(
        active_trades=[trade_a, trade_b],
        update_atr_trailing=AsyncMock(return_value=[]),
        update_option_market_events=AsyncMock(return_value=[]),
        mark_option_quote_unavailable=AsyncMock(),
    )
    dispatcher = SimpleNamespace(on_candles=AsyncMock(), on_option_observations=AsyncMock())
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(return_value=[rest_a, rest_b]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    await main._monitor_completed_atr(
        [], positions, dispatcher, price_fetcher=fetcher,
        current_time=now_utc.astimezone(IST), tick_feed=feed,
    )
    # Multi-contract cycle fetches REST backup for A (4s old) alongside missing B.
    fetched = fetcher.fetch_option_observations.await_args.args[0]
    assert [c["security_id"] for c in fetched] == ["47838", "47839"]

    # Pure single-contract cycle with a 4.0s WS tick still skips REST.
    fetcher.fetch_option_observations.reset_mock()
    single_positions = SimpleNamespace(
        active_trades=[trade_a],
        update_atr_trailing=AsyncMock(return_value=[]),
        update_option_market_events=AsyncMock(return_value=[]),
        mark_option_quote_unavailable=AsyncMock(),
    )
    feed.sync_option_subscriptions({"47838": contract_a})
    with patch.object(feed, "_now_utc", return_value=now_utc - timedelta(seconds=4)):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "184.15"})

    await main._monitor_completed_atr(
        [], single_positions, dispatcher, price_fetcher=fetcher,
        current_time=now_utc.astimezone(IST), tick_feed=feed,
    )
    fetcher.fetch_option_observations.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_position_manager_closes_on_sub_2s_ws_wick_below_be():
    import main
    from tests.unit.test_dual_domain_option_targets import _make_test_trade, _setup_pm

    trade = _make_test_trade(direction="BEARISH", phase="POST_T1")  # sec_id=51235, BE=189.0
    pm = _setup_pm(trade)
    contract = trade["market_context"]["option_trailing"]["contract"]
    tick_at = datetime(2026, 11, 18, 11, 47, 1, tzinfo=IST)

    feed = TickFeed()
    feed._feed = MagicMock()
    feed.sync_option_subscriptions({contract["security_id"]: contract})
    with patch.object(feed, "_now_utc", return_value=tick_at.astimezone(timezone.utc)):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 51235, "LTP": "188.50"})
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 51235, "LTP": "191.00"})

    dispatcher = SimpleNamespace(
        on_candles=AsyncMock(),
        on_option_observations=AsyncMock(),
        on_option_stop=AsyncMock(),
        on_spot=AsyncMock(),
    )
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(return_value=[]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    with patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await main._monitor_completed_atr(
            [], pm, dispatcher, price_fetcher=fetcher,
            current_time=tick_at + timedelta(seconds=1), tick_feed=feed,
        )

    fetcher.fetch_option_observations.assert_not_awaited()
    assert trade["state"] == "CLOSED"
    assert trade["market_context"]["option_trailing"]["phase"] == "CLOSED"
    exit_info = trade["market_context"]["option_trailing"]["exit"]
    assert exit_info["reason"] == "STOPPED_OUT_AT_BE"
    assert exit_info["option_close"] == 188.50


@pytest.mark.asyncio
async def test_inactive_ws_falls_back_to_rest():
    import main

    now_utc = datetime(2026, 11, 27, 6, 8, 10, tzinfo=timezone.utc)
    trade, contract = _v2_trade()
    feed = TickFeed()  # Not started -> is_active is False

    rest_quote = {
        "contract": contract, "price": 183.40, "bid": 183.30, "ask": 183.50,
        "observed_at": now_utc.astimezone(IST).isoformat(),
        "received_at": now_utc.astimezone(IST).isoformat(),
        "source": "dhan_last_trade",
    }
    positions = SimpleNamespace(
        active_trades=[trade],
        update_atr_trailing=AsyncMock(return_value=[]),
        update_option_market_events=AsyncMock(return_value=[]),
        mark_option_quote_unavailable=AsyncMock(),
    )
    dispatcher = SimpleNamespace(on_candles=AsyncMock(), on_option_observations=AsyncMock())
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(return_value=[rest_quote]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    await main._monitor_completed_atr(
        [], positions, dispatcher, price_fetcher=fetcher,
        current_time=(now_utc + timedelta(seconds=1)).astimezone(IST), tick_feed=feed,
    )
    fetcher.fetch_option_observations.assert_awaited_once_with([contract])
    passed_quotes = positions.update_option_market_events.await_args.kwargs["option_quotes"]
    assert [q["price"] for q in passed_quotes] == [183.40]


@pytest.mark.asyncio
async def test_mixed_ws_rest_failure_does_not_mark_valid_4s_ws_contract_unavailable():
    import main

    now_utc = datetime(2026, 11, 27, 6, 8, 10, tzinfo=timezone.utc)
    trade_a, contract_a = _v2_trade(security_id="47838")
    trade_b, contract_b = _v2_trade(security_id="47839")
    trade_b["id"] = "trade-2035"

    feed = TickFeed()
    feed._feed = MagicMock()
    feed.sync_option_subscriptions({"47838": contract_a, "47839": contract_b})
    # Contract A tick is 4.0s old (valid within 5.0s, but backup REST requested on multi-contract cycle).
    with patch.object(feed, "_now_utc", return_value=now_utc - timedelta(seconds=4)):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "184.10"})

    positions = SimpleNamespace(
        active_trades=[trade_a, trade_b],
        update_atr_trailing=AsyncMock(return_value=[]),
        update_option_market_events=AsyncMock(return_value=[]),
        mark_option_quote_unavailable=AsyncMock(),
    )
    dispatcher = SimpleNamespace(on_candles=AsyncMock(), on_option_observations=AsyncMock())
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(side_effect=RuntimeError("REST 429")),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    await main._monitor_completed_atr(
        [], positions, dispatcher, price_fetcher=fetcher,
        current_time=now_utc.astimezone(IST), tick_feed=feed,
    )
    positions.mark_option_quote_unavailable.assert_awaited_once()
    marked = positions.mark_option_quote_unavailable.await_args.args[0]
    assert list(marked.keys()) == ["47839"]


@pytest.mark.asyncio
async def test_mixed_ws_wick_not_expired_by_slow_rest_latency(monkeypatch):
    import main
    from tests.unit.test_dual_domain_option_targets import _make_test_trade, _setup_pm

    trade_a = _make_test_trade(direction="BEARISH", phase="POST_T1")  # sec_id=51235, BE=189.0
    trade_a["market_context"]["option_trailing"]["atr_enabled"] = False
    trade_b = _make_test_trade(direction="BULLISH", phase="POST_T1")  # sec_id=51234
    trade_b["id"] = "trade-b"
    trade_b["market_context"]["option_trailing"]["atr_enabled"] = False
    pm = _setup_pm(trade_a)
    pm.active_trades.append(trade_b)
    contract_a = trade_a["market_context"]["option_trailing"]["contract"]
    contract_b = trade_b["market_context"]["option_trailing"]["contract"]

    t_drain = datetime(2026, 11, 18, 11, 47, 5, tzinfo=IST)
    t_tick = t_drain - timedelta(seconds=4, milliseconds=600)
    t_rest = t_drain + timedelta(milliseconds=700)
    t_replay = t_drain + timedelta(milliseconds=800)
    t_dispatch = t_drain + timedelta(milliseconds=900)

    feed = TickFeed()
    feed._feed = MagicMock()
    feed.sync_option_subscriptions({"51235": contract_a, "51234": contract_b})
    with patch.object(feed, "_now_utc", return_value=t_tick.astimezone(timezone.utc)):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 51235, "LTP": "188.50"})

    rest_quote_b = {
        "contract": contract_b,
        "price": 195.00,
        "observed_at": t_rest.isoformat(),
        "received_at": t_rest.isoformat(),
        "source": "dhan_last_trade",
    }
    dispatcher = SimpleNamespace(
        on_candles=AsyncMock(),
        on_option_observations=AsyncMock(),
        on_option_stop=AsyncMock(),
        on_spot=AsyncMock(),
    )
    fetcher = SimpleNamespace(
        fetch_option_observations=AsyncMock(return_value=[rest_quote_b]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )

    clock = iter((t_drain, t_rest, t_replay, t_dispatch))

    class FakeDatetime:
        @classmethod
        def now(cls, tz=None):
            return next(clock)

    monkeypatch.setattr(main, "datetime", FakeDatetime)
    with patch.object(feed, "_now_utc", return_value=t_drain.astimezone(timezone.utc)), \
         patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await main._monitor_completed_atr(
            [], pm, dispatcher, price_fetcher=fetcher, tick_feed=feed,
        )

    assert trade_a["state"] == "CLOSED"
    exit_info = trade_a["market_context"]["option_trailing"]["exit"]
    assert exit_info["reason"] == "STOPPED_OUT_AT_BE"
    assert exit_info["option_close"] == 188.50


@pytest.mark.asyncio
async def test_monitor_rest_without_candle_forwards_tick_feed_during_spot_only_stall(monkeypatch):
    import main
    from tests.unit.test_dual_domain_option_targets import _make_test_trade, _setup_pm

    trade = _make_test_trade(direction="BEARISH", phase="POST_T1")  # sec_id=51235, BE=189.0
    trade["market_context"]["option_trailing"]["atr_enabled"] = False
    pm = _setup_pm(trade)
    contract = trade["market_context"]["option_trailing"]["contract"]
    now_utc = datetime(2026, 11, 18, 6, 17, 5, tzinfo=timezone.utc)

    feed = TickFeed()
    feed._feed = MagicMock()
    feed._feed.subscribe_symbols = MagicMock()
    feed.sync_option_subscriptions({contract["security_id"]: contract})
    # Spot WS stalled (30s old), while option WS tick just delivered a wick below BE.
    feed._latest_price = 25160.0
    feed._latest_received_at = now_utc - timedelta(seconds=30)
    with patch.object(feed, "_now_utc", return_value=now_utc):
        assert main._tick_feed_is_live(feed) is False
    with patch.object(feed, "_now_utc", return_value=now_utc - timedelta(seconds=1)):
        feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 51235, "LTP": "188.50"})

    fetcher = SimpleNamespace(
        watch_candles=[],
        fetch_latest_spot=AsyncMock(return_value=25160.0),
        fetch_option_observations=AsyncMock(return_value=[]),
        fetch_option_candles=AsyncMock(return_value=[]),
    )
    dispatcher = SimpleNamespace(
        on_candles=AsyncMock(),
        on_option_observations=AsyncMock(),
        on_option_stop=AsyncMock(),
        on_spot=AsyncMock(),
    )

    class FixedDatetime:
        @classmethod
        def now(cls, tz=None):
            return now_utc.astimezone(tz or timezone.utc)

    monkeypatch.setattr(main, "datetime", FixedDatetime)
    with patch.object(feed, "_now_utc", return_value=now_utc), \
         patch("position_manager.send_option_lifecycle_event", new=AsyncMock(return_value="DELIVERED")):
        await main._monitor_rest_without_candle(
            fetcher, None, pm, None, dispatcher, tick_feed=feed,
        )

    fetcher.fetch_option_observations.assert_not_awaited()
    assert trade["state"] == "CLOSED"
    assert trade["market_context"]["option_trailing"]["exit"]["reason"] == "STOPPED_OUT_AT_BE"


