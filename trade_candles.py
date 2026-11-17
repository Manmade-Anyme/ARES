"""SpanQuant candle payloads for index and option charts.

Builds the JSON arrays persisted under ``market_context["candles"]`` (underlying
index) and ``market_context["option_candles"]`` (traded option contract) that
SpanQuant renders as real candlestick charts with entry/exit markers.

Pure functions only: no network, no Supabase, never raises on malformed input.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any, Dict, List, Optional

from oi_watch_context import IST, parse_candle_timestamp

# A full 1-minute session is 375 bars; keep multi-day trades bounded.
MAX_CANDLES = 1500


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def _aware_ist(value: Any) -> Optional[datetime]:
    """Normalize any provider timestamp to an IST-aware datetime, or None."""
    try:
        at = parse_candle_timestamp(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=IST)
    else:
        at = at.astimezone(IST)
    return at


def parse_ohlc_rows(data: Any) -> List[Dict[str, Any]]:
    """Reshape a Dhan ``/charts/intraday`` payload into per-bar dicts.

    Returns ``[{timestamp, open, high, low, close, volume}, ...]`` for every
    provider row. Validation of OHLC geometry and the trade window happens in
    ``build_trade_candles``; here we only guarantee equal-length arrays.
    """
    if not isinstance(data, dict):
        return []
    time_key = "start_Time" if "start_Time" in data else "timestamp"
    keys = (time_key, "open", "high", "low", "close", "volume")
    if any(not isinstance(data.get(key), (list, tuple)) for key in keys):
        return []
    count = len(data[time_key])
    if any(len(data[key]) != count for key in keys):
        return []
    rows = []
    for index in range(count):
        rows.append({
            "timestamp": data[time_key][index],
            "open": data["open"][index],
            "high": data["high"][index],
            "low": data["low"][index],
            "close": data["close"][index],
            "volume": data["volume"][index],
        })
    return rows


def build_trade_candles(
    rows: Any,
    entry_ts: Any,
    exit_ts: Optional[Any] = None,
    signal_id: str = "",
    terminal: bool = False,
) -> List[Dict[str, Any]]:
    """Build the SpanQuant candle array (index or option) for one trade.

    ``rows`` may be normalized provider rows (``parse_ohlc_rows``) or cached
    session rows from ``PriceFetcher.watch_candles`` (which carry extra keys).
    The entry candle is tagged ``E``; a terminal trade also tags the exit
    candle ``X`` (``E/X`` when entry and exit share a minute). Returns an
    empty list rather than raising on any malformed input.
    """
    entry = _aware_ist(entry_ts)
    if entry is None:
        return []
    if exit_ts:
        end = _aware_ist(exit_ts)
        if end is None:
            return []
    else:
        end = datetime.now(timezone.utc).astimezone(IST)
    if end < entry:
        return []

    bars: Dict[datetime, Dict[str, Any]] = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        at = _aware_ist(row.get("timestamp"))
        if at is None:
            continue
        start = at.replace(second=0, microsecond=0)
        opening = _number(row.get("open"))
        high = _number(row.get("high"))
        low = _number(row.get("low"))
        close = _number(row.get("close"))
        volume = _number(row.get("volume"))
        if (opening is None or high is None or low is None or close is None
                or opening <= 0 or high <= 0 or low <= 0 or close <= 0):
            continue
        if high < max(opening, close, low) or low > min(opening, close):
            continue
        # Keep any bar that overlaps the trade window: it starts before the
        # entry minute ends, and starts no later than the exit/now instant.
        if start + timedelta(minutes=1) <= entry:
            continue
        if start > end:
            continue
        volume_int = int(volume) if volume is not None and volume >= 0 else 0
        bars[start] = {
            "timestamp": start.isoformat(),
            "open": round(opening, 2),
            "high": round(high, 2),
            "low": round(low, 2),
            "close": round(close, 2),
            "volume": volume_int,
        }

    ordered = [bars[key] for key in sorted(bars)]
    ordered = ordered[-MAX_CANDLES:]

    entry_floor = entry.replace(second=0, microsecond=0)
    end_floor = end.replace(second=0, microsecond=0)
    entry_start: Optional[datetime] = None
    exit_start: Optional[datetime] = None
    for bar in ordered:
        at = _aware_ist(bar["timestamp"])
        if at is None:
            continue
        if at <= entry_floor:
            entry_start = at
        else:
            break
    if entry_start is None and ordered:
        first_at = _aware_ist(ordered[0]["timestamp"])
        # Snap to the first available bar only when the entry minute is at or
        # just before it (same session, e.g. a pre-open fill). A far-earlier
        # entry with missing history gets no marker rather than a wrong one.
        if first_at is not None and first_at - entry_floor <= timedelta(minutes=1):
            entry_start = first_at
    if terminal:
        for bar in ordered:
            at = _aware_ist(bar["timestamp"])
            if at is None:
                continue
            if at <= end_floor:
                exit_start = at
            else:
                break
        if exit_start is None and ordered:
            exit_start = _aware_ist(ordered[-1]["timestamp"])

    result = []
    for index, bar in enumerate(ordered):
        at = _aware_ist(bar["timestamp"])
        is_marker = False
        marker_text: Optional[str] = None
        if at is not None and entry_start is not None and at == entry_start:
            is_marker = True
            marker_text = "E"
        if terminal and at is not None and exit_start is not None and at == exit_start:
            is_marker = True
            marker_text = "X" if marker_text != "E" else "E/X"
        result.append({
            "id": f"c-{signal_id}-{index + 1}",
            "timestamp": bar["timestamp"],
            "open": bar["open"],
            "high": bar["high"],
            "low": bar["low"],
            "close": bar["close"],
            "volume": bar["volume"],
            "is_marker": is_marker,
            "marker_text": marker_text,
        })
    return result
