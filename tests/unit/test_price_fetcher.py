import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from fetchers.price_fetcher import PriceFetcher
from models import OHLCVCandle

class TestPriceFetcher(unittest.IsolatedAsyncioTestCase):

    @patch('fetchers.price_fetcher.dhanhq')
    @patch('fetchers.price_fetcher.settings')
    def setUp(self, mock_settings, mock_dhanhq_class):
        mock_settings.dhan_client_id = "client_id"
        mock_settings.dhan_access_token = "access_token"
        mock_settings.security_id = "123"
        mock_settings.exchange_segment = "NSE"
        mock_settings.instrument_type = "INDEX"
        
        self.mock_dhan = MagicMock()
        mock_dhanhq_class.return_value = self.mock_dhan
        
        self.fetcher = PriceFetcher()
        # Stable, completed current-session fixtures, independent of host clock.
        self.clock_patch = patch("fetchers.price_fetcher.datetime", wraps=datetime)
        clock = self.clock_patch.start()
        clock.now.return_value = datetime(2026, 6, 29, 15, 29, tzinfo=ZoneInfo("Asia/Kolkata"))
        self.addCleanup(self.clock_patch.stop)

    def test_reset_vwap(self):
        self.fetcher.cumulative_tp_vol = 100.0
        self.fetcher.cumulative_vol = 50
        self.fetcher.reset_vwap()
        self.assertEqual(self.fetcher.cumulative_tp_vol, 0.0)
        self.assertEqual(self.fetcher.cumulative_vol, 0)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_success_epoch_millis(self, mock_settings):
        now_ts_ms = int(datetime(2026, 6, 29, 15, 28, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp() * 1000)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": {
                "start_Time": [now_ts_ms],
                "open": [24000.0],
                "high": [24050.0],
                "low": [23950.0],
                "close": [24010.0],
                "volume": [100]
            }
        }
        
        candle = await self.fetcher.fetch_latest_candle()
        self.assertIsInstance(candle, OHLCVCandle)
        self.assertEqual(candle.open, 24000.0)
        self.assertEqual(candle.close, 24010.0)
        self.assertEqual(candle.volume, 100)
        self.assertAlmostEqual(candle.vwap, 24003.3333, places=3)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_success_string_timestamp(self, mock_settings):
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": ["2026-06-29 15:28:00"],
                "open": [24000.0],
                "high": [24050.0],
                "low": [23950.0],
                "close": [24010.0],
                "volume": [100]
            }
        }
        candle = await self.fetcher.fetch_latest_candle()
        self.assertEqual(candle.timestamp, datetime(2026, 6, 29, 15, 28, 0))

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_fallback_dateutil_parser(self, mock_settings):
        # Fallback date format (ISO style) for dateutil parser (line 167-169)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": ["2026-06-29T15:28:00+05:30"],
                "open": [24000.0], "high": [24000.0], "low": [24000.0], "close": [24000.0], "volume": [10]
            }
        }
        candle = await self.fetcher.fetch_latest_candle()
        self.assertEqual(candle.timestamp.hour, 15)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_timestamp_error(self, mock_settings):
        # Invalid timestamp string format that causes error (line 170-171)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": ["completely-invalid-date"],
                "open": [24000.0], "high": [24000.0], "low": [24000.0], "close": [24000.0], "volume": [10]
            }
        }
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_latest_candle()

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_zero_volume_vwap(self, mock_settings):
        # Volume is 0 -> vwap = typical_price (line 188)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": ["2026-06-29 15:28:00"],
                "open": [24000.0], "high": [24000.0], "low": [24000.0], "close": [24000.0], "volume": [0]
            }
        }
        self.fetcher.cumulative_vol = 0
        candle = await self.fetcher.fetch_latest_candle()
        self.assertEqual(candle.vwap, 24000.0)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_retries_and_failures(self, mock_settings):
        # 1. Transient API failure retry success
        self.mock_dhan.intraday_minute_data.side_effect = [
            {"status": "failure", "remarks": {"error_message": None}},
            {
                "status": "success",
                "data": {
                    "start_Time": [1782727080],
                    "open": [24000.0], "high": [24000.0], "low": [24000.0], "close": [24000.0], "volume": [10]
                }
            }
        ]
        candle = await self.fetcher.fetch_latest_candle()
        self.assertEqual(candle.open, 24000.0)

        # 2. Complete failure raising exception
        self.mock_dhan.intraday_minute_data.side_effect = Exception("Dhan is down")
        with self.assertRaises(Exception):
            await self.fetcher.fetch_latest_candle()

        # 3. Empty data response raising ValueError
        self.mock_dhan.intraday_minute_data.side_effect = None
        self.mock_dhan.intraday_minute_data.return_value = {"status": "success"}
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_latest_candle()

        # 4. Exception raised on first attempt, then success but NO data (covers line 107)
        self.mock_dhan.intraday_minute_data.side_effect = [
            Exception("First attempt down"),
            {"status": "success"}
        ]
        with self.assertRaises(Exception) as ctx:
            await self.fetcher.fetch_latest_candle()
        self.assertIn("First attempt down", str(ctx.exception))

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_api_errors(self, mock_settings):
        # remarks dict error
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "failure",
            "remarks": {"error_message": "Invalid token authentication"},
            "data": {"errorType": "AuthError"}
        }
        with self.assertRaises(ValueError) as ctx:
            await self.fetcher.fetch_latest_candle()
        self.assertIn("Invalid token authentication", str(ctx.exception))

        # remarks string error (line 121)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "failure",
            "remarks": "API Limit Exceeded",
            "data": {}
        }
        with self.assertRaises(ValueError) as ctx:
            await self.fetcher.fetch_latest_candle()
        self.assertIn("API Limit Exceeded", str(ctx.exception))

        # data errorMessage fallback (line 126)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "failure",
            "remarks": None,
            "data": {"errorMessage": "Resource not found"}
        }
        with self.assertRaises(ValueError) as ctx:
            await self.fetcher.fetch_latest_candle()
        self.assertIn("Resource not found", str(ctx.exception))

        # data string fallback (line 128-129)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "failure",
            "remarks": None,
            "data": "Raw server error string"
        }
        with self.assertRaises(ValueError) as ctx:
            await self.fetcher.fetch_latest_candle()
        self.assertIn("Raw server error string", str(ctx.exception))

        # Unknown empty remarks error (line 132)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "failure",
            "remarks": None,
            "data": None
        }
        with self.assertRaises(ValueError) as ctx:
            await self.fetcher.fetch_latest_candle()
        self.assertIn("Unknown API error (Empty Remarks)", str(ctx.exception))

    async def test_fetch_option_observations_batches_distinct_pinned_contracts(self):
        contracts = [
            {"security_id": "123", "exchange_segment": "NSE_FNO", "expiry_date": "2026-07-01",
             "strike": 24000, "option_type": "CE"},
            {"security_id": "456", "exchange_segment": "NSE_FNO", "expiry_date": "2026-07-01",
             "strike": 24000, "option_type": "PE"},
        ]
        stamp = datetime(2026, 6, 29, 15, 29, tzinfo=ZoneInfo("Asia/Kolkata")).strftime("%d/%m/%Y %H:%M:%S")
        self.mock_dhan.quote_data.return_value = {"status": "success", "data": {"NSE_FNO": {
            "123": {"last_price": 101.5, "last_trade_time": stamp,
                    "top_bid_price": 101.4, "top_ask_price": 101.6},
            "456": {"last_price": 99.5, "last_trade_time": stamp,
                    "top_bid_price": 99.3, "top_ask_price": 99.7},
        }}}
        with patch.object(self.fetcher, "_protective_request",
                          new=AsyncMock(side_effect=lambda request: request())) as protective, \
             patch.object(self.fetcher, "_reference_request",
                          new=AsyncMock(side_effect=AssertionError(
                              "stop quotes must not use the reference lane"))) as reference:
            observations = await self.fetcher.fetch_option_observations(contracts)
        self.assertEqual(len(observations), 2)
        protective.assert_awaited_once()
        reference.assert_not_awaited()
        self.assertEqual(self.mock_dhan.quote_data.call_count, 1)
        self.assertEqual(self.mock_dhan.quote_data.call_args.args[0], {"NSE_FNO": [123, 456]})
        self.assertEqual({item["contract"]["option_type"] for item in observations}, {"CE", "PE"})
        self.assertEqual({item["price"] for item in observations}, {101.5, 99.5})
        self.assertEqual({item["bid"] for item in observations}, {101.4, 99.3})
        self.assertEqual({item["ask"] for item in observations}, {101.6, 99.7})

    async def test_pinned_quote_suppresses_crossed_or_invalid_depth(self):
        contract = {"security_id": "123", "exchange_segment": "NSE_FNO", "expiry_date": "2026-07-01",
                    "strike": 24000, "option_type": "CE"}
        stamp = datetime(2026, 6, 29, 15, 29, tzinfo=ZoneInfo("Asia/Kolkata")).strftime("%d/%m/%Y %H:%M:%S")
        self.mock_dhan.quote_data.return_value = {"status": "success", "data": {"NSE_FNO": {
            "123": {"last_price": 101.5, "last_trade_time": stamp,
                    "top_bid_price": 102, "top_ask_price": 101},
        }}}
        with patch.object(self.fetcher, "_protective_request",
                          new=AsyncMock(side_effect=lambda request: request())):
            observations = await self.fetcher.fetch_option_observations([contract])
        self.assertEqual(observations[0]["ask"], 101.0)
        self.assertIsNone(observations[0]["bid"])

    async def test_expired_pin_does_not_block_quotes_for_other_contracts(self):
        contracts = [
            {"security_id": "123", "exchange_segment": "NSE_FNO", "expiry_date": "2026-06-28",
             "strike": 24000, "option_type": "CE"},
            {"security_id": "456", "exchange_segment": "NSE_FNO", "expiry_date": "2026-07-01",
             "strike": 24000, "option_type": "PE"},
        ]
        stamp = datetime(2026, 6, 29, 15, 29, tzinfo=ZoneInfo("Asia/Kolkata")).strftime("%d/%m/%Y %H:%M:%S")
        self.mock_dhan.quote_data.return_value = {"status": "success", "data": {"NSE_FNO": {
            "456": {"last_price": 99.5, "last_trade_time": stamp},
        }}}
        with patch.object(self.fetcher, "_protective_request",
                          new=AsyncMock(side_effect=lambda request: request())) as protective:
            observations = await self.fetcher.fetch_option_observations(contracts)

        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["contract"]["security_id"], "456")
        self.assertEqual(self.mock_dhan.quote_data.call_args.args[0], {"NSE_FNO": [456]})
        protective.assert_awaited_once()

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_data_type_errors(self, mock_settings):
        # data is not a dict (line 138)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": []
        }
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_latest_candle()

        # empty time array (line 150)
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [],
                "open": [], "high": [], "low": [], "close": [], "volume": []
            }
        }
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_latest_candle()

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_latest_candle_malformed_keys(self, mock_settings):
        self.mock_dhan.intraday_minute_data.return_value = {
            "status": "success",
            "data": {
                "start_Time": [1782727080],
                "open": [24000.0]
            }
        }
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_latest_candle()

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_previous_day_ohlc_success_yesterday(self, mock_settings):
        self.clock_patch.stop()
        yesterday_ts = int((datetime.now() - timedelta(days=1)).timestamp())
        self.mock_dhan.historical_daily_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [yesterday_ts],
                "high": [24102.35],
                "low": [23995.10]
            }
        }
        pdh, pdl = await self.fetcher.fetch_previous_day_ohlc()
        self.assertAlmostEqual(pdh, 24102.35, places=4)
        self.assertAlmostEqual(pdl, 23995.10, places=4)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_previous_day_context_returns_close(self, mock_settings):
        self.clock_patch.stop()
        yesterday_ts = int((datetime.now() - timedelta(days=1)).timestamp())
        self.mock_dhan.historical_daily_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [yesterday_ts],
                "high": [24102.35],
                "low": [23995.10],
                "close": [24050.25],
            }
        }

        pdh, pdl, pdc = await self.fetcher.fetch_previous_day_context()

        self.assertAlmostEqual(pdh, 24102.35, places=4)
        self.assertAlmostEqual(pdl, 23995.10, places=4)
        self.assertAlmostEqual(pdc, 24050.25, places=4)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_previous_day_context_omits_misaligned_close(self, mock_settings):
        self.clock_patch.stop()
        yesterday_ts = int((datetime.now() - timedelta(days=1)).timestamp())
        self.mock_dhan.historical_daily_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [yesterday_ts],
                "high": [24102.35],
                "low": [23995.10],
                "close": [24050.25, 24100.0],
            }
        }

        _, _, pdc = await self.fetcher.fetch_previous_day_context()

        self.assertIsNone(pdc)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_previous_day_ohlc_success_today_fallback(self, mock_settings):
        self.clock_patch.stop()
        today_ts = int(datetime.now().timestamp())
        yesterday_ts = int((datetime.now() - timedelta(days=1)).timestamp())
        self.mock_dhan.historical_daily_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [yesterday_ts, today_ts],
                "high": [24100.0, 24200.0],
                "low": [23900.0, 24150.0]
            }
        }
        pdh, pdl = await self.fetcher.fetch_previous_day_ohlc()
        self.assertAlmostEqual(pdh, 24100.0, places=4)
        self.assertAlmostEqual(pdl, 23900.0, places=4)

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_previous_day_ohlc_insufficient_data(self, mock_settings):
        today_ts = int(datetime.now().timestamp())
        self.mock_dhan.historical_daily_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [today_ts],
                "high": [24200.0],
                "low": [24150.0]
            }
        }
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_previous_day_ohlc()

        # empty historical keys (line 249)
        self.mock_dhan.historical_daily_data.return_value = {
            "status": "success",
            "data": {
                "timestamp": [],
                "high": [],
                "low": []
            }
        }
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_previous_day_ohlc()

    @patch('fetchers.price_fetcher.settings')
    async def test_fetch_previous_day_ohlc_failures_and_retries(self, mock_settings):
        # 1. Retries on exception -> retry success
        self.mock_dhan.historical_daily_data.side_effect = [
            Exception("Dhan temporary historical error"),
            {
                "status": "success",
                "data": {
                    "timestamp": [1719500000],
                    "high": [24000.0],
                    "low": [23900.0]
                }
            }
        ]
        pdh, pdl = await self.fetcher.fetch_previous_day_ohlc()
        self.assertAlmostEqual(pdh, 24000.0, places=4)

        # 2. Retries on failure status (status != success) -> success (covers lines 231-232)
        self.mock_dhan.historical_daily_data.side_effect = [
            {"status": "failure"},
            {
                "status": "success",
                "data": {
                    "timestamp": [1719500000],
                    "high": [24000.0],
                    "low": [23900.0]
                }
            }
        ]
        pdh, pdl = await self.fetcher.fetch_previous_day_ohlc()
        self.assertAlmostEqual(pdh, 24000.0, places=4)

        # 3. Permanent historical failure raising ValueError (covers lines 240-241)
        self.mock_dhan.historical_daily_data.side_effect = None
        self.mock_dhan.historical_daily_data.return_value = None
        with self.assertRaises(ValueError):
            await self.fetcher.fetch_previous_day_ohlc()

        # 4. Permanent exception raising
        self.mock_dhan.historical_daily_data.side_effect = Exception("Permanent failure")
        with self.assertRaises(Exception):
            await self.fetcher.fetch_previous_day_ohlc()

    @patch('dhanhq.DhanContext')
    @patch('fetchers.price_fetcher.settings')
    def test_import_dhan_context_fallback(self, mock_settings, mock_dhan_context):
        # Trigger ImportError inside constructor by setting instantiation side_effect to ImportError
        mock_dhan_context.side_effect = ImportError()
        with patch('fetchers.price_fetcher.dhanhq') as mock_dhanhq:
            PriceFetcher()
            mock_dhanhq.assert_called_once()

    @patch('fetchers.price_fetcher.settings')
    def test_fetch_spot_range_retries_once_on_transient_failure(self, mock_settings):
        mock_settings.security_id = "13"
        mock_settings.exchange_segment = "IDX_I"
        mock_settings.instrument_type = "INDEX"
        self.mock_dhan.intraday_minute_data.side_effect = [
            {"status": "failure", "remarks": {"error_message": "429"}},
            {
                "status": "success",
                "data": {
                    "start_Time": ["2026-11-27T11:17:00+05:30"],
                    "open": [25730.0],
                    "high": [25735.0],
                    "low": [25720.0],
                    "close": [25725.0],
                    "volume": [100],
                },
            },
        ]
        with patch.object(self.fetcher, "_throttled_range_request", side_effect=lambda fn: fn()):
            rows = self.fetcher.fetch_spot_range(
                "2026-11-27T11:17:00+05:30",
                "2026-11-27T11:47:00+05:30",
            )
        self.assertEqual(self.mock_dhan.intraday_minute_data.call_count, 2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["close"], 25725.0)

    @patch('fetchers.price_fetcher.settings')
    def test_fetch_spot_range_retries_on_exception_and_degrades_after_exhaustion(self, mock_settings):
        mock_settings.security_id = "13"
        mock_settings.exchange_segment = "IDX_I"
        mock_settings.instrument_type = "INDEX"
        self.mock_dhan.intraday_minute_data.side_effect = [
            RuntimeError("read timeout"),
            {
                "status": "success",
                "data": {
                    "start_Time": ["2026-11-27T11:17:00+05:30"],
                    "open": [25730.0],
                    "high": [25735.0],
                    "low": [25720.0],
                    "close": [25725.0],
                    "volume": [100],
                },
            },
        ]
        with patch.object(self.fetcher, "_throttled_range_request", side_effect=lambda fn: fn()):
            rows = self.fetcher.fetch_spot_range(
                "2026-11-27T11:17:00+05:30",
                "2026-11-27T11:47:00+05:30",
            )
        self.assertEqual(self.mock_dhan.intraday_minute_data.call_count, 2)
        self.assertEqual(len(rows), 1)

        # Exhausted retries log warning and return [] (force=True bypasses 60s cache from previous call).
        self.mock_dhan.intraday_minute_data.reset_mock()
        self.mock_dhan.intraday_minute_data.side_effect = [RuntimeError("429"), {"status": "failure", "remarks": "rate limited"}]
        with patch.object(self.fetcher, "_throttled_range_request", side_effect=lambda fn: fn()), \
             self.assertLogs("fetchers.price_fetcher", level="WARNING") as logs:
            exhausted = self.fetcher.fetch_spot_range(
                "2026-11-27T11:17:00+05:30",
                "2026-11-27T11:47:00+05:30",
                force=True,
            )
        self.assertEqual(self.mock_dhan.intraday_minute_data.call_count, 2)
        self.assertEqual(exhausted, [])
        self.assertTrue(any("Spot range candle fetch failed" in msg for msg in logs.output))


if __name__ == '__main__':
    unittest.main()
