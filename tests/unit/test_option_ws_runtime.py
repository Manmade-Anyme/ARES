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
