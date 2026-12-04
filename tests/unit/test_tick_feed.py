"""
Tests for TASK-173 audit P2 item 18: TickFeed, a thin wrapper around dhanhq's
WebSocket MarketFeed exposing the latest NIFTY spot LTP for tick-driven exit
checks between the 60s REST poll cycles. Best-effort by design: any
connect/parse failure is caught so the caller can fall back to REST-only
polling instead of crashing the main loop.
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fetchers.tick_feed import TickFeed


class TestTickFeedTickHandling(unittest.TestCase):

    def setUp(self):
        self.feed = TickFeed()

    def test_get_latest_price_none_before_any_tick(self):
        self.assertIsNone(self.feed.get_latest_price())

    def test_is_active_false_before_start(self):
        self.assertFalse(self.feed.is_active)

    def test_on_ticks_updates_latest_price(self):
        self.feed._on_ticks(MagicMock(), {"type": "Ticker Data", "LTP": "24010.50"})
        self.assertEqual(self.feed.get_latest_price(), 24010.50)

    def test_on_ticks_ignores_missing_ltp(self):
        self.feed._on_ticks(MagicMock(), {"type": "Ticker Data"})
        self.assertIsNone(self.feed.get_latest_price())

    def test_on_ticks_ignores_non_numeric_ltp(self):
        self.feed._on_ticks(MagicMock(), {"LTP": "not-a-number"})
        self.assertIsNone(self.feed.get_latest_price())

    def test_on_ticks_ignores_non_dict_payload(self):
        self.feed._on_ticks(MagicMock(), "garbage")
        self.assertIsNone(self.feed.get_latest_price())

    def test_on_ticks_latest_wins(self):
        self.feed._on_ticks(MagicMock(), {"LTP": "24000.00"})
        self.feed._on_ticks(MagicMock(), {"LTP": "24005.25"})
        self.assertEqual(self.feed.get_latest_price(), 24005.25)

    def test_on_error_logs_without_raising(self):
        self.feed._on_error(MagicMock(), Exception("ws dropped"))


class TestTickFeedLifecycle(unittest.TestCase):

    def setUp(self):
        self.feed = TickFeed()

    @patch('fetchers.tick_feed.settings')
    @patch('fetchers.tick_feed.MarketFeed')
    @patch('fetchers.tick_feed.DhanContext')
    def test_start_success(self, mock_context_cls, mock_feed_cls, mock_settings):
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_feed_instance = MagicMock()
        mock_feed_cls.return_value = mock_feed_instance

        result = self.feed.start()

        self.assertTrue(result)
        self.assertTrue(self.feed.is_active)
        mock_feed_instance.start.assert_called_once()

    @patch('fetchers.tick_feed.settings')
    @patch('fetchers.tick_feed.MarketFeed')
    @patch('fetchers.tick_feed.DhanContext')
    def test_start_failure_is_caught_and_returns_false(self, mock_context_cls, mock_feed_cls, mock_settings):
        mock_context_cls.side_effect = Exception("bad creds")

        result = self.feed.start()

        self.assertFalse(result)
        self.assertFalse(self.feed.is_active)

    def test_stop_is_safe_when_never_started(self):
        self.feed.stop()  # must not raise
        self.assertFalse(self.feed.is_active)

    @patch('fetchers.tick_feed.settings')
    @patch('fetchers.tick_feed.MarketFeed')
    @patch('fetchers.tick_feed.DhanContext')
    def test_stop_closes_connection_and_clears_feed(self, mock_context_cls, mock_feed_cls, mock_settings):
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_feed_instance = MagicMock()
        mock_feed_cls.return_value = mock_feed_instance
        self.feed.start()

        self.feed.stop()

        mock_feed_instance.close_connection.assert_called_once()
        self.assertFalse(self.feed.is_active)

    @patch('fetchers.tick_feed.settings')
    @patch('fetchers.tick_feed.MarketFeed')
    @patch('fetchers.tick_feed.DhanContext')
    def test_stop_swallows_close_connection_errors(self, mock_context_cls, mock_feed_cls, mock_settings):
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_feed_instance = MagicMock()
        mock_feed_instance.close_connection.side_effect = Exception("already closed")
        mock_feed_cls.return_value = mock_feed_instance
        self.feed.start()

        self.feed.stop()  # must not raise

        self.assertFalse(self.feed.is_active)

    @patch('fetchers.tick_feed.settings')
    @patch('fetchers.tick_feed.MarketFeed')
    @patch('fetchers.tick_feed.DhanContext')
    def test_subscribes_to_configured_security_id_in_ticker_mode(self, mock_context_cls, mock_feed_cls, mock_settings):
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_feed_cls.Ticker = 15
        mock_feed_cls.IDX = 0
        mock_feed_instance = MagicMock()
        mock_feed_cls.return_value = mock_feed_instance

        self.feed.start()

        _, kwargs = mock_feed_cls.call_args
        instruments = mock_feed_cls.call_args.args[1] if len(mock_feed_cls.call_args.args) > 1 else kwargs.get("instruments")
        self.assertIn((0, "13", 15), instruments)


class TestTickFeedReferenceHistory(unittest.TestCase):

    def setUp(self):
        self.feed = TickFeed()

    def test_dhan_ticks_preserve_arrival_order_but_do_not_certify_minute_completeness(self):
        minute = datetime(2026, 10, 23, 9, 32, tzinfo=timezone.utc)
        clock = [minute, minute + timedelta(seconds=2), minute + timedelta(seconds=3),
                 minute + timedelta(minutes=1), minute + timedelta(minutes=1, seconds=1)]
        with patch.object(self.feed, "_now_utc", side_effect=clock):
            for ltt, price in (("09:31:59", 100), ("09:32:01", 101),
                               ("09:32:01", 102), ("09:32:59", 103),
                               ("09:33:00", 104)):
                self.feed._on_ticks(MagicMock(), {"LTP": price, "LTT": ltt})

        observations, complete = self.feed.get_complete_minute_observations(
            minute.isoformat(), now=minute + timedelta(minutes=1, seconds=1))
        self.assertFalse(complete)
        self.assertEqual(observations, [])
        ticks = self.feed.get_observations_since()
        self.assertEqual([row["price"] for row in ticks], [100, 101, 102, 103, 104])
        self.assertEqual(ticks[1]["exchange_at"], ticks[2]["exchange_at"])

    def test_tick_sequence_is_delivered_once_and_dhan_never_certifies_minute_history(self):
        minute = datetime(2026, 10, 23, 9, 32, tzinfo=timezone.utc)
        clock = [minute, minute + timedelta(seconds=2), minute + timedelta(seconds=31),
                 minute + timedelta(minutes=1, seconds=2)]
        with patch.object(self.feed, "_now_utc", side_effect=clock):
            for ltt in ("09:31:59", "09:32:01", "09:32:30"):
                self.feed._on_ticks(MagicMock(), {"LTP": 100, "LTT": ltt})
            first = self.feed.get_observations_since()
            second = self.feed.get_observations_since()
            self.feed._on_error(MagicMock(), RuntimeError("feed gap"))
            self.feed._on_ticks(MagicMock(), {"LTP": 100, "LTT": "09:33:00"})

        self.assertEqual(len(first), 3)
        self.assertEqual(second, [])
        _, complete = self.feed.get_complete_minute_observations(
            minute.isoformat(), now=minute + timedelta(minutes=1, seconds=1))
        self.assertFalse(complete)

    def test_future_ltt_is_rejected_and_buffered_tick_uses_receipt_time(self):
        received_at = datetime(2026, 11, 2, 4, 56, tzinfo=timezone.utc)
        with patch.object(self.feed, "_now_utc", return_value=received_at):
            self.feed._on_ticks(MagicMock(), {"LTP": 23326.55, "LTT": "10:26:05"})

        [tick] = self.feed.get_observations_since()
        self.assertEqual(tick["received_at"], received_at)
        self.assertIsNone(tick["exchange_at"])
        self.assertEqual(tick["source"], "dhan_websocket_receipt")

    def test_has_fresh_ticks_checks_active_and_age(self):
        t0 = datetime(2026, 11, 27, 6, 18, 0, tzinfo=timezone.utc)
        self.assertFalse(self.feed.has_fresh_ticks(15.0))
        self.feed._feed = MagicMock()
        self.assertFalse(self.feed.has_fresh_ticks(15.0))

        with patch.object(self.feed, "_now_utc", return_value=t0):
            self.feed._on_ticks(MagicMock(), {"LTP": 25716.95})
            self.assertTrue(self.feed.has_fresh_ticks(15.0))

        with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(seconds=10)):
            self.assertTrue(self.feed.has_fresh_ticks(15.0))
            self.assertFalse(self.feed.has_fresh_ticks(True))
            self.assertFalse(self.feed.has_fresh_ticks(-1.0))
            self.assertFalse(self.feed.has_fresh_ticks(float("nan")))

        with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(seconds=16)):
            self.assertFalse(self.feed.has_fresh_ticks(15.0))


class TestTickFeedOptionWebSocket(unittest.TestCase):

    def setUp(self):
        self.feed = TickFeed()
        self.contract = {
            "security_id": "47838",
            "exchange_segment": "NSE_FNO",
            "expiry": "2026-12-01",
            "strike": 25750,
            "option_type": "PE",
        }

    @patch("fetchers.tick_feed.settings")
    @patch("fetchers.tick_feed.MarketFeed")
    @patch("fetchers.tick_feed.DhanContext")
    def test_sync_option_subscriptions_add_noop_remove_and_start_reseed(
        self, mock_context_cls, mock_feed_cls, mock_settings
    ):
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_feed_cls.Ticker = 15
        mock_feed_cls.IDX = 0
        mock_feed_cls.NSE_FNO = 2
        mock_feed_instance = MagicMock()
        mock_feed_cls.return_value = mock_feed_instance

        self.feed.start()
        self.feed.sync_option_subscriptions({"47838": self.contract})
        mock_feed_instance.subscribe_symbols.assert_called_once_with([(2, "47838", 15)])

        # Idempotent call should not re-subscribe.
        mock_feed_instance.subscribe_symbols.reset_mock()
        self.feed.sync_option_subscriptions({"47838": self.contract})
        mock_feed_instance.subscribe_symbols.assert_not_called()

        # Removing active contract unsubscribes it.
        self.feed.sync_option_subscriptions({})
        mock_feed_instance.unsubscribe_symbols.assert_called_once_with([(2, "47838", 15)])

        # Pre-synced contracts before start() are included in initial instruments.
        feed2 = TickFeed()
        feed2.sync_option_subscriptions({"47838": self.contract})
        feed2.start()
        instruments = mock_feed_cls.call_args.args[1]
        self.assertIn((0, "13", 15), instruments)
        self.assertIn((2, "47838", 15), instruments)

    @patch("fetchers.tick_feed.settings")
    @patch("fetchers.tick_feed.MarketFeed")
    @patch("fetchers.tick_feed.DhanContext")
    def test_sync_option_subscriptions_swallows_broker_socket_errors(
        self, mock_context_cls, mock_feed_cls, mock_settings
    ):
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_feed_cls.Ticker = 15
        mock_feed_cls.IDX = 0
        mock_feed_cls.NSE_FNO = 2
        mock_feed_instance = MagicMock()
        mock_feed_instance.subscribe_symbols.side_effect = RuntimeError("ws busy")
        mock_feed_instance.unsubscribe_symbols.side_effect = RuntimeError("ws closed")
        mock_feed_cls.return_value = mock_feed_instance

        self.feed.start()
        self.feed.sync_option_subscriptions({"47838": self.contract})
        self.feed.sync_option_subscriptions({})

    @patch("fetchers.tick_feed.settings")
    def test_demux_isolates_option_ticks_from_spot_and_drops_unknown_fno(self, mock_settings):
        mock_settings.security_id = "13"
        t0 = datetime(2026, 11, 27, 6, 8, 0, tzinfo=timezone.utc)
        self.feed._feed = MagicMock()
        self.feed.sync_option_subscriptions({"47838": self.contract})

        with patch.object(self.feed, "_now_utc", side_effect=[
            t0,
            t0 + timedelta(milliseconds=200),
            t0 + timedelta(milliseconds=400),
            t0 + timedelta(milliseconds=600),
            t0 + timedelta(milliseconds=700),
        ]):
            # Spot tick with explicit security_id & segment=0
            self.feed._on_ticks(MagicMock(), {"exchange_segment": 0, "security_id": 13, "LTP": "25715.00", "LTT": "06:08:00"})
            # Subscribed option wick below BE (182.85) then bounce (185.10)
            self.feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "182.85", "LTT": "06:08:00"})
            self.feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "185.10", "LTT": "06:08:00"})
            # Unsubscribed stray FNO tick must be ignored
            self.feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 99999, "LTP": "99.00", "LTT": "06:08:00"})
            # Freshness check time
            self.assertTrue(self.feed.has_fresh_option_ticks("47838", 5.0))

        self.assertEqual(self.feed.get_latest_price(), 25715.00)
        spot_obs = self.feed.get_observations_since()
        self.assertEqual([o["price"] for o in spot_obs], [25715.00])

        with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(seconds=1)):
            opt_obs = self.feed.get_option_observations_since({"47838": self.contract})
            self.assertEqual([o["price"] for o in opt_obs], [182.85, 185.10])
            self.assertEqual(opt_obs[0]["source"], "dhan_last_trade")
            self.assertEqual(opt_obs[0]["contract"]["security_id"], "47838")
            self.assertEqual(opt_obs[0]["observed_at"], t0.isoformat())
            # Second drain returns empty (single-delivery cursor)
            self.assertEqual(self.feed.get_option_observations_since({"47838": self.contract}), [])

    def test_has_fresh_option_ticks_validation_and_expiry(self):
        t0 = datetime(2026, 11, 27, 6, 8, 0, tzinfo=timezone.utc)
        self.feed._feed = MagicMock()
        self.feed.sync_option_subscriptions({"47838": self.contract})
        with patch.object(self.feed, "_now_utc", return_value=t0):
            self.feed._on_ticks(MagicMock(), {"exchange_segment": "NSE_FNO", "security_id": "47838", "LTP": "184.0"})
        with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(seconds=3)):
            self.assertTrue(self.feed.has_fresh_option_ticks("47838", 5.0))
            self.assertFalse(self.feed.has_fresh_option_ticks("47838", True))
            self.assertFalse(self.feed.has_fresh_option_ticks("47838", -1.0))
            self.assertFalse(self.feed.has_fresh_option_ticks("47838", float("nan")))
            self.assertFalse(self.feed.has_fresh_option_ticks("99999", 5.0))
        with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(seconds=6)):
            self.assertFalse(self.feed.has_fresh_option_ticks("47838", 5.0))
        # Explicit as_of overrides wall clock deterministically.
        self.assertTrue(self.feed.has_fresh_option_ticks("47838", 5.0, as_of=t0 + timedelta(seconds=2)))

    def test_ws_clock_skew_clamps_and_stale_ltt_triggers_rest_fallback(self):
        t0 = datetime(2026, 11, 27, 6, 8, 10, tzinfo=timezone.utc)
        self.feed._feed = MagicMock()
        self.feed.sync_option_subscriptions({"47838": self.contract})

        with patch.object(self.feed, "_now_utc", side_effect=[t0, t0 + timedelta(milliseconds=100)]):
            # Exchange timestamp 0.5s ahead of local receipt -> clamped to received_at (source_lag == 0)
            self.feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "183.50", "LTT": (t0 + timedelta(milliseconds=500)).isoformat()})
            # Stale LTT (> 5s older than received_at) -> skipped by drain & not marked fresh
            self.feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "182.00", "LTT": (t0 - timedelta(seconds=8)).isoformat()})

        quotes = self.feed.get_option_observations_since({"47838": self.contract}, as_of=t0 + timedelta(seconds=1))
        self.assertEqual([q["price"] for q in quotes], [183.50])
        self.assertEqual(quotes[0]["observed_at"], quotes[0]["received_at"])
        # Because latest tick was stale LTT, latest valid was 183.50 at t0 (still valid within 5s of t0+1s),
        # while a contract with ONLY a stale LTT tick must return False for has_fresh_option_ticks.
        feed2 = TickFeed()
        feed2._feed = MagicMock()
        feed2.sync_option_subscriptions({"47838": self.contract})
        with patch.object(feed2, "_now_utc", return_value=t0):
            feed2._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "182.00", "LTT": (t0 - timedelta(seconds=8)).isoformat()})
        self.assertEqual(feed2.get_option_observations_since({"47838": self.contract}, as_of=t0 + timedelta(seconds=1)), [])
        self.assertFalse(feed2.has_fresh_option_ticks("47838", 5.0, as_of=t0 + timedelta(seconds=1)))

    def test_get_option_observations_since_does_not_drop_future_or_race_ticks(self):
        t0 = datetime(2026, 11, 27, 6, 8, 10, tzinfo=timezone.utc)
        self.feed._feed = MagicMock()
        self.feed.sync_option_subscriptions({"47838": self.contract})

        with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(milliseconds=100)):
            self.feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "182.75"})

        # Early as_of skips without advancing read cursor past future-stamped tick.
        self.assertEqual(self.feed.get_option_observations_since({"47838": self.contract}, as_of=t0), [])
        # Once clock catches up, the same tick is delivered cleanly.
        late = self.feed.get_option_observations_since({"47838": self.contract}, as_of=t0 + timedelta(milliseconds=200))
        self.assertEqual([q["price"] for q in late], [182.75])

        # With as_of=None (production path), now is captured under lock after _on_ticks.
        self.feed._on_ticks(MagicMock(), {"exchange_segment": 2, "security_id": 47838, "LTP": "183.10"})
        live = self.feed.get_option_observations_since({"47838": self.contract})
        self.assertEqual([q["price"] for q in live], [183.10])

    @patch("fetchers.tick_feed.settings")
    @patch("fetchers.tick_feed.MarketFeed")
    @patch("fetchers.tick_feed.DhanContext")
    def test_sync_option_subscriptions_retries_after_transient_subscribe_error(
        self, mock_context_cls, mock_feed_cls, mock_settings
    ):
        mock_settings.dhan_client_id = "cid"
        mock_settings.dhan_access_token = "tok"
        mock_settings.security_id = "13"
        mock_feed_cls.Ticker = 15
        mock_feed_cls.IDX = 0
        mock_feed_cls.NSE_FNO = 2
        mock_feed_instance = MagicMock()
        mock_feed_instance.subscribe_symbols.side_effect = [RuntimeError("ws busy"), None]
        mock_feed_cls.return_value = mock_feed_instance

        self.feed.start()
        self.feed.sync_option_subscriptions({"47838": self.contract})
        # Second poll must retry subscribe_symbols because the first failed.
        self.feed.sync_option_subscriptions({"47838": self.contract})
        self.assertEqual(mock_feed_instance.subscribe_symbols.call_count, 2)

    def test_get_observations_since_drains_unread_from_tail(self):
        t0 = datetime(2026, 12, 4, 8, 20, 0, tzinfo=timezone.utc)
        for i in range(100):
            with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(seconds=i)):
                self.feed._on_ticks(MagicMock(), {"LTP": f"{25700 + i:.2f}"})
        first = self.feed.get_observations_since()
        self.assertEqual(len(first), 100)
        self.assertEqual(first[0]["price"], 25700.0)
        self.assertEqual(first[-1]["price"], 25799.0)

        self.assertEqual(self.feed.get_observations_since(), [])

        for i in range(100, 103):
            with patch.object(self.feed, "_now_utc", return_value=t0 + timedelta(seconds=i)):
                self.feed._on_ticks(MagicMock(), {"LTP": f"{25700 + i:.2f}"})
        second = self.feed.get_observations_since()
        self.assertEqual([item["price"] for item in second], [25800.0, 25801.0, 25802.0])


if __name__ == "__main__":
    unittest.main()
