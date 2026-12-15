"""Unit tests for the Telegram alert transport and formatters (TASK-20261124).

Covers the ADR-20261124 implementation contract:
  * Pure HTML formatters (bullish, bearish, and missing optional fields).
  * Transport success, rate-limit (429), and timeout containment.
  * HTML escaping and payload truncation.
  * Dual-channel dispatch fault isolation in `alerts.py`.
  * The durable option lifecycle outbox contract (Discord governs / Telegram-only).
"""

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import alerts
import telegram_alerts
from models import (
    AresSignal,
    Direction,
    OIWallBias,
    OIWallWatchCancellation,
    OptionGreeks,
    OptionOrderBracket,
    SetupType,
)

IST = timezone(timedelta(hours=5, minutes=30))


def make_signal(**overrides: Any) -> AresSignal:
    base: dict[str, Any] = dict(
        setup_type=SetupType.FAILED_BREAKOUT,
        direction=Direction.BULLISH,
        trigger_price=24150.25,
        stop_loss=24120.0,
        target_1=24185.0,
        target_2=24220.0,
        confidence="HIGH",
        reasons=["Clean rejection at wall", "3/3 snapshots persistent"],
        timestamp=datetime(2026, 11, 24, 10, 15, tzinfo=IST),
        strike_to_trade=24150,
        option_type="CE",
        display_id="1140",
    )
    base.update(overrides)
    ml_prediction = base.pop("ml_prediction", None)
    signal = AresSignal(**base)
    if ml_prediction is not None:
        setattr(signal, "ml_prediction", ml_prediction)
    return signal


def make_bias() -> OIWallBias:
    return OIWallBias(
        wall_key="PE:24100",
        wall_strike=24100.0,
        wall_option_type="PE",
        direction=Direction.BULLISH,
        trade_option_type="CE",
        wall_oi=14200000,
        wall_oi_change_pct=12.5,
        relative_percentile=90.0,
        first_seen=datetime(2026, 11, 24, 10, 0, tzinfo=IST),
        last_seen=datetime(2026, 11, 24, 10, 10, tzinfo=IST),
        persistence_snapshots=3,
        persistence_duration_seconds=180.0,
        state="RETEST_READY",
        initial_interaction_timestamp=None,
        initial_interaction_price=None,
        favourable_excursion_pts=0.0,
        reasons=(),
    )


def make_bracket() -> OptionOrderBracket:
    return OptionOrderBracket(
        security_id="NIFTY26NOV24150CE",
        expiry_date="26-Nov-2026",
        strike=24150,
        option_type="CE",
        entry_limit=112.5,
        synthetic_spot_sl=24120.0,
        catastrophic_opt_sl=89.0,
        target_1=138.0,
        target_2=162.0,
        lots=4,
        greeks=OptionGreeks(delta=0.512, gamma=0.0024, theta=-12.4, vega=14.2, iv=13.8),
        is_valid=True,
        lot_size=65,
    )


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------

class TestFormatters:

    def test_format_signal_bullish_full(self):
        signal = make_signal(
            oi_wall_context={
                "wall_strike": 24100,
                "wall_option_type": "PE",
                "wall_oi": 14200000,
                "wall_oi_change_pct": 12.5,
                "persistence_snapshots": 3,
                "retest_timestamp": "2026-11-24T04:44:00+00:00",
                "initial_interaction_timestamp": "2026-11-24T04:42:00+00:00",
                "favourable_excursion_pts": 15.25,
            },
            bracket=make_bracket(),
            option_premium=112.5,
            capital=500000.0,
            risk_pct=1.4,
            ml_prediction={"probability": 0.784, "model_version": "v1"},
        )
        text = telegram_alerts.format_telegram_signal(signal, 24150.25, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST))
        assert text == (
            "🚨 🐂 🟢 <b>#1140 SIGNAL DETECTED</b>\n"
            "📍 <b>Spot:</b> <b>24150.25</b> ⚡ <b>Trade:</b> <b>24150 CE</b>\n"
            "✅ <b>Entry:</b> <b>24150.25</b>\n"
            "🛑 <b>SL:</b> <b>24120.00</b>\n"
            "🎯 <b>Target:</b> <b>T1=24185.00 | T2=24220.00</b>\n"
            "✅ <b>Option Entry:</b> <b>₹ 112.50</b> (LTP: ₹ 112.50)\n"
            "🛑 <b>Option SL:</b> <b>₹ 89.00</b>\n"
            "🎯 <b>Option Target:</b> <b>T1=₹ 138.00 | T2=₹ 162.00</b>"
        )
        assert "Time:" not in text
        assert "IST" not in text

    def test_format_signal_option_bracket_zero_lots_and_distinct_ltp(self):
        from dataclasses import replace

        bracket = replace(make_bracket(), entry_limit=114.25, lots=0, is_valid=False,
                          rejection_reason="INSUFFICIENT_CAPITAL_OR_RISK_BUDGET")
        signal = make_signal(
            bracket=bracket,
            options_sizing_status="INSUFFICIENT_CAPITAL_OR_RISK_BUDGET",
            option_premium=112.5,
        )
        text = telegram_alerts.format_telegram_signal(signal, 24150.25, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST))
        assert "✅ <b>Option Entry:</b> <b>₹ 114.25</b> (LTP: ₹ 112.50)" in text
        assert "🛑 <b>Option SL:</b> <b>₹ 89.00</b>" in text
        assert "🎯 <b>Option Target:</b> <b>T1=₹ 138.00 | T2=₹ 162.00</b>" in text

    def test_format_signal_option_unavailable_and_legacy_fallback(self):
        from dataclasses import replace

        no_greeks_bracket = replace(make_bracket(), greeks=None, is_valid=False, rejection_reason="SL_TOO_TIGHT")
        sig_no_greeks = make_signal(bracket=no_greeks_bracket, options_sizing_status="INVALID_DATA")
        text_no_greeks = telegram_alerts.format_telegram_signal(
            sig_no_greeks, 24150.25, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST)
        )
        assert "📐 <b>Option:</b> Option prices unavailable (SL_TOO_TIGHT)." in text_no_greeks

        sig_calc_failed = make_signal(
            bracket=None,
            options_sizing_status="INVALID_DATA",
            suggested_lots=0,
            market_context={"options_sizing": {"status": "INVALID_DATA", "rejection_reason": "CALCULATION_FAILED"}},
        )
        text_failed = telegram_alerts.format_telegram_signal(
            sig_calc_failed, 24150.25, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST)
        )
        assert "📐 <b>Option:</b> Option prices unavailable (CALCULATION_FAILED)." in text_failed

        sig_legacy = make_signal(
            bracket=None,
            suggested_lots=2,
            option_premium=105.0,
            option_sl=82.5,
            option_target=130.0,
            market_context={"options_sizing": {"target_2": 155.0}},
        )
        text_legacy = telegram_alerts.format_telegram_signal(
            sig_legacy, 24150.25, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST)
        )
        assert "✅ <b>Option Entry:</b> <b>₹ 105.00</b>" in text_legacy
        assert "🛑 <b>Option SL:</b> <b>₹ 82.50</b>" in text_legacy
        assert "🎯 <b>Option Target:</b> <b>T1=₹ 130.00 | T2=₹ 155.00</b>" in text_legacy

    def test_format_signal_bearish_minimal(self):
        signal = make_signal(
            direction=Direction.BEARISH,
            option_type="PE",
            reasons=[],
            ml_prediction=None,
            bracket=None,
        )
        text = telegram_alerts.format_telegram_signal(signal, 23950.0, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST))
        assert "🚨 🐻 🔴 <b>#1140 SIGNAL DETECTED</b>" in text
        assert "⚡ <b>Trade:</b> <b>24150 PE</b>" in text
        assert "🛑 <b>SL:</b> <b>24120.00</b>" in text

    def test_format_signal_escapes_html(self):
        signal = make_signal(option_type="CE<1&2>")
        text = telegram_alerts.format_telegram_signal(signal, 24000.0, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST))
        assert "24150 CE&lt;1&amp;2&gt;" in text

    def test_format_trade_update_t1_hit(self):
        trade = {
            "display_id": "1140",
            "setup_type": "FAILED_BREAKOUT",
            "direction": "BULLISH",
            "entry_price": 24150.25,
            "stop_loss": 24150.25,
            "state": "T1_HIT",
        }
        text = telegram_alerts.format_telegram_trade_update(trade, 24186.10, "T1_HIT", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert "🎯 🟢 <b>#1140 TRADE UPDATE:</b>" in text
        assert "Time:" not in text
        assert "IST" not in text
        assert "Target 1 Reached" in text
        assert "⭐ <b>Status:</b> <b>T1_HIT</b>" in text
        assert "🎯 <b>Trigger Source:</b> Spot Index Touch" in text
        assert "Estimated Option Exit" not in text

    def test_format_trade_update_sl_hit(self):
        trade = {
            "display_id": "1140",
            "setup_type": "FAILED_BREAKOUT",
            "direction": "BEARISH",
            "entry_price": 24000.0,
            "stop_loss": 24025.0,
            "state": "CLOSED",
        }
        text = telegram_alerts.format_telegram_trade_update(trade, 24025.0, "SL_HIT", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert "💥 🛑 <b>#1140 TRADE UPDATE:</b>" in text
        assert "Time:" not in text
        assert "IST" not in text
        assert "FAILED_BREAKOUT" not in text
        assert "(BEARISH)" not in text
        assert "Stop Loss Hit. Trade Closed." in text
        assert "⭐ <b>Status:</b> <b>CLOSED</b>" in text

    def test_format_trade_update_t2_touched_runner(self):
        trade = {
            "display_id": "1140",
            "setup_type": "FAILED_BREAKOUT",
            "direction": "BULLISH",
            "entry_price": 24150.25,
            "stop_loss": 24150.25,
            "state": "POST_T1",
            "market_context": {
                "target_milestones": {
                    "t2": {
                        "touched_at": "2026-11-24T05:00:00+00:00",
                        "time_basis": "candle_start",
                        "target_spot": 24220.0,
                        "spot_points_from_entry": 69.75,
                    }
                }
            },
        }
        text = telegram_alerts.format_telegram_trade_update(trade, 24220.0, "T2_TOUCHED", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert text == (
            "🚨 🐂 🟢 <b>#1140 TRADE UPDATE:</b>\n"
            "🛑 <b>New SL:</b> <b>24150.25</b>\n"
            "⭐ <b>Status:</b> <b>POST_T1</b>\n"
            "🎯 <b>Spot T2:</b> 24220.00\n"
            "🕒 <b>Time reference:</b> 24-Nov-2026 10:30:00 IST (candle start; exact touch time unknown)"
        )

    def test_markdown_bold_conversion(self):
        assert telegram_alerts._markdown_bold_to_html("**bold** text") == "<b>bold</b> text"
        assert telegram_alerts._markdown_bold_to_html("a < b") == "a &lt; b"


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

class TestTransport:

    @pytest.mark.asyncio
    async def test_send_raw_success(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            client.post.return_value = resp
            client_cls.return_value.__aenter__.return_value = client

            ok = await telegram_alerts.send_telegram_raw("tok", "chat", "hello")
            assert ok is True
            url = client.post.call_args.args[0]
            assert url == "https://api.telegram.org/bottok/sendMessage"
            payload = client.post.call_args.kwargs["json"]
            assert payload["chat_id"] == "chat"
            assert payload["text"] == "hello"
            assert payload["parse_mode"] == "HTML"
            assert payload["disable_web_page_preview"] is True

    @pytest.mark.asyncio
    async def test_send_raw_rate_limited(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            resp = MagicMock()
            resp.status_code = 429
            resp.json.return_value = {"parameters": {"retry_after": 7}}
            client.post.return_value = resp
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw("tok", "chat", "hello") is False

    @pytest.mark.asyncio
    async def test_send_raw_timeout(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.post.side_effect = httpx.TimeoutException("connect timed out")
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw("tok", "chat", "hello") is False

    @pytest.mark.asyncio
    async def test_send_raw_http_error(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.post.side_effect = httpx.HTTPStatusError("400", request=MagicMock(), response=MagicMock())
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw("tok", "chat", "hello") is False

    @pytest.mark.asyncio
    async def test_send_raw_truncates_over_4000(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            client.post.return_value = resp
            client_cls.return_value.__aenter__.return_value = client

            long_text = "x" * 5000
            await telegram_alerts.send_telegram_raw("tok", "chat", long_text)
            payload = client.post.call_args.kwargs["json"]
            assert len(payload["text"]) <= 4000
            assert payload["text"].endswith("...[truncated]")

    @pytest.mark.asyncio
    async def test_send_raw_empty_args_no_call(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            assert await telegram_alerts.send_telegram_raw("", "chat", "hello") is False
            assert await telegram_alerts.send_telegram_raw("tok", "", "hello") is False
            assert await telegram_alerts.send_telegram_raw("tok", "chat", "") is False
            client_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_raw_status_delivered(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            client.post.return_value = resp
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw_status("tok", "chat", "hello") == "DELIVERED"

    @pytest.mark.asyncio
    async def test_send_raw_status_rate_limited_failed(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            resp = MagicMock()
            resp.status_code = 429
            resp.json.return_value = {"parameters": {"retry_after": 1}}
            client.post.return_value = resp
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw_status("tok", "chat", "hello") == "FAILED"

    @pytest.mark.asyncio
    async def test_send_raw_status_timeout_ambiguous(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.post.side_effect = httpx.TimeoutException("timed out")
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw_status("tok", "chat", "hello") == "AMBIGUOUS"

    @pytest.mark.asyncio
    async def test_send_raw_status_http_error_failed(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.post.side_effect = httpx.HTTPStatusError("401", request=MagicMock(), response=MagicMock())
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw_status("tok", "chat", "hello") == "FAILED"


# ---------------------------------------------------------------------------
# High-level senders (config gating)
# ---------------------------------------------------------------------------

class TestSenders:

    @pytest.mark.asyncio
    async def test_send_signal_not_configured(self):
        with patch("telegram_alerts.telegram_configured", return_value=False), \
             patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            assert await telegram_alerts.send_telegram_signal(make_signal(), 24000.0) is False
            client_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_signal_success(self):
        with patch("telegram_alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_raw", new_callable=AsyncMock) as mock_raw, \
             patch("telegram_alerts.telegram_configured", return_value=True):
            mock_settings.telegram_bot_token = "tok"
            mock_settings.telegram_chat_id = "chat"
            mock_raw.return_value = True

            assert await telegram_alerts.send_telegram_signal(make_signal(), 24000.0) is True
            mock_raw.assert_awaited_once()
            assert mock_raw.call_args.args[0] == "tok"
            assert mock_raw.call_args.args[1] == "chat"
            assert "SIGNAL DETECTED" in mock_raw.call_args.args[2]

    @pytest.mark.asyncio
    async def test_send_lifecycle_not_configured(self):
        with patch("telegram_alerts.telegram_configured", return_value=False):
            assert await telegram_alerts.send_telegram_lifecycle_event({"type": "T1_HIT", "trade": {}}) == "FAILED"

    @pytest.mark.asyncio
    async def test_send_lifecycle_delivered(self):
        with patch("telegram_alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_raw_status", new_callable=AsyncMock) as mock_status, \
             patch("telegram_alerts.telegram_configured", return_value=True):
            mock_settings.telegram_bot_token = "tok"
            mock_settings.telegram_chat_id = "chat"
            mock_status.return_value = "DELIVERED"

            result = await telegram_alerts.send_telegram_lifecycle_event(
                {"type": "T1_HIT", "trade": {"direction": "BULLISH"}, "index_price": 24000.0}
            )
            assert result == "DELIVERED"
            assert "TRADE UPDATE" in mock_status.call_args.args[2]


# ---------------------------------------------------------------------------
# Dual-channel dispatch in alerts.py
# ---------------------------------------------------------------------------

class TestDualDispatch:

    @pytest.mark.asyncio
    async def test_send_discord_nothing_configured(self):
        with patch("alerts._telegram_configured", return_value=False), \
             patch("alerts.settings") as mock_settings, \
             patch("alerts.httpx.AsyncClient") as client_cls:
            mock_settings.discord_webhook_url = ""
            assert await alerts.send_discord(make_signal(), 24000.0) is False
            client_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_discord_dual_success(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_signal", new_callable=AsyncMock) as mock_telegram, \
             patch("alerts._send_discord_signal_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            mock_discord.return_value = True
            mock_telegram.return_value = True

            assert await alerts.send_discord(make_signal(), 24000.0) is True
            mock_discord.assert_awaited_once()
            mock_telegram.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_discord_isolates_telegram_exception(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_signal", new_callable=AsyncMock) as mock_telegram, \
             patch("alerts._send_discord_signal_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            mock_discord.return_value = True
            mock_telegram.side_effect = httpx.ConnectError("telegram down")

            assert await alerts.send_discord(make_signal(), 24000.0) is True

    @pytest.mark.asyncio
    async def test_send_discord_isolates_discord_failure(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_signal", new_callable=AsyncMock) as mock_telegram, \
             patch("alerts._send_discord_signal_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            mock_discord.return_value = False
            mock_telegram.return_value = True

            assert await alerts.send_discord(make_signal(), 24000.0) is True

    @pytest.mark.asyncio
    async def test_send_discord_both_fail(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_signal", new_callable=AsyncMock) as mock_telegram, \
             patch("alerts._send_discord_signal_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            mock_discord.return_value = False
            mock_telegram.return_value = False

            assert await alerts.send_discord(make_signal(), 24000.0) is False

    @pytest.mark.asyncio
    async def test_send_watchlist_discord_only(self):
        with patch("alerts.settings") as mock_settings, \
             patch("alerts._send_watchlist_discord_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.oi_wall_enable_watchlist_alert = True
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            mock_discord.return_value = True

            assert await alerts.send_watchlist_alert(make_bias(), 24075.0) is True
            mock_discord.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_cancellation_discord_only(self):
        with patch("alerts.settings") as mock_settings, \
             patch("alerts._send_watchlist_cancellation_discord_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            mock_discord.return_value = True

            event = OIWallWatchCancellation(
                bias=make_bias(),
                watch_timestamp=datetime(2026, 11, 24, 10, 10, tzinfo=IST),
                timestamp=datetime(2026, 11, 24, 10, 25, tzinfo=IST),
                spot=24088.4,
                reason="Session ended",
            )
            assert await alerts.send_watchlist_cancellation(event) is True
            mock_discord.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_trade_update_dual(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_trade_update", new_callable=AsyncMock) as mock_telegram, \
             patch("alerts._send_trade_update_discord_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            trade = {"direction": "BULLISH", "entry_price": 24000.0, "stop_loss": 23975.0, "state": "OPEN"}
            await alerts.send_trade_update(trade, 24000.0, "T1_HIT")
            mock_discord.assert_awaited_once()
            mock_telegram.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_startup_alert_discord_only(self):
        with patch("alerts.settings") as mock_settings, \
             patch("alerts._send_startup_discord_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"

            await alerts.send_startup_alert(24200.0, 23980.0)
            mock_discord.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_error_alert_discord_only(self):
        with patch("alerts.settings") as mock_settings, \
             patch("alerts._send_error_discord_raw", new_callable=AsyncMock) as mock_discord:
            mock_settings.discord_health_webhook_url = "http://discord.invalid/health"
            mock_settings.discord_webhook_url = ""

            await alerts.send_error_alert("boom")
            mock_discord.assert_awaited_once()


# ---------------------------------------------------------------------------
# Durable option lifecycle outbox contract
# ---------------------------------------------------------------------------

class TestLifecycleOutbox:

    @pytest.mark.asyncio
    async def test_lifecycle_monitoring_silenced(self):
        assert await alerts.send_option_lifecycle_event({"type": "MONITORING_UNAVAILABLE"}) == "DELIVERED"

    @pytest.mark.asyncio
    async def test_lifecycle_neither_configured(self):
        with patch("alerts._telegram_configured", return_value=False), \
             patch("alerts.settings") as mock_settings:
            mock_settings.discord_webhook_url = ""
            assert await alerts.send_option_lifecycle_event({"type": "T1_HIT"}) == "FAILED"

    @pytest.mark.asyncio
    async def test_lifecycle_fails_when_discord_fails_and_telegram_delivers(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_lifecycle_event", new_callable=AsyncMock) as mock_telegram, \
             patch("alerts.httpx.AsyncClient") as client_cls:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            client = AsyncMock()
            resp = MagicMock()
            resp.raise_for_status = MagicMock(side_effect=httpx.HTTPStatusError("500", request=MagicMock(), response=MagicMock()))
            client.post.return_value = resp
            client_cls.return_value.__aenter__.return_value = client
            mock_telegram.return_value = "DELIVERED"

            result = await alerts.send_option_lifecycle_event({"type": "T1_HIT", "trade": {}, "index_price": 24000.0})
            assert result == "FAILED"
            mock_telegram.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lifecycle_telegram_only_governs(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_lifecycle_event", new_callable=AsyncMock) as mock_telegram:
            mock_settings.discord_webhook_url = ""
            mock_telegram.return_value = "DELIVERED"

            result = await alerts.send_option_lifecycle_event({"type": "SL_HIT", "trade": {}, "index_price": 24000.0})
            assert result == "DELIVERED"
            mock_telegram.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lifecycle_telegram_only_ambiguous(self):
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_lifecycle_event", new_callable=AsyncMock) as mock_telegram:
            mock_settings.discord_webhook_url = ""
            mock_telegram.return_value = "AMBIGUOUS"

            result = await alerts.send_option_lifecycle_event({"type": "SL_HIT", "trade": {}, "index_price": 24000.0})
            assert result == "AMBIGUOUS"

    def test_format_trade_update_none_spot_and_escaped_display_id(self):
        trade = {
            "display_id": "<9433&>",
            "direction": "BEARISH",
            "entry_price": 25896.95,
            "stop_loss": 25896.95,
            "state": "CLOSED",
        }
        text = telegram_alerts.format_telegram_trade_update(
            trade, None, "ATR_SL_HIT", now=datetime(2026, 11, 25, 13, 31, tzinfo=IST)
        )
        assert "#&lt;9433&amp;&gt; TRADE UPDATE" in text
        assert "📍 <b>Spot:</b> <b>unavailable</b>" in text


class TestAdditionalBranches:

    def test_format_signal_non_numeric_stop_loss(self):
        signal = make_signal(stop_loss="24120")
        text = telegram_alerts.format_telegram_signal(signal, 24150.25, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST))
        assert "🛑 <b>SL:</b> <b>24120</b>" in text
        nan_sig = make_signal(stop_loss=float("nan"))
        nan_text = telegram_alerts.format_telegram_signal(nan_sig, 24150.25, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST))
        assert "🛑 <b>SL:</b> <b>unavailable</b>" in nan_text

    def test_format_trade_update_persistence_failure(self):
        trade = {"direction": "BULLISH", "entry_price": 24000.0, "stop_loss": 24000.0, "state": "OPEN"}
        text = telegram_alerts.format_telegram_trade_update(trade, 24000.0, "PERSISTENCE_FAILURE", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert "⚠️" in text
        assert "Database persistence failure" in text

    def test_format_trade_update_omits_time_even_with_event_time(self):
        trade = {"direction": "BULLISH", "entry_price": 24150.25, "stop_loss": 24150.25, "state": "T1_HIT"}
        text = telegram_alerts.format_telegram_trade_update(trade, 24186.10, "T1_HIT", event_time="2026-11-24T05:00:00+00:00")
        assert "Time:" not in text
        assert "24-Nov-2026 10:30:00 IST" not in text
        assert "📍 <b>Spot:</b> <b>24186.10</b>" in text

    def test_format_trade_update_atr_sl_updated(self):
        trade = {
            "direction": "BULLISH",
            "entry_price": 24000.0,
            "stop_loss": 23975.0,
            "state": "OPEN",
            "market_context": {"atr_trailing": {"previous_sl": 24000.0}},
        }
        text = telegram_alerts.format_telegram_trade_update(trade, 23980.0, "ATR_SL_UPDATED", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert "🛑 <b>Previous SL:</b> 24000.00" in text
        assert "5-minute ATR trailing" in text

    def test_format_trade_update_option_premium_trigger(self):
        trade = {
            "direction": "BULLISH",
            "entry_price": 24000.0,
            "stop_loss": 24000.0,
            "state": "T1_HIT",
            "market_context": {
                "option_trailing": {
                    "policy_version": "option_atr_v1",
                    "target_trigger_domain": "OPTION_PREMIUM",
                    "last_option_quote": {"price": 120.5},
                }
            },
        }
        text = telegram_alerts.format_telegram_trade_update(trade, 24000.0, "T1_HIT", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert "Option Premium Quote (₹ 120.50)" in text

    def test_format_trade_update_t2_entry_boundary_and_no_points(self):
        trade = {
            "direction": "BULLISH",
            "entry_price": 24150.25,
            "stop_loss": 24150.25,
            "state": "POST_T1",
            "market_context": {
                "target_milestones": {"t2": {"touched_at": "2026-11-24T05:00:00+00:00", "time_basis": "entry_boundary"}}
            },
        }
        text = telegram_alerts.format_telegram_trade_update(trade, 24220.0, "T2_TOUCHED", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert "(entry boundary; exact touch time unknown)" in text

    def test_format_trade_update_t2_invalid_time(self):
        trade = {
            "direction": "BULLISH",
            "entry_price": 24150.25,
            "stop_loss": 24150.25,
            "state": "POST_T1",
            "market_context": {"target_milestones": {"t2": {"touched_at": "not-a-timestamp"}}},
        }
        text = telegram_alerts.format_telegram_trade_update(trade, 24220.0, "T2_TOUCHED", now=datetime(2026, 11, 24, 10, 22, tzinfo=IST))
        assert "🕒 <b>Time reference:</b> unavailable" in text

    def test_format_trade_update_omits_estimated_option_exit_and_pnl(self):
        trade = {
            "direction": "BULLISH",
            "entry_price": 24150.25,
            "stop_loss": 24150.25,
            "state": "CLOSED",
            "market_context": {
                "option_trailing": {
                    "policy_version": "option_premium_protection_v2",
                    "original_option_entry": 111.05,
                    "phase": "CLOSED",
                    "highest_milestone": 1,
                    "exit": {"reference_exit_price": 101.30, "option_close": 101.30},
                    "accounting": {"option_total_points": 7.3},
                },
                "options_sizing": {"lot_size": 65, "final_lots": 2, "lots": 2, "target_1": 138.0},
            },
        }
        for update_type in ("SL_HIT", "STOPPED_OUT_AT_BE", "ATR_SL_HIT", "OPTION_SL_FLOOR_HIT"):
            text = telegram_alerts.format_telegram_trade_update(
                trade, 24080.10, update_type, now=datetime(2026, 11, 24, 10, 22, tzinfo=IST)
            )
            assert "Estimated Option Exit" not in text
            assert "Option figures are model estimates" not in text
            assert "Estimated Trade PnL" not in text
            assert "Spot break-even does not guarantee option break-even" not in text

    def test_format_trade_update_keeps_active_option_sl_on_ratchet(self):
        trade = {
            "direction": "BULLISH",
            "entry_price": 24150.25,
            "stop_loss": 24150.25,
            "state": "POST_T1",
            "market_context": {
                "option_trailing": {
                    "policy_version": "option_premium_protection_v2",
                    "original_option_entry": 111.05,
                    "locked_option_sl": 120.0,
                },
                "options_sizing": {"lot_size": 65, "target_1": 138.0},
            },
        }
        for update_type in ("ATR_ACTIVE", "ATR_SL_UPDATED", "OPTION_SL_RATCHETED"):
            text = telegram_alerts.format_telegram_trade_update(
                trade, 24180.0, update_type, now=datetime(2026, 11, 24, 10, 22, tzinfo=IST)
            )
            assert "<b>Active Option SL</b>: ₹ 120.00" in text

    @pytest.mark.asyncio
    async def test_send_raw_429_json_error(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            resp = MagicMock()
            resp.status_code = 429
            resp.json.side_effect = ValueError("no json")
            client.post.return_value = resp
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw("tok", "chat", "hello") is False

    @pytest.mark.asyncio
    async def test_send_raw_status_empty_args(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            assert await telegram_alerts.send_telegram_raw_status("", "chat", "hello") == "FAILED"
            client_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_raw_status_generic_exception(self):
        with patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            client = AsyncMock()
            client.post.side_effect = RuntimeError("unexpected")
            client_cls.return_value.__aenter__.return_value = client

            assert await telegram_alerts.send_telegram_raw_status("tok", "chat", "hello") == "AMBIGUOUS"

    @pytest.mark.asyncio
    async def test_send_trade_update_configured(self):
        with patch("telegram_alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_raw", new_callable=AsyncMock) as mock_raw, \
             patch("telegram_alerts.telegram_configured", return_value=True):
            mock_settings.telegram_bot_token = "tok"
            mock_settings.telegram_chat_id = "chat"
            mock_raw.return_value = True

            trade = {"direction": "BULLISH", "entry_price": 24000.0, "stop_loss": 23975.0, "state": "OPEN"}
            assert await telegram_alerts.send_telegram_trade_update(trade, 24000.0, "T1_HIT") is True
            assert "TRADE UPDATE" in mock_raw.call_args.args[2]


class TestConfigGating:

    def test_telegram_configured_false_when_token_empty(self):
        with patch("telegram_alerts.settings") as mock_settings:
            mock_settings.telegram_alerts_enabled = True
            mock_settings.telegram_bot_token = ""
            mock_settings.telegram_chat_id = "chat"
            assert telegram_alerts.telegram_configured() is False

    def test_telegram_configured_false_when_disabled(self):
        with patch("telegram_alerts.settings") as mock_settings:
            mock_settings.telegram_alerts_enabled = False
            mock_settings.telegram_bot_token = "tok"
            mock_settings.telegram_chat_id = "chat"
            assert telegram_alerts.telegram_configured() is False

    def test_telegram_configured_true(self):
        with patch("telegram_alerts.settings") as mock_settings:
            mock_settings.telegram_alerts_enabled = True
            mock_settings.telegram_bot_token = "tok"
            mock_settings.telegram_chat_id = "chat"
            assert telegram_alerts.telegram_configured() is True

    @pytest.mark.asyncio
    async def test_senders_not_configured_return_false(self):
        with patch("telegram_alerts.telegram_configured", return_value=False), \
             patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            trade = {"direction": "BULLISH", "entry_price": 24000.0, "stop_loss": 23975.0, "state": "OPEN"}
            assert await telegram_alerts.send_telegram_trade_update(trade, 24000.0, "T1_HIT") is False
            client_cls.assert_not_called()

    def test_truncate_html_closes_open_tags_and_strips_partial_tokens(self):
        formatted = "<pre>Err &lt;bad&gt; &amp; " + ("x" * 4500) + "</pre>"
        req = telegram_alerts._build_send_request("tok", "chat", formatted)
        assert req is not None
        text = req[1]["text"]
        assert len(text) <= telegram_alerts.MAX_MESSAGE_LENGTH
        assert text.endswith("</pre>" + telegram_alerts.TRUNCATION_TAIL)
        assert text.count("<pre>") == text.count("</pre>")

        assert telegram_alerts._open_html_tags("orphan</b>") == []
        assert telegram_alerts._open_html_tags("<b>orphan</pre>") == ["b"]
        assert telegram_alerts._open_html_tags("<b>hi</b>") == []
        assert telegram_alerts._open_html_tags("<b><i>hi</b>") == ["b", "i"]
        cut_tag = telegram_alerts._truncate_html("<b>hello<br>world</b>", max_len=13, tail="...")
        assert len(cut_tag) <= 13
        assert cut_tag.endswith("...")
        assert not cut_tag.endswith("<...")
        partial_amp = telegram_alerts._truncate_html("hello &amp; world", max_len=12, tail="...")
        assert "&" not in partial_amp

    def test_format_signal_option_policy_omits_time(self):
        naive_ts = datetime(2026, 11, 25, 9, 45, 12)
        sig = make_signal(timestamp=naive_ts)
        sig.market_context = {"option_trailing": {"policy_version": "option_premium_protection_v2"}}
        text = telegram_alerts.format_telegram_signal(sig, 24150.25, now=datetime(2026, 11, 25, 14, 0, tzinfo=IST))
        assert "Time:" not in text
        assert "09:45:12" not in text
        assert "14:00:00" not in text

        aware_ts = datetime(2026, 11, 25, 4, 20, 0, tzinfo=timezone.utc)
        sig_aware = make_signal(timestamp=aware_ts)
        sig_aware.market_context = {"option_trailing": {"policy_version": "option_atr_v1"}}
        text_aware = telegram_alerts.format_telegram_signal(sig_aware, 24150.25, now=datetime(2026, 11, 25, 14, 0, tzinfo=IST))
        assert "Time:" not in text_aware
        assert "09:50:00" not in text_aware
        assert "14:00:00" not in text_aware

    @pytest.mark.asyncio
    async def test_outbox_channel_independence_retries_only_failed_channel(self):
        import json as std_json
        from position_manager import PositionManager

        assert PositionManager._parse_channel_outcomes("timeout") == {}
        assert PositionManager._parse_channel_outcomes("{bad") == {}

        class DetailLedger:
            def __init__(self):
                self.acks = []
                self.rows = []

            def acknowledge_option_lifecycle_alert(self, trade_id, event_id, status, detail=None):
                self.acks.append((status, detail))
                return {"success": True, "claimed": status == "SENDING"}

        pm = object.__new__(PositionManager)
        pm._context_locks = {}
        pm.analytics = DetailLedger()

        trade = {
            "id": "t-indep",
            "direction": "BEARISH",
            "entry_price": 25896.95,
            "stop_loss": 25896.95,
            "state": "CLOSED",
            "market_context": {
                "option_trailing": {
                    "phase": "CLOSED",
                    "alert_events": {
                        "ev-1": {
                            "status": "PENDING",
                            "snapshot": {
                                "update_type": "ATR_SL_HIT",
                                "event_time": "2026-11-25T13:30:57+05:30",
                                "index_price": 25727.4,
                                "trade": {"direction": "BEARISH", "entry_price": 25896.95, "stop_loss": 25896.95, "state": "CLOSED"},
                                "option_trailing": {"phase": "CLOSED"},
                            },
                        }
                    },
                }
            },
        }

        discord_posts = []
        tg_results = ["FAILED", "DELIVERED"]
        tg_calls = []

        async def fake_post(url, json=None, **kwargs):
            discord_posts.append(url)
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            return resp

        async def fake_tg(event):
            tg_calls.append(event.get("update_type"))
            return tg_results.pop(0)

        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_lifecycle_event", side_effect=fake_tg), \
             patch("alerts.httpx.AsyncClient") as client_cls:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            client = AsyncMock()
            client.post = AsyncMock(side_effect=fake_post)
            client_cls.return_value.__aenter__.return_value = client

            await pm._deliver_option_outbox(trade)
            ev = trade["market_context"]["option_trailing"]["alert_events"]["ev-1"]
            assert ev["status"] == "FAILED"
            assert std_json.loads(ev["detail"]) == {"channels": {"discord": "DELIVERED", "telegram": "FAILED"}}
            assert len(discord_posts) == 1
            assert len(tg_calls) == 1

            # Retry must skip already-DELIVERED Discord and retry ONLY Telegram.
            await pm._deliver_option_outbox(trade)
            assert ev["status"] == "DELIVERED"
            assert std_json.loads(ev["detail"]) == {"channels": {"discord": "DELIVERED", "telegram": "DELIVERED"}}
            assert len(discord_posts) == 1
            assert len(tg_calls) == 2

    @pytest.mark.asyncio
    async def test_outbox_channel_independence_skips_telegram_when_discord_retries_and_preserves_ambiguous(self):
        import json as std_json
        from position_manager import PositionManager

        class DetailLedger:
            def acknowledge_option_lifecycle_alert(self, trade_id, event_id, status, detail=None):
                return {"success": True, "claimed": status == "SENDING"}

        pm = object.__new__(PositionManager)
        pm._context_locks = {}
        pm.analytics = DetailLedger()
        trade = {
            "id": "t-indep-2",
            "direction": "BEARISH",
            "entry_price": 25896.95,
            "stop_loss": 25896.95,
            "state": "CLOSED",
            "market_context": {
                "option_trailing": {
                    "phase": "CLOSED",
                    "alert_events": {
                        "ev-2": {
                            "status": "PENDING",
                            "snapshot": {
                                "update_type": "ATR_SL_HIT",
                                "trade": {"direction": "BEARISH", "entry_price": 25896.95, "stop_loss": 25896.95, "state": "CLOSED"},
                                "option_trailing": {"phase": "CLOSED"},
                            },
                        }
                    },
                }
            },
        }

        discord_results = [
            httpx.HTTPStatusError("500", request=MagicMock(), response=MagicMock()),
            httpx.ReadTimeout("timeout"),
        ]
        tg_calls = []

        async def fake_post(url, json=None, **kwargs):
            outcome = discord_results.pop(0)
            resp = MagicMock()
            if isinstance(outcome, Exception) and isinstance(outcome, httpx.ReadTimeout):
                raise outcome
            resp.raise_for_status = MagicMock(side_effect=outcome)
            return resp

        async def fake_tg(event):
            tg_calls.append(1)
            return "DELIVERED"

        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_lifecycle_event", side_effect=fake_tg), \
             patch("alerts.httpx.AsyncClient") as client_cls:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            client = AsyncMock()
            client.post = AsyncMock(side_effect=fake_post)
            client_cls.return_value.__aenter__.return_value = client

            await pm._deliver_option_outbox(trade)
            ev = trade["market_context"]["option_trailing"]["alert_events"]["ev-2"]
            assert ev["status"] == "FAILED"
            assert len(tg_calls) == 1

            # Retry Discord -> AMBIGUOUS; Telegram stays delivered without duplicate send.
            await pm._deliver_option_outbox(trade)
            assert ev["status"] == "AMBIGUOUS"
            assert std_json.loads(ev["detail"]) == {"channels": {"discord": "AMBIGUOUS", "telegram": "DELIVERED"}}
            assert len(tg_calls) == 1

        # Direct call honoring explicit _channel_statuses skips already-AMBIGUOUS leg.
        with patch("alerts._telegram_configured", return_value=True), \
             patch("alerts.settings") as mock_settings, \
             patch("telegram_alerts.send_telegram_lifecycle_event", new=AsyncMock(return_value="DELIVERED")) as mock_tg, \
             patch("alerts.httpx.AsyncClient") as client_cls:
            mock_settings.discord_webhook_url = "http://discord.invalid/hook"
            res = await alerts.send_option_lifecycle_event({
                "type": "SL_HIT",
                "trade": {},
                "_channel_statuses": {"discord": "AMBIGUOUS", "telegram": "FAILED"},
            })
            assert res == "AMBIGUOUS"
            client_cls.assert_not_called()
            mock_tg.assert_awaited_once()


class TestTelegramErrorAlertRouting:
    @pytest.mark.asyncio
    async def test_send_error_alert_does_not_route_to_telegram(self):
        with patch("alerts.settings") as a_settings, \
             patch("telegram_alerts.settings") as t_settings, \
             patch("telegram_alerts.httpx.AsyncClient") as client_cls:
            for s in (a_settings, t_settings):
                s.discord_webhook_url = ""
                s.discord_health_webhook_url = ""
                s.telegram_alerts_enabled = True
                s.telegram_bot_token = "bot-tok"
                s.telegram_chat_id = "-100chat"

            assert telegram_alerts.telegram_configured() is True
            await alerts.send_error_alert("feed stalled")
            client_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_telegram_lifecycle_event_merges_trailing_and_previous_stop(self):
        from copy import deepcopy

        event = {
            "type": "ATR_SL_UPDATED",
            "index_price": 25120.0,
            "previous_stop": 237.3,
            "option_trailing": {
                "policy_version": "option_atr_v1",
                "locked_option_sl": 244.5,
                "contract": {"strike": 25100, "option_type": "CE"},
            },
            "trade": {
                "signal_id": 667,
                "direction": "BULLISH",
                "entry_price": 25050.0,
                "stop_loss": 25000.0,
                "state": "OPEN",
                "market_context": {"option_trailing": {"policy_version": "option_atr_v1", "locked_option_sl": 200.0}},
            },
        }
        snapshot_before = deepcopy(event)
        with patch("telegram_alerts.telegram_configured", return_value=True), \
             patch("telegram_alerts.send_telegram_raw_status", new_callable=AsyncMock, return_value="DELIVERED") as mock_raw:
            res = await telegram_alerts.send_telegram_lifecycle_event(event)
        assert res == "DELIVERED"
        assert event == snapshot_before
        prepared_trade, _, _, _ = alerts._prepare_option_lifecycle_inputs(event)
        assert prepared_trade["market_context"]["option_trailing"]["previous_locked_option_sl"] == 237.3
        sent_text = mock_raw.call_args.args[2]
        assert "244.50" in sent_text
        assert "200.00" not in sent_text

    def test_format_signal_escapes_non_numeric_sl(self):
        sig = make_signal(stop_loss="<bad & sl>", bracket=make_bracket())
        text = telegram_alerts.format_telegram_signal(sig, 24150.0, now=datetime(2026, 11, 24, 10, 15, tzinfo=IST))
        assert "&lt;bad &amp; sl&gt;" in text
        assert "<bad & sl>" not in text

    @pytest.mark.asyncio
    async def test_magicmock_settings_isolated_and_unconfigured_startup_logs(self, capsys):
        with patch("alerts.settings") as mock_s:
            mock_s.discord_webhook_url = ""
            assert alerts._telegram_configured() is False
            await alerts.send_startup_alert(24200.0, 23980.0)
        assert "unconfigured" in capsys.readouterr().out.lower()


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))
