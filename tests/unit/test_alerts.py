import unittest
from unittest.mock import patch, AsyncMock, MagicMock
from datetime import datetime, timezone, timedelta
import httpx
from models import AresSignal, SetupType, Direction, OIWallBias
from alerts import format_signal, send_discord, send_startup_alert, send_error_alert, send_trade_update, send_watchlist_alert

class TestAlerts(unittest.IsolatedAsyncioTestCase):

    @patch('alerts.datetime')
    def test_format_signal_without_sizing(self, mock_datetime):
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        fixed_dt = datetime(2026, 6, 16, 12, 30, 45, tzinfo=ist_tz)
        mock_datetime.now.return_value = fixed_dt

        signal = AresSignal(
            setup_type=SetupType.FAILED_BREAKOUT,
            direction=Direction.BULLISH,
            trigger_price=23000.0,
            entry_zone=(22950.0, 23050.0),
            stop_loss=22900.0,
            target_1=23100.0,
            target_2=23200.0,
            confidence="HIGH",
            reasons=["Reason 1"],
            timestamp=fixed_dt,
            strike_to_trade=23000,
            option_type="CE",
            display_id="1234"
        )
        
        msg = format_signal(signal, spot=23005.0)
        self.assertIn("🕒 Time  : 16-Jun-2026 12:30:45 IST", msg)
        self.assertIn("📍 Spot  : 23005.00", msg)
        self.assertIn("✅ Entry : **22950.00 - 23050.00**", msg)
        self.assertIn("🛑 SL    : **22900.00 **(Spot Ref)", msg)
        self.assertIn("🎯 Target: **T1=23100.00 | T2=23200.00**", msg)
        self.assertIn("⚡ Trade : **23000 CE**", msg)
        self.assertIn("⭐ Confidence : HIGH", msg)
        self.assertNotIn("Option Sizing Calculator", msg)

    @patch('alerts.datetime')
    def test_format_signal_with_sizing(self, mock_datetime):
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        fixed_dt = datetime(2026, 6, 16, 12, 30, 45, tzinfo=ist_tz)
        mock_datetime.now.return_value = fixed_dt

        signal = AresSignal(
            setup_type=SetupType.OI_WALL_REJECTION,
            direction=Direction.BEARISH,
            trigger_price=24000.0,
            entry_zone=(23990.0, 24010.0),
            stop_loss=24025.0,
            target_1=23950.0,
            target_2=23900.0,
            confidence="MEDIUM",
            reasons=["Reason 1"],
            timestamp=fixed_dt,
            strike_to_trade=24000,
            option_type="PE",
            display_id="5678"
        )
        # Sizing params
        signal.suggested_lots = 2
        signal.option_premium = 85.0
        signal.option_delta = -0.48
        signal.option_sl = 65.0
        signal.option_target = 110.0
        signal.risk_pct = 1.5
        
        msg = format_signal(signal, spot=24001.0)
        self.assertIn("📐 Option Sizing Calculator (Risk: 1.5%) -", msg)
        self.assertIn("🔢 Lots   : **2** (Nifty Lot Size: 65)", msg)
        self.assertIn("✅ Entry : **₹ 85.00** (Delta: -0.4800)", msg)
        self.assertIn("🛑 SL  : **₹ 65.00**", msg)
        self.assertIn("🎯 Target : **₹ 110.00**", msg)

    @patch('alerts.settings')
    async def test_send_discord_no_webhook(self, mock_settings):
        mock_settings.discord_webhook_url = ""
        # Should return early
        with patch('httpx.AsyncClient') as mock_client:
            self.assertFalse(await send_discord(MagicMock(), 23000.0))
            mock_client.assert_not_called()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_discord_success(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_class.return_value.__aenter__.return_value = mock_client

        signal = AresSignal(
            setup_type=SetupType.FAILED_BREAKOUT,
            direction=Direction.BULLISH,
            trigger_price=23000.0,
            entry_zone=(22950.0, 23050.0),
            stop_loss=22900.0,
            target_1=23100.0,
            target_2=23200.0,
            confidence="HIGH",
            reasons=["Reason 1"],
            timestamp=datetime.now(),
            strike_to_trade=23000,
            option_type="CE"
        )

        self.assertTrue(await send_discord(signal, 23000.0))
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_discord_exception_safety(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_client.post.side_effect = httpx.HTTPStatusError("Error", request=MagicMock(), response=MagicMock())
        mock_client_class.return_value.__aenter__.return_value = mock_client

        signal = AresSignal(
            setup_type=SetupType.FAILED_BREAKOUT,
            direction=Direction.BULLISH,
            trigger_price=23000.0,
            entry_zone=(22950.0, 23050.0),
            stop_loss=22900.0,
            target_1=23100.0,
            target_2=23200.0,
            confidence="HIGH",
            reasons=["Reason 1"],
            timestamp=datetime.now(),
            strike_to_trade=23000,
            option_type="CE"
        )

        # Exception should be caught and not raised
        self.assertFalse(await send_discord(signal, 23000.0))
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_startup_alert_exception_safety(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_client.post.side_effect = Exception("Network down")
        mock_client_class.return_value.__aenter__.return_value = mock_client

        await send_startup_alert(pdh=24000.0, pdl=23900.0, ml_active=False)
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_startup_alert_success(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_class.return_value.__aenter__.return_value = mock_client

        await send_startup_alert(pdh=24000.0, pdl=23900.0, ml_active=True)
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    async def test_send_error_alert_no_webhook(self, mock_settings):
        mock_settings.discord_health_webhook_url = ""
        mock_settings.discord_webhook_url = ""
        with patch('httpx.AsyncClient') as mock_client:
            await send_error_alert("Database error")
            mock_client.assert_not_called()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_error_alert_success(self, mock_client_class, mock_settings):
        # Uses standard webhook fallback
        mock_settings.discord_health_webhook_url = ""
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_class.return_value.__aenter__.return_value = mock_client

        await send_error_alert("Database error")
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_error_alert_exception_safety(self, mock_client_class, mock_settings):
        mock_settings.discord_health_webhook_url = "http://mock-health"
        mock_client = AsyncMock()
        mock_client.post.side_effect = Exception("Webhook post fail")
        mock_client_class.return_value.__aenter__.return_value = mock_client

        await send_error_alert("Database error")
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    async def test_send_trade_update_no_webhook(self, mock_settings):
        mock_settings.discord_webhook_url = ""
        with patch('httpx.AsyncClient') as mock_client:
            await send_trade_update({}, 23000.0, "T1_HIT")
            mock_client.assert_not_called()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_trade_update_variations(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_class.return_value.__aenter__.return_value = mock_client

        # Bearish, T2 Hit
        trade_bearish = {
            "signal_id": "123",
            "display_id": "4321",
            "setup_type": "OI_WALL_REJECTION",
            "direction": "BEARISH",
            "entry_price": 24000.0,
            "stop_loss": 24025.0,
            "state": "T1_HIT"
        }
        await send_trade_update(trade_bearish, spot=23900.0, update_type="T2_HIT")
        mock_client.post.assert_called_once()
        payload = mock_client.post.call_args.kwargs["json"]
        self.assertIn("#4321 TRADE UPDATE", payload["embeds"][0]["title"])
        self.assertNotIn("#123 TRADE UPDATE", payload["embeds"][0]["title"])

        # Bearish, T1 Hit
        mock_client.reset_mock()
        await send_trade_update(trade_bearish, spot=23950.0, update_type="T1_HIT")
        mock_client.post.assert_called_once()

        # SL Hit (trailing stop at entry)
        mock_client.reset_mock()
        trade_trailing_sl = {
            "signal_id": "123",
            "setup_type": "OI_WALL_REJECTION",
            "direction": "BULLISH",
            "entry_price": 24000.0,
            "stop_loss": 24000.0,
            "state": "T1_HIT"
        }
        await send_trade_update(trade_trailing_sl, spot=24000.0, update_type="SL_HIT")
        mock_client.post.assert_called_once()

        # Regular SL Hit
        mock_client.reset_mock()
        trade_regular_sl = {
            "signal_id": "123",
            "setup_type": "OI_WALL_REJECTION",
            "direction": "BULLISH",
            "entry_price": 24000.0,
            "stop_loss": 23975.0,
            "state": "OPEN"
        }
        await send_trade_update(trade_regular_sl, spot=23975.0, update_type="SL_HIT")
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_trade_update_exception_safety(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_client.post.side_effect = Exception("Webhook post fail")
        mock_client_class.return_value.__aenter__.return_value = mock_client

        trade = {
            "direction": "BULLISH",
            "entry_price": 24000.0,
            "stop_loss": 23975.0,
            "state": "OPEN",
            "setup_type": "FAILED_BREAKOUT"
        }
        await send_trade_update(trade, spot=23975.0, update_type="SL_HIT")
        mock_client.post.assert_called_once()

    @patch('alerts.settings')
    async def test_send_watchlist_alert_gated(self, mock_settings):
        # When disabled, should not make any HTTP call
        mock_settings.oi_wall_enable_watchlist_alert = False
        mock_settings.discord_webhook_url = "http://mock-webhook"
        bias = OIWallBias(
            wall_key="CE:24100",
            wall_strike=24100.0,
            wall_option_type="CE",
            direction=Direction.BEARISH,
            trade_option_type="PE",
            wall_oi=5000000,
            wall_oi_change_pct=10.0,
            relative_percentile=90.0,
            first_seen=datetime.now(),
            last_seen=datetime.now(),
            persistence_snapshots=3,
            persistence_duration_seconds=120.0,
            state="RETEST_READY",
            initial_interaction_timestamp=datetime.now(),
            initial_interaction_price=24080.0,
            favourable_excursion_pts=25.0,
            reasons=(),
        )
        with patch('httpx.AsyncClient') as mock_client:
            self.assertFalse(await send_watchlist_alert(bias, spot=24075.0))
            mock_client.assert_not_called()

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_watchlist_alert_success(self, mock_client_class, mock_settings):
        mock_settings.oi_wall_enable_watchlist_alert = True
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_settings.oi_watch_jev_enabled = True
        mock_settings.oi_watch_jev_minimum_move_points = 25.0
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_class.return_value.__aenter__.return_value = mock_client

        bias = OIWallBias(
            wall_key="CE:24100",
            wall_strike=24100.0,
            wall_option_type="CE",
            direction=Direction.BEARISH,
            trade_option_type="PE",
            wall_oi=5000000,
            wall_oi_change_pct=10.0,
            relative_percentile=90.0,
            first_seen=datetime.now(),
            last_seen=datetime.now(),
            persistence_snapshots=3,
            persistence_duration_seconds=120.0,
            state="RETEST_READY",
            initial_interaction_timestamp=datetime.now(),
            initial_interaction_price=24080.0,
            favourable_excursion_pts=25.0,
            reasons=(),
        )
        self.assertTrue(await send_watchlist_alert(bias, spot=24075.0))
        mock_client.post.assert_called_once()
        mock_response.raise_for_status.assert_called_once()
        payload = mock_client.post.call_args.kwargs["json"]
        embed = payload["embeds"][0]
        self.assertIn("SETUP WATCH: OI_WALL_RETEST_READY", embed["title"])
        self.assertIn("BUY PE", embed["title"])
        field_names = [f["name"] for f in embed["fields"]]
        self.assertIn("🛡️ Wall Barrier", field_names)
        self.assertIn("⏱️ Persistence", field_names)
        self.assertIn("💡 Trader Guidance", field_names)
        wall_field = next(f["value"] for f in embed["fields"] if f["name"] == "🛡️ Wall Barrier")
        self.assertIn("CE 24100", wall_field)
        self.assertIn("resistance", wall_field)
        self.assertIn("trade side **PE**", wall_field)
        self.assertEqual(field_names.count("🧠 JEV Prediction"), 1)
        self.assertIn("24050.00: unavailable", embed["fields"][-1]["value"])

        mock_client.post.side_effect = Exception("Webhook unavailable")
        self.assertFalse(await send_watchlist_alert(bias, spot=24075.0))

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_send_discord_with_oi_wall_context(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_class.return_value.__aenter__.return_value = mock_client

        signal = AresSignal(
            setup_type=SetupType.OI_WALL_REJECTION,
            direction=Direction.BEARISH,
            trigger_price=24075.0,
            entry_zone=(24070.0, 24080.0),
            stop_loss=24091.0,  # 9 pts from 24100 wall
            target_1=24040.0,
            target_2=24000.0,
            confidence="HIGH",
            reasons=["Wall defended"],
            timestamp=datetime.now(),
            strike_to_trade=24050,
            option_type="PE",
            display_id="7301",
            oi_wall_context={
                "wall_key": "CE:24100",
                "wall_strike": 24100.0,
                "wall_option_type": "CE",
                "wall_oi": 5000000,
                "wall_oi_change_pct": 12.5,
                "persistence_snapshots": 3,
                "entry_status": "QUALIFIED",
                "initial_interaction_timestamp": "2026-09-28T03:47:00+00:00",
                "favourable_excursion_pts": 27.45,
                "retest_timestamp": "2026-09-28T03:49:00+00:00",
            }
        )
        await send_discord(signal, spot=24075.0)
        mock_client.post.assert_called_once()
        payload = mock_client.post.call_args.kwargs["json"]
        embed = payload["embeds"][0]
        field_dict = {f["name"]: f["value"] for f in embed["fields"]}
        self.assertIn("🛡️ Wall Context", field_dict)
        self.assertIn("24100 CE", field_dict["🛡️ Wall Context"])
        self.assertIn("50.0L contracts", field_dict["🛡️ Wall Context"])
        self.assertIn("3/3 snapshots persistent", field_dict["🛡️ Wall Context"])
        self.assertIn("9.0 pts from wall 24100", field_dict["🛑 SL"])
        self.assertIn("28-Sep-2026 09:19 IST", field_dict["🔁 Retest Confirmation"])
        self.assertIn("24075.00", field_dict["🔁 Retest Confirmation"])
        self.assertIn("24100 CE", field_dict["🔁 Retest Confirmation"])
        self.assertIn("28-Sep-2026 09:17 IST", field_dict["🔁 Retest Confirmation"])
        self.assertIn("27.45 pts", field_dict["🔁 Retest Confirmation"])

    @patch('alerts.settings')
    @patch('httpx.AsyncClient')
    async def test_september_28_pe_retest_is_explicit_in_final_alert(self, mock_client_class, mock_settings):
        mock_settings.discord_webhook_url = "http://mock-webhook"
        mock_client = AsyncMock()
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_class.return_value.__aenter__.return_value = mock_client

        signal = AresSignal(
            setup_type=SetupType.OI_WALL_REJECTION,
            direction=Direction.BULLISH,
            trigger_price=22954.10,
            entry_zone=(22949.10, 22959.10),
            stop_loss=22938.10,
            target_1=22979.10,
            target_2=23000.00,
            confidence="MEDIUM",
            reasons=["Directional secondary re-test candle closed on defended side"],
            timestamp=datetime(2026, 9, 28, 9, 19),
            strike_to_trade=22950,
            option_type="CE",
            display_id="4539",
            oi_wall_context={
                "wall_strike": 22950,
                "wall_option_type": "PE",
                "wall_oi": 6299085,
                "wall_oi_change_pct": 9.943955345797786,
                "persistence_snapshots": 4,
                "entry_status": "CONSUMED",
                "initial_interaction_timestamp": "2026-09-28T03:47:00+00:00",
                "favourable_excursion_pts": 27.45,
                "retest_timestamp": "2026-09-28T03:49:00+00:00",
            },
        )
        await send_discord(signal, spot=22954.10)

        fields = {
            field["name"]: field["value"]
            for field in mock_client.post.call_args.kwargs["json"]["embeds"][0]["fields"]
        }
        self.assertIn("22950 PE", fields["🛡️ Wall Context"])
        retest = fields["🔁 Retest Confirmation"]
        self.assertIn("28-Sep-2026 09:19 IST", retest)
        self.assertIn("22954.10", retest)
        self.assertIn("28-Sep-2026 09:17 IST", retest)
        self.assertIn("27.45 pts", retest)


if __name__ == '__main__':
    unittest.main()
