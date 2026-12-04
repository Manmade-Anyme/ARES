import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Optional

from dhanhq import DhanContext, MarketFeed

from config import settings


class TickFeed:
    """
    Thin wrapper around dhanhq's WebSocket MarketFeed streaming NIFTY spot LTP
    (`IDX_I`) and dynamically subscribed active option premiums (`NSE_FNO`) for
    real-time tick-driven exit checks between REST poll cycles.

    Subscribes in Ticker mode only (lowest-bandwidth — exit checks need LTP).
    Runs on dhanhq's own background thread. Best-effort throughout: any
    connect/parse failure is caught so the caller can fall back to REST polling
    instead of crashing the main loop.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._latest_price: Optional[float] = None
        self._latest_received_at: Optional[datetime] = None
        self._latest_market_at: Optional[datetime] = None
        self._feed: Optional[MarketFeed] = None
        self._ticks = deque(maxlen=50000)
        self._tick_sequence = 0
        self._read_sequence = 0
        self._option_contracts: dict[str, dict] = {}
        self._option_ticks = deque(maxlen=50000)
        self._option_tick_sequence = 0
        self._option_read_sequence = 0
        self._option_latest: dict[str, tuple[float, datetime, Optional[datetime]]] = {}

    @staticmethod
    def _is_fno_segment(segment) -> bool:
        if segment is None or isinstance(segment, bool):
            return False
        text = str(segment).strip().upper()
        return text in {"2", "NSE_FNO"}

    @staticmethod
    def _is_spot_segment(segment) -> bool:
        if segment is None:
            return True
        if isinstance(segment, bool):
            return False
        text = str(segment).strip().upper()
        return text in {"0", "IDX_I"}

    @staticmethod
    def _normalize_option_observed_at(received_at: datetime, exchange_at: Optional[datetime]) -> Optional[datetime]:
        """Ensure PositionManager's 0 <= (received_at - observed_at) <= 5s invariant holds."""
        if exchange_at is None:
            return received_at
        lag = (received_at - exchange_at).total_seconds()
        if lag > 5.0:
            return None
        return received_at if lag < 0.0 else exchange_at

    @staticmethod
    def _now_utc():
        return datetime.now(timezone.utc)

    @staticmethod
    def _market_time(value, received_at):
        """Decode UTC LTT or epoch time, rejecting values ahead of receipt."""
        try:
            receipt_at = (received_at.replace(tzinfo=timezone.utc) if received_at.tzinfo is None
                          else received_at.astimezone(timezone.utc))
            if isinstance(value, bool) or value is None:
                return None
            if isinstance(value, (int, float)):
                result = datetime.fromtimestamp(float(value), timezone.utc)
            elif isinstance(value, datetime):
                result = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
            else:
                text = str(value).strip()
                try:
                    result = datetime.fromisoformat(text.replace("Z", "+00:00"))
                    result = result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)
                except ValueError:
                    parsed_time = datetime.strptime(text, "%H:%M:%S").time()
                    result = datetime.combine(receipt_at.date(), parsed_time, tzinfo=timezone.utc)
                    if (result - receipt_at).total_seconds() > 12 * 3600:
                        result -= timedelta(days=1)
                    elif (receipt_at - result).total_seconds() > 12 * 3600:
                        result += timedelta(days=1)
            if result > receipt_at + timedelta(seconds=5):
                return None
            return result
        except (TypeError, ValueError, OverflowError, OSError):
            return None

    def _on_ticks(self, feed, data) -> None:
        try:
            if isinstance(data, dict) and data.get("LTP") is not None:
                if isinstance(data["LTP"], bool):
                    return
                price = float(data["LTP"])
                if not isfinite(price) or price <= 0:
                    return
                received_at = self._now_utc()
                market_at = self._market_time(data.get("LTT"), received_at)
                raw_sec_id = data.get("security_id")
                raw_seg = data.get("exchange_segment")
                with self._lock:
                    if raw_sec_id is not None and not isinstance(raw_sec_id, bool):
                        sec_id = str(raw_sec_id).strip()
                        if sec_id in self._option_contracts and (
                            raw_seg is None or self._is_fno_segment(raw_seg)
                        ):
                            if self._normalize_option_observed_at(received_at, market_at) is not None:
                                self._option_latest[sec_id] = (price, received_at, market_at)
                            self._option_tick_sequence += 1
                            self._option_ticks.append({
                                "sequence": self._option_tick_sequence,
                                "security_id": sec_id,
                                "price": price,
                                "received_at": received_at,
                                "exchange_at": market_at,
                            })
                            return
                        if (
                            self._is_fno_segment(raw_seg)
                            or not self._is_spot_segment(raw_seg)
                            or sec_id != str(settings.security_id)
                        ):
                            return
                    elif raw_seg is not None and not self._is_spot_segment(raw_seg):
                        return

                    if self._latest_received_at is not None and received_at <= self._latest_received_at:
                        received_at = self._latest_received_at + timedelta(microseconds=1)
                    self._latest_price = price
                    self._latest_received_at = received_at
                    self._latest_market_at = market_at
                    self._tick_sequence += 1
                    self._ticks.append({
                        "sequence": self._tick_sequence, "price": price,
                        "received_at": received_at,
                        "exchange_at": market_at,
                        "source": "dhan_websocket_tick" if market_at is not None else "dhan_websocket_receipt",
                    })
        except (TypeError, ValueError, OverflowError):
            pass

    def _on_error(self, feed, error) -> None:
        print(f"[-] TickFeed: WebSocket error: {error}")

    def sync_option_subscriptions(self, contracts: dict[str, dict]) -> None:
        """Dynamically reconcile NSE_FNO Ticker subscriptions with active pinned trades."""
        desired: dict[str, dict] = {}
        for sid, contract in (contracts or {}).items():
            if not isinstance(contract, dict):
                continue
            key = str(contract.get("security_id") or sid or "").strip()
            if key.isdigit() and contract.get("exchange_segment") == "NSE_FNO":
                desired[key] = dict(contract)
        with self._lock:
            current_ids = set(self._option_contracts)
            desired_ids = set(desired)
            to_add = sorted(desired_ids - current_ids)
            to_remove = sorted(current_ids - desired_ids)
            self._option_contracts = desired
            for removed_id in to_remove:
                self._option_latest.pop(removed_id, None)
            feed = self._feed
        if feed is None or (not to_add and not to_remove):
            return
        if to_add:
            try:
                feed.subscribe_symbols([
                    (MarketFeed.NSE_FNO, sid, MarketFeed.Ticker) for sid in to_add
                ])
            except Exception as exc:
                # Roll back failed additions so the next poll retries automatically.
                with self._lock:
                    for sid in to_add:
                        if self._option_contracts.get(sid) == desired.get(sid):
                            self._option_contracts.pop(sid, None)
                print(f"[-] TickFeed: option subscribe failed ({exc}); REST fallback active.")
        if to_remove:
            try:
                feed.unsubscribe_symbols([
                    (MarketFeed.NSE_FNO, sid, MarketFeed.Ticker) for sid in to_remove
                ])
            except Exception as exc:
                print(f"[-] TickFeed: option unsubscribe failed ({exc}).")

    def start(self) -> bool:
        """Connect and subscribe to the configured spot and active option instruments.
        Returns True on success, False if the feed could not be started."""
        try:
            context = DhanContext(settings.dhan_client_id, settings.dhan_access_token)
            instruments = [(MarketFeed.IDX, str(settings.security_id), MarketFeed.Ticker)]
            with self._lock:
                for sid in sorted(self._option_contracts):
                    instruments.append((MarketFeed.NSE_FNO, sid, MarketFeed.Ticker))
            feed = MarketFeed(context, instruments, on_ticks=self._on_ticks, on_error=self._on_error)
            self._feed = feed
            feed.start()
            return True
        except Exception as e:
            print(f"[-] TickFeed: failed to start WebSocket feed ({e}). Falling back to REST-only exit monitoring.")
            self._feed = None
            return False

    def stop(self) -> None:
        if self._feed is not None:
            try:
                self._feed.close_connection()
            except Exception:
                pass
            self._feed = None

    def get_latest_price(self) -> Optional[float]:
        with self._lock:
            return self._latest_price

    def get_latest_observation(self, max_age_seconds: float = 5) -> Optional[tuple[float, datetime, Optional[datetime]]]:
        """Return a recent valid index LTP with receipt and exchange times.

        Receipt time records local arrival; exchange time is provider-supplied
        and may be absent. A stale feed must not advance the option lifecycle.
        """
        if isinstance(max_age_seconds, bool) or not isfinite(max_age_seconds) or max_age_seconds < 0:
            return None
        with self._lock:
            price, received_at, market_at = (
                self._latest_price, self._latest_received_at, self._latest_market_at
            )
        if price is None or received_at is None:
            return None
        age = (datetime.now(timezone.utc) - received_at).total_seconds()
        if not 0 <= age <= max_age_seconds:
            return None
        return price, received_at, market_at

    def get_observations_since(self):
        """Return each buffered tick once in WebSocket arrival order."""
        with self._lock:
            observations = []
            for item in reversed(self._ticks):
                if item["sequence"] <= self._read_sequence:
                    break
                observations.append(dict(item))
            self._read_sequence = self._tick_sequence
        observations.reverse()
        return observations

    def get_option_observations_since(
        self, contracts: dict[str, dict], *, max_age_seconds: float = 5.0, as_of: Optional[datetime] = None,
    ) -> list[dict]:
        """Drain buffered option WS ticks once in arrival order as PositionManager quote dicts."""
        contract_map = {str(sid): dict(c) for sid, c in (contracts or {}).items() if isinstance(c, dict)}
        with self._lock:
            now = as_of or self._now_utc()
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            items = []
            max_consumed_seq = self._option_read_sequence
            for item in reversed(self._option_ticks):
                if item["sequence"] <= self._option_read_sequence:
                    break
                if item["received_at"] > now:
                    continue
                items.append(dict(item))
                if item["sequence"] > max_consumed_seq:
                    max_consumed_seq = item["sequence"]
            self._option_read_sequence = max_consumed_seq
        items.reverse()
        quotes: list[dict] = []
        valid_age = (not isinstance(max_age_seconds, bool)
                     and isfinite(max_age_seconds) and max_age_seconds >= 0)
        for item in items:
            contract = contract_map.get(item["security_id"])
            if contract is None:
                continue
            received_at = item["received_at"]
            if valid_age:
                age = (now - received_at).total_seconds()
                if not 0 <= age <= max_age_seconds:
                    continue
            observed_at = self._normalize_option_observed_at(received_at, item["exchange_at"])
            if observed_at is None:
                continue
            quotes.append({
                "contract": dict(contract),
                "price": item["price"],
                "observed_at": observed_at.isoformat(),
                "received_at": received_at.isoformat(),
                "source": "dhan_last_trade",
            })
        return quotes

    def has_fresh_option_ticks(
        self, security_id: str, max_age_seconds: float = 5.0, *, as_of: Optional[datetime] = None,
    ) -> bool:
        """Return True when the WebSocket feed delivered a fresh tick for security_id."""
        if isinstance(max_age_seconds, bool) or not isfinite(max_age_seconds) or max_age_seconds < 0:
            return False
        now = as_of or self._now_utc()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        with self._lock:
            feed = self._feed
            latest = self._option_latest.get(str(security_id))
        if feed is None or latest is None:
            return False
        age = (now - latest[1]).total_seconds()
        return 0 <= age <= max_age_seconds

    def get_complete_minute_observations(self, source_minute, *, now=None):
        """Dhan Ticker mode has no sequence watermark to prove a complete minute.

        Keep ambiguity unresolved: socket continuity and surrounding ticks cannot
        prove that no threshold-crossing tick was omitted by the provider/network.
        A future feed adapter may implement a certified history source here.
        """
        return [], False

    @property
    def is_active(self) -> bool:
        return self._feed is not None

    def has_fresh_ticks(self, max_age_seconds: float = 15.0) -> bool:
        """Return True when the WebSocket feed has delivered a valid tick recently."""
        if isinstance(max_age_seconds, bool) or not isfinite(max_age_seconds) or max_age_seconds < 0:
            return False
        with self._lock:
            feed = self._feed
            price = self._latest_price
            received_at = self._latest_received_at
        if feed is None or price is None or received_at is None:
            return False
        age = (self._now_utc() - received_at).total_seconds()
        return 0 <= age <= max_age_seconds
