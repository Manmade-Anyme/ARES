import asyncio
import logging
import threading
import time as monotonic_time
from datetime import datetime, time, timedelta, timezone
from datetime import datetime as _real_datetime
from math import isfinite
from typing import Optional, Tuple

from dhanhq import dhanhq

from fetchers import format_dhan_api_error, get_dhan_executor, is_auth_dhan_response, note_dhan_request
from models import OHLCVCandle
from config import settings
from oi_watch_context import IST, build_watch_candles, parse_candle_timestamp

logger = logging.getLogger(__name__)


def _positive_quote_price(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return price if isfinite(price) and price > 0 else None


class ReferencePriceDeferred(RuntimeError):
    """Lower-priority evidence can be retried without delaying protection."""


class PriceFetcher:
    """
    PriceFetcher is responsible for fetching 1-minute intraday candles
    for the NIFTY 50 index using the DhanHQ API.
    
    It rebuilds session VWAP from completed provider bars on each response.
    """

    def __init__(self):
        """
        Initialize the Dhan API client using settings from config.
        Set cumulative VWAP accumulators to 0.
        """
        try:
            from dhanhq import DhanContext
            context = DhanContext(settings.dhan_client_id, settings.dhan_access_token)
            self.dhan = dhanhq(context)
        except ImportError:
            self.dhan = dhanhq(
                settings.dhan_client_id,
                settings.dhan_access_token
            )
        self.cumulative_tp_vol: float = 0.0
        self.cumulative_vol: int = 0
        self.watch_candles: list = []
        self._session_date = None
        self._last_emitted_timestamp = None

    def reset_vwap(self) -> None:
        """
        Reset both cumulative typical-price-volume and volume accumulators to 0.
        This must be called at the start of every trading session (e.g., at 09:15 IST)
        so that the VWAP calculation is fresh for the day.
        """
        self.cumulative_tp_vol = 0.0
        self.cumulative_vol = 0
        self._session_date = None
        self._last_emitted_timestamp = None

    def acknowledge_candle(self, candle: OHLCVCandle) -> None:
        """Consume a validated completed source bar once, without regressing state."""
        if not isinstance(candle, OHLCVCandle) or not isinstance(candle.timestamp, _real_datetime):
            return
        timestamp = candle.timestamp
        if timestamp.tzinfo is not None:
            timestamp = timestamp.astimezone(IST).replace(tzinfo=None)
        if (timestamp.date() != self._session_date
                or not time(9, 15) <= timestamp.time() < time(15, 40)):
            return
        if not any(row["complete"] and _real_datetime.fromisoformat(row["timestamp"]).replace(tzinfo=None) == timestamp
                   for row in self.watch_candles):
            return
        if self._last_emitted_timestamp is None or timestamp > self._last_emitted_timestamp:
            self._last_emitted_timestamp = timestamp

    async def fetch_latest_spot(self) -> float:
        """Fetch a fresh independent REST LTP; never substitute a candle price."""
        securities = {settings.exchange_segment: [int(settings.security_id)]}
        try:
            response = await self._protective_request(lambda: self.dhan.ticker_data(securities))
        except Exception as exc:
            raise ValueError("Dhan REST LTP request failed.") from exc
        if not isinstance(response, dict) or response.get("status") != "success":
            raise ValueError("Dhan REST LTP request returned a failed response.")
        data = response.get("data")
        if isinstance(data, dict) and "data" in data:
            if data.get("status", "success") != "success":
                raise ValueError("Dhan REST LTP payload returned a failed response.")
            data = data["data"]
        try:
            value = data[settings.exchange_segment][str(settings.security_id)]["last_price"]
            if isinstance(value, bool):
                raise ValueError("Boolean REST LTP is invalid.")
            spot = float(value)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Dhan REST LTP response has no valid quote for the requested instrument.") from exc
        if not isfinite(spot) or spot <= 0:
            raise ValueError("Dhan REST LTP must be finite and positive.")
        return spot

    async def fetch_latest_candle(self, auto_ack: bool = True) -> Optional[OHLCVCandle]:
        """
        Return the latest newly completed current-session candle, or None.

        VWAP uses all unique completed bars returned for the session, including
        history before startup. Provider revisions replace previous values;
        duplicate polls never advance the signal engine. Malformed API responses
        retain the existing ValueError contract.

        When auto_ack=True (default), immediately advances the emitted timestamp
        watermark. When auto_ack=False, timestamp advancement is deferred until
        acknowledge_candle is explicitly invoked by the consumer.
        """
        today = datetime.now(IST).strftime("%Y-%m-%d")
        
        max_retries = 3
        last_exception = None
        response = None
        
        for attempt in range(max_retries):
            try:
                response = await self._protective_request(
                    lambda: self.dhan.intraday_minute_data(
                        settings.security_id,
                        settings.exchange_segment,
                        settings.instrument_type,
                        today,
                        today
                    )
                )
                
                if response and response.get("status") == "success":
                    break
                if is_auth_dhan_response(response):
                    break

                # If we get a failure with no error message (transient Dhan backend issue)
                remarks = response.get("remarks") if response else None
                if isinstance(remarks, dict) and all(v is None for v in remarks.values()):
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                
                # If it's a real error with a message, we don't necessarily want to retry 
                # (e.g. invalid token), but for "Unknown" we should.
                if response and response.get("status") == "failure":
                    if attempt < max_retries - 1:
                        await asyncio.sleep(1.0 * (attempt + 1))
                        continue
                        
            except Exception as e:
                last_exception = e
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise e

        if not response or "data" not in response:
            if last_exception:
                raise last_exception
            raise ValueError("Empty or missing 'data' in Dhan API response for intraday_minute_data.")
            
        has_error_type = isinstance(response.get("data"), dict) and "errorType" in response.get("data")
        if response.get("status") == "failure" or has_error_type:
            raise ValueError(
                format_dhan_api_error(
                    response,
                    empty_fallback_prefix="Unknown API error (Empty Remarks)",
                )
            )
            
        data = response.get("data")
        if not data or not isinstance(data, dict):
            raise ValueError(f"No intraday data returned or data is not a dictionary. Raw data: {data}")
        
        # Determine the time key used by Dhan (can be "start_Time" or "timestamp" depending on segment)
        time_key = "start_Time" if "start_Time" in data else "timestamp"

        # Verify all necessary keys are present
        required_keys = [time_key, "open", "high", "low", "close", "volume"]
        if not all(key in data for key in required_keys):
            raise ValueError(f"Malformed response: missing required keys from Dhan API. Found keys: {list(data.keys())}")
            
        # Ensure we have at least one data point
        if not data.get(time_key):
            raise ValueError("No intraday candle data points returned by Dhan API.")
            
        if any(not isinstance(data[key], (list, tuple)) for key in required_keys):
            raise ValueError("Malformed response: intraday candle arrays must be lists or tuples.")
        count = len(data[time_key])
        if any(len(data[key]) != count for key in required_keys):
            raise ValueError("Malformed response: intraday candle arrays must have equal lengths.")

        # Use a single response sample time for both trading and watch evidence.
        # The normalizer handles UTC epochs, exchange-local strings and revisions.
        sampled_at = datetime.now(timezone.utc)
        session_date = sampled_at.astimezone(IST).date()
        # Validate all completed source rows before mutating session/dedup state.
        watch_candles = build_watch_candles(data, sampled_at, strict_completed=True)
        if self._session_date != session_date:
            self.reset_vwap()
            self._session_date = session_date
        self.watch_candles = watch_candles
        completed = [row for row in self.watch_candles if row["complete"]]
        if not completed:
            return None

        latest = completed[-1]
        timestamp = datetime.fromisoformat(latest["timestamp"]).replace(tzinfo=None)
        self.cumulative_tp_vol = sum(
            (row["high"] + row["low"] + row["close"]) / 3.0 * row["volume"]
            for row in completed
        )
        self.cumulative_vol = sum(int(row["volume"]) for row in completed)
        if self._last_emitted_timestamp is not None and timestamp <= self._last_emitted_timestamp:
            return None
        typical_price = (latest["high"] + latest["low"] + latest["close"]) / 3.0
        vwap = self.cumulative_tp_vol / self.cumulative_vol if self.cumulative_vol else typical_price
        candle = OHLCVCandle(
            timestamp=timestamp, open=latest["open"], high=latest["high"],
            low=latest["low"], close=latest["close"], volume=int(latest["volume"]), vwap=vwap,
        )
        if auto_ack:
            self.acknowledge_candle(candle)
        return candle

    def get_missed_candles_before(
        self,
        latest_candle: OHLCVCandle,
        after_timestamp: Optional[_real_datetime],
    ) -> list[OHLCVCandle]:
        """Return completed session bars strictly between `after_timestamp` and `latest_candle`."""
        if after_timestamp is None or not isinstance(latest_candle, OHLCVCandle):
            return []
        after_ts = (
            after_timestamp.astimezone(IST).replace(tzinfo=None)
            if after_timestamp.tzinfo is not None
            else after_timestamp
        )
        latest_ts = (
            latest_candle.timestamp.astimezone(IST).replace(tzinfo=None)
            if latest_candle.timestamp.tzinfo is not None
            else latest_candle.timestamp
        )
        if latest_ts <= after_ts:
            return []

        missed: list[OHLCVCandle] = []
        cum_tp_vol = 0.0
        cum_vol = 0
        for row in self.watch_candles:
            if not isinstance(row, dict) or not row.get("complete"):
                continue
            try:
                bar_ts = _real_datetime.fromisoformat(str(row["timestamp"])).replace(tzinfo=None)
            except (TypeError, ValueError):
                continue
            if bar_ts.date() != latest_ts.date():
                continue
            vol = int(row["volume"])
            typical = (float(row["high"]) + float(row["low"]) + float(row["close"])) / 3.0
            cum_tp_vol += typical * vol
            cum_vol += vol
            if after_ts < bar_ts < latest_ts:
                vwap = cum_tp_vol / cum_vol if cum_vol else typical
                missed.append(
                    OHLCVCandle(
                        timestamp=bar_ts,
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=vol,
                        vwap=vwap,
                    )
                )
        return missed

    async def fetch_option_candles(self, contract: dict, *, observed_at=None):
        """Fetch native completed 5m history for the exact pinned NSE option.

        History includes prior sessions for continuous Wilder warmup. Fetches
        reload source history each poll; an empty/failed response is retried
        so a missing bar is backfilled before the indicator can advance.
        """
        from options_candles import contiguous_option_candles, expected_completed_option_bar_end, load_option_candles

        now = observed_at or datetime.now(IST)
        now = now.replace(tzinfo=IST) if now.tzinfo is None else now.astimezone(IST)
        security_id = str(contract.get("security_id") or "").strip()
        exchange = contract.get("exchange_segment") or contract.get("exchange")
        expiry = contract.get("expiry_date") or contract.get("expiry")
        if (not security_id.isdigit() or exchange != "NSE_FNO" or not expiry
                or contract.get("option_type") not in ("CE", "PE")
                or not contract.get("strike")):
            raise ValueError("Option history requires a complete pinned NSE_FNO contract")
        # Include enough calendar days to cross weekends and exchange holidays.
        from_date = contract.get("history_from") or (now.date() - timedelta(days=10)).isoformat()
        datetime.strptime(from_date, "%Y-%m-%d")
        to_date = now.date().isoformat()
        expected_end = expected_completed_option_bar_end(now)
        cache_key = (security_id, exchange, str(expiry), contract["strike"], contract["option_type"], from_date, expected_end)
        cache = getattr(self, "_option_candle_cache", {})
        if cache_key in cache:
            return cache[cache_key]
        response = await self._protective_request(lambda: self.dhan.intraday_minute_data(
            security_id, exchange, "OPTIDX", from_date, to_date, interval=5,
        ))
        if not isinstance(response, dict) or response.get("status") != "success":
            raise ValueError("Pinned option history request failed")
        data = response.get("data")
        if not isinstance(data, dict):
            raise ValueError("Pinned option history response is malformed")
        time_key = "start_Time" if "start_Time" in data else "timestamp"
        keys = (time_key, "open", "high", "low", "close", "volume")
        if any(not isinstance(data.get(key), (list, tuple)) for key in keys):
            raise ValueError("Pinned option history arrays are missing")
        count = len(data[time_key])
        if any(len(data[key]) != count for key in keys):
            raise ValueError("Pinned option history arrays have unequal lengths")
        rows = [{"timestamp": data[time_key][i], "security_id": security_id,
                 **{key: data[key][i] for key in keys[1:]}} for i in range(count)]
        # The response has no per-row identity: bind it to this exact request,
        # never to a strike lookup or the nearest expiry from an option chain.
        bars = load_option_candles(rows, expected_security_id=security_id, observed_at=now)
        # Cache only healthy, current histories. Prior-session illiquid gaps must not
        # prevent caching once the active session opens at 09:15 and stays contiguous
        # with the immediately preceding session (when present) through expected_end.
        session_bars = ([bar for bar in bars if bar.start_time.date() == expected_end.date()]
                        if expected_end is not None else [])
        prior_bars = ([bar for bar in bars if bar.start_time.date() < expected_end.date()]
                      if expected_end is not None else [])
        prev_session_bars = ([bar for bar in prior_bars if bar.start_time.date() == prior_bars[-1].start_time.date()]
                             if prior_bars else [])
        recent_bars = prev_session_bars + session_bars
        if (session_bars and session_bars[0].start_time.time() == time(9, 15)
                and len(contiguous_option_candles(recent_bars)) == len(recent_bars)
                and bars[-1].end_time >= expected_end):
            # Bound retention to the latest request per pinned contract.
            cache = {key: value for key, value in cache.items() if key[0] != security_id}
            cache[cache_key] = bars
            self._option_candle_cache = cache
        return bars

    def _range_cache_get(self, key):
        cache = getattr(self, "_range_cache", {})
        entry = cache.get(key)
        if entry is not None and monotonic_time.monotonic() - entry[0] < 60:
            return entry[1]
        return None

    def _range_cache_set(self, key, rows):
        cache = getattr(self, "_range_cache", {})
        cache[key] = (monotonic_time.monotonic(), rows)
        self._range_cache = cache

    def _throttled_range_request(self, request):
        """Respect Dhan's ~1 req/s limit, shared with the protective poller.

        Candle range fetches run in executor threads while the main loop's
        ``_protective_request`` fires from the event loop. Both bump Dhan's
        rate counter, so serialize range fetches against each other AND against
        the last protective request to avoid HTTP 429 on market-protection calls.
        """
        lock = getattr(self, "_range_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._range_lock = lock
        with lock:
            now = monotonic_time.monotonic()
            last = max(
                getattr(self, "_range_last_request", float("-inf")),
                getattr(self, "_protective_last_request", float("-inf")),
            )
            wait = last + 1.05 - now
            if wait > 0:
                monotonic_time.sleep(wait)
            try:
                return request()
            finally:
                now = monotonic_time.monotonic()
                self._range_last_request = now
                # Count range fetches as provider activity too, so a lower-priority
                # reference request (or the next range fetch) respects the 1.05s
                # spacing instead of firing immediately after this completes.
                self._protective_last_request = now
                note_dhan_request(now)

    def fetch_spot_range(self, start, end, force=False):
        """1m index bars over [start, end] for the underlying (e.g. NIFTY 50).

        Sync and executor-thread only. Best-effort: any failure returns ``[]``
        so candle persistence can never block lifecycle writes.
        shortcut: Dhan intraday only serves ~5 trading days of history.
        """
        from trade_candles import parse_ohlc_rows

        try:
            start_at = parse_candle_timestamp(start).astimezone(IST)
            end_at = parse_candle_timestamp(end).astimezone(IST)
        except (TypeError, ValueError, OverflowError, OSError):
            return []
        from_date = start_at.date().isoformat()
        to_date = end_at.date().isoformat()
        key = ("spot", from_date, to_date)
        if not force:
            cached = self._range_cache_get(key)
            if cached is not None:
                return cached
        last_error = None
        for _attempt in range(2):
            try:
                response = self._throttled_range_request(
                    lambda: self.dhan.intraday_minute_data(
                        settings.security_id, settings.exchange_segment,
                        settings.instrument_type, from_date, to_date, interval=1,
                    )
                )
            except Exception as exc:
                last_error = exc
                continue
            if isinstance(response, dict) and response.get("status") == "success":
                rows = parse_ohlc_rows(response.get("data"))
                self._range_cache_set(key, rows)
                return rows
            last_error = response.get("remarks") if isinstance(response, dict) else response
        logger.warning("Spot range candle fetch failed for %s..%s: %s", from_date, to_date, last_error)
        return []

    def fetch_option_range(self, contract, start, end, force=False):
        """1m bars for a pinned NSE_FNO option over [start, end].

        Sync and executor-thread only. Best-effort: any failure returns ``[]``.
        shortcut: Dhan intraday only serves ~5 trading days of history.
        """
        from trade_candles import parse_ohlc_rows

        if not isinstance(contract, dict):
            return []
        security_id = str(contract.get("security_id") or "").strip()
        exchange = contract.get("exchange_segment") or contract.get("exchange")
        expiry = contract.get("expiry_date") or contract.get("expiry")
        strike = contract.get("strike")
        option_type = contract.get("option_type")
        if (not security_id.isdigit() or exchange != "NSE_FNO" or not expiry
                or option_type not in ("CE", "PE") or strike is None):
            return []
        try:
            start_at = parse_candle_timestamp(start).astimezone(IST)
            end_at = parse_candle_timestamp(end).astimezone(IST)
        except (TypeError, ValueError, OverflowError, OSError):
            return []
        from_date = start_at.date().isoformat()
        to_date = end_at.date().isoformat()
        key = ("option", security_id, from_date, to_date)
        if not force:
            cached = self._range_cache_get(key)
            if cached is not None:
                return cached
        try:
            response = self._throttled_range_request(
                lambda: self.dhan.intraday_minute_data(
                    security_id, exchange, "OPTIDX", from_date, to_date, interval=1,
                )
            )
        except Exception:
            return []
        if not isinstance(response, dict) or response.get("status") != "success":
            return []
        rows = parse_ohlc_rows(response.get("data"))
        self._range_cache_set(key, rows)
        return rows

    @staticmethod
    def _reference_contract(contract, event_at):
        """Validate every part of the original suggested-contract pin."""
        from oi_watch_context import parse_candle_timestamp

        if not isinstance(contract, dict):
            raise ValueError("Reference price requires a pinned option contract")
        security_id = str(contract.get("security_id") or "").strip()
        exchange = contract.get("exchange_segment") or contract.get("exchange")
        expiry = contract.get("expiry_date") or contract.get("expiry")
        strike = contract.get("strike")
        try:
            expiry_date = datetime.strptime(str(expiry), "%Y-%m-%d").date()
            event = parse_candle_timestamp(event_at)
            valid_strike = not isinstance(strike, bool) and isfinite(float(strike)) and float(strike) > 0
        except (TypeError, ValueError, OverflowError, OSError):
            raise ValueError("Reference price requires a complete option pin") from None
        if (not security_id.isdigit() or int(security_id) <= 0 or exchange != "NSE_FNO"
                or contract.get("option_type") not in ("CE", "PE") or not valid_strike
                or event.date() > expiry_date):
            raise ValueError("Reference price requires a complete option pin")
        return security_id, exchange, event

    async def _protective_request(self, request):
        """Never wait for background requests; reserve a recovery cooldown."""
        self._protective_active = getattr(self, "_protective_active", 0) + 1
        start_mono = monotonic_time.monotonic()
        self._protective_last_request = start_mono
        note_dhan_request(start_mono)
        try:
            future = asyncio.get_running_loop().run_in_executor(get_dhan_executor(), request)
        except BaseException:
            self._protective_active -= 1
            raise
        def complete(_future):
            self._protective_active -= 1
            done_mono = monotonic_time.monotonic()
            self._protective_last_request = done_mono
            note_dhan_request(done_mono)
        future.add_done_callback(complete)
        # Cancellation must not mark an executor request complete prematurely.
        return await asyncio.shield(future)

    async def _reference_request(self, request):
        """Defer lower-priority evidence while protection uses the provider."""
        if not hasattr(self, "_reference_request_lock"):
            self._reference_request_lock = asyncio.Lock()
        async with self._reference_request_lock:
            now = monotonic_time.monotonic()
            if (getattr(self, "_protective_active", 0)
                    or now < getattr(self, "_protective_last_request", float("-inf")) + 1.05
                    or now < getattr(self, "_reference_next_request", 0.0)):
                raise ReferencePriceDeferred("Market protection has priority over reference evidence")
            self._reference_next_request = now + 1.05
            return await asyncio.get_running_loop().run_in_executor(get_dhan_executor(), request)

    async def fetch_option_minutes(self, contract: dict, event_at, *, observed_at=None):
        """Fetch completed 1m closes for the original contract and event date.

        Each provider row is bound to the exact requested security ID. Dhan
        does not return strike/expiry metadata in this endpoint, so the pin
        itself must already have been resolved from the security master.
        """
        from execution.reference_prices import normalize_option_minutes
        from oi_watch_context import parse_candle_timestamp

        security_id, exchange, event = self._reference_contract(contract, event_at)
        actual_now = parse_candle_timestamp(datetime.now(timezone.utc))
        now = min(parse_candle_timestamp(observed_at), actual_now) if observed_at is not None else actual_now
        if event > now:
            return []
        date = event.date().isoformat()
        request_started = []

        def request():
            request_started.append(datetime.now(timezone.utc))
            return self.dhan.intraday_minute_data(
                security_id, exchange, "OPTIDX", date, date, interval=1,
            )

        response = await self._reference_request(request)
        if not isinstance(response, dict) or response.get("status") != "success":
            raise ValueError("Pinned option minute history request failed")
        # The provider may return a still-forming last bar after crossing the
        # minute boundary; response receipt cannot certify it was sampled closed.
        sampled = parse_candle_timestamp(request_started[0])
        return normalize_option_minutes(response.get("data"), event.date(), sampled)

    async def fetch_spot_minutes(self, event_at, *, observed_at=None):
        """Recover completed 1m index bars for an ATR exit's session date."""
        from execution.reference_prices import normalize_option_minutes
        from oi_watch_context import parse_candle_timestamp

        event = parse_candle_timestamp(event_at)
        actual_now = parse_candle_timestamp(datetime.now(timezone.utc))
        cutoff = min(parse_candle_timestamp(observed_at), actual_now) if observed_at is not None else actual_now
        if event > cutoff:
            return []
        date = event.date().isoformat()
        request_started = []

        def request():
            request_started.append(datetime.now(timezone.utc))
            return self.dhan.intraday_minute_data(
                settings.security_id, settings.exchange_segment, settings.instrument_type,
                date, date, interval=1,
            )

        response = await self._reference_request(request)
        if not isinstance(response, dict) or response.get("status") != "success":
            raise ValueError("Spot minute history request failed")
        # Match option history: use the conservative request-start cutoff so
        # response delay cannot age a partial candle into completed evidence.
        sampled = parse_candle_timestamp(request_started[0])
        return normalize_option_minutes(response.get("data"), event.date(), sampled)

    async def fetch_option_observation(self, contract: dict):
        """Fetch a pinned LTP only when Dhan supplies a recent trade time."""
        from oi_watch_context import parse_candle_timestamp

        requested = parse_candle_timestamp(datetime.now(timezone.utc))
        security_id, exchange, _ = self._reference_contract(contract, requested)
        response = await self._reference_request(lambda: self.dhan.quote_data({exchange: [int(security_id)]}))
        received = parse_candle_timestamp(datetime.now(timezone.utc))
        if not isinstance(response, dict) or response.get("status") != "success":
            raise ValueError("Pinned option quote request failed")
        data = response.get("data")
        if isinstance(data, dict) and "data" in data:
            if data.get("status", "success") != "success":
                raise ValueError("Pinned option quote payload failed")
            data = data["data"]
        try:
            quote = data[exchange][security_id]
            value = quote["last_price"]
            if isinstance(value, bool):
                raise ValueError
            price = float(value)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("Pinned option quote is missing or invalid") from None
        if not isfinite(price) or price <= 0:
            raise ValueError("Pinned option quote is missing or invalid")
        trade_time = quote.get("last_trade_time")
        try:
            if isinstance(trade_time, str) and "/" in trade_time:
                at = datetime.strptime(trade_time, "%d/%m/%Y %H:%M:%S").replace(tzinfo=IST)
            else:
                at = parse_candle_timestamp(trade_time)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
        if not 0 <= (received - at).total_seconds() <= 5:
            return None
        bid = _positive_quote_price(quote.get("top_bid_price"))
        ask = _positive_quote_price(quote.get("top_ask_price"))
        if bid is not None and ask is not None and bid > ask:
            bid = None
        return {"price": price, "bid": bid, "ask": ask, "observed_at": at.isoformat(),
                "received_at": received.isoformat(), "source": "dhan_last_trade"}

    async def fetch_option_observations(self, contracts):
        """Fetch one timestamped quote per distinct pinned NSE_FNO security ID."""
        from oi_watch_context import parse_candle_timestamp

        requested = parse_candle_timestamp(datetime.now(timezone.utc))
        pins = {}
        for contract in contracts or []:
            try:
                security_id, exchange, _ = self._reference_contract(contract, requested)
            except ValueError:
                # One expired or malformed restored pin must not suppress fresh
                # protective quotes for every other active option trade.
                continue
            pins[security_id] = (exchange, dict(contract))
        if not pins:
            return []
        exchanges = {}
        for security_id, (exchange, _) in pins.items():
            exchanges.setdefault(exchange, []).append(int(security_id))
        # This snapshot drives the active premium stop, so it shares the
        # non-deferrable protection lane with option history and index polling.
        # Reference-accounting reads remain on _reference_request.
        response = await self._protective_request(lambda: self.dhan.quote_data(exchanges))
        received = parse_candle_timestamp(datetime.now(timezone.utc))
        if not isinstance(response, dict) or response.get("status") != "success":
            raise ValueError("Pinned option quote request failed")
        data = response.get("data")
        if isinstance(data, dict) and "data" in data:
            if data.get("status", "success") != "success":
                raise ValueError("Pinned option quote payload failed")
            data = data["data"]
        observations = []
        for security_id, (exchange, contract) in pins.items():
            try:
                quote = data[exchange][security_id]
                value = quote["last_price"]
                if isinstance(value, bool):
                    continue
                price = float(value)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not isfinite(price) or price <= 0:
                continue
            trade_time = quote.get("last_trade_time")
            try:
                if isinstance(trade_time, str) and "/" in trade_time:
                    at = datetime.strptime(trade_time, "%d/%m/%Y %H:%M:%S").replace(tzinfo=IST)
                else:
                    at = parse_candle_timestamp(trade_time)
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            if not 0 <= (received - at).total_seconds() <= 5:
                continue
            bid = _positive_quote_price(quote.get("top_bid_price"))
            ask = _positive_quote_price(quote.get("top_ask_price"))
            if bid is not None and ask is not None and bid > ask:
                bid = None
            observations.append({
                "contract": {
                    "security_id": security_id, "exchange_segment": exchange,
                    "expiry": contract.get("expiry") or contract.get("expiry_date"),
                    "strike": int(contract["strike"]),
                    "option_type": str(contract["option_type"]).upper(),
                },
                "price": price, "bid": bid, "ask": ask, "observed_at": at.isoformat(),
                "received_at": received.isoformat(), "source": "dhan_last_trade",
            })
        return observations

    async def fetch_previous_day_ohlc(self) -> Tuple[float, float]:
        """
        Fetch the previous trading day's high and low for the target asset
        directly from the Dhan API using historical daily data.
        
        @returns {Tuple[float, float]} (previous_day_high, previous_day_low)
        @throws {ValueError} If the API response is malformed or historical data is insufficient.
        """
        pdh, pdl, _ = await self.fetch_previous_day_context()
        return pdh, pdl

    async def fetch_previous_day_context(self) -> Tuple[float, float, Optional[float]]:
        """Return previous-day high, low, and close from one daily-history request.

        The close is optional because some provider responses omit it. Callers
        that need a close-based regime gate must remain dormant without it.
        """
        loop = asyncio.get_running_loop()
        
        # Calculate dates for the last 7 days in IST to capture the last trading session.
        now = datetime.now(IST)
        to_date = now.strftime("%Y-%m-%d")
        from_date = (now - timedelta(days=7)).strftime("%Y-%m-%d")

        max_retries = 3
        response = None
        for attempt in range(max_retries):
            try:
                response = await loop.run_in_executor(
                    get_dhan_executor(),
                    lambda: self.dhan.historical_daily_data(
                        security_id=settings.security_id,
                        exchange_segment=settings.exchange_segment,
                        instrument_type=settings.instrument_type,
                        from_date=from_date,
                        to_date=to_date
                    )
                )
                if response and response.get("status") == "success":
                    break
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.0 * (attempt + 1))
            except Exception:
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise

        if not response or response.get("status") != "success":
            error_msg = response.get("remarks") if response else "Empty response"
            raise ValueError(f"Failed to fetch historical daily data from Dhan: {error_msg}")
            
        data = response.get("data", {})
        highs = data.get("high", [])
        lows = data.get("low", [])
        timestamps = data.get("timestamp", [])
        
        if not highs or not lows or not timestamps:
            raise ValueError("Incomplete historical data returned from Dhan API.")
            
        # We want the last completed day. 
        # Typically, Dhan's historical_daily_data returns data up to the last closed session.
        # We verify if the last entry is for today.
        last_ts = timestamps[-1]
        last_date = datetime.fromtimestamp(last_ts, tz=IST).date()
        today_date = now.date()
        
        # If the last entry is today, we take the one before it (the actual "previous" day)
        # Otherwise, we take the last entry.
        idx = -1
        if last_date >= today_date:
            if len(highs) < 2:
                raise ValueError("Insufficient historical data to determine previous day levels.")
            idx = -2
            
        def round_to_tick(val: float, tick_size: float = 0.05) -> float:
            return round(val / tick_size) * tick_size
            
        pdh = round_to_tick(float(highs[idx]))
        pdl = round_to_tick(float(lows[idx]))
        pdc = None
        closes = data.get("close", [])
        if len(closes) == len(timestamps):
            try:
                close_value = float(closes[idx])
                if isfinite(close_value) and close_value > 0:
                    pdc = round_to_tick(close_value)
            except (TypeError, ValueError, OverflowError, IndexError):
                pdc = None

        return pdh, pdl, pdc
