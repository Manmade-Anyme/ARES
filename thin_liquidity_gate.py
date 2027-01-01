"""Thin-liquidity volume gate (TASK-20270101).

Evaluates current-session mean volume per positive 1-minute bar (`rv10`)
from 09:15 IST through the evaluation minute and trailing 30-positive-candle
mean volume (`rv30m`), each divided by the median of the prior 10 trading days'
corresponding means over the same completed-candle IST minute. Fails open when
history or warmup bars are insufficient so a database blip or missing feed never
halts trading.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import json
from statistics import mean, median
from typing import Any, Dict, Iterable, List, Optional, Tuple

from iv_option_gate import _round_opt, _safe_pos_float
from oi_watch_context import IST, _timestamp as _oi_parse_timestamp

_SESSION_START_TIME = time(9, 15)
_SESSION_END_TIME = time(15, 39)


def _is_session_minute(ts: datetime) -> bool:
    """Return True when ``ts`` falls within NSE session bounds (09:15–15:39 IST)."""
    return _SESSION_START_TIME <= ts.time() <= _SESSION_END_TIME


def parse_ist_datetime(value: Any) -> Optional[datetime]:
    """Parse a datetime or ISO-8601 string (Python 3.10 safe) to IST, or None."""
    try:
        return _oi_parse_timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _floor_to_minute_ist(value: Any) -> Optional[datetime]:
    """Normalize a timestamp to IST truncated to the start of its minute."""
    ts = parse_ist_datetime(value)
    if ts is None:
        return None
    return ts.replace(second=0, microsecond=0)


def _decode_json_dict(value: Any) -> Dict[str, Any]:
    """Decode a dict or JSON string (handling double-encoded JSONB) into a dict."""
    current = value
    for _ in range(2):
        if isinstance(current, dict):
            return current
        if isinstance(current, str) and current.strip():
            try:
                current = json.loads(current)
            except (ValueError, TypeError):
                return {}
        else:
            return {}
    return current if isinstance(current, dict) else {}


def format_candle_start_ist(value: Any) -> Optional[str]:
    """Format a completed candle timestamp as ISO-8601 IST minute start string.

    Args:
        value: Datetime or ISO-8601 string representing the candle start time.

    Returns:
        ISO-8601 IST string truncated to minute precision, or None if invalid.
    """
    floored = _floor_to_minute_ist(value)
    return floored.isoformat() if floored is not None else None


def extract_volume_observation(row: Dict[str, Any]) -> Optional[Tuple[datetime, float, bool]]:
    """Extract ``(completed_candle_start_ist, volume, used_legacy_fallback)`` from an ``ml_collection`` row.

    Prefers ``candle_features["candle_timestamp"]`` so startup seeding matches
    live ``candle.timestamp`` exactly. Pre-rollout rows without that key fall
    back to ``floor_to_minute(ml_collection.timestamp_ist) - 1 minute``, ignoring
    timestamps outside ``09:15–15:39 IST`` and non-positive volumes.
    """
    if not isinstance(row, dict):
        return None
    feats = _decode_json_dict(row.get("candle_features"))
    vol = _safe_pos_float(feats.get("volume"))
    if vol is None:
        return None

    candle_ts = _floor_to_minute_ist(feats.get("candle_timestamp"))
    if candle_ts is not None:
        if _is_session_minute(candle_ts):
            return candle_ts, vol, False
        return None

    poll_ts = _floor_to_minute_ist(row.get("timestamp"))
    if poll_ts is None:
        return None
    approx_start = poll_ts - timedelta(minutes=1)
    if _is_session_minute(approx_start):
        return approx_start, vol, True
    return None


@dataclass(frozen=True)
class ThinLiquidityGateResult:
    """Decision and audit metrics produced by the thin-liquidity volume gate."""

    allowed: bool
    reason_code: str
    summary: str
    metrics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize outcome for ``signal.market_context`` and audit logging."""
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "summary": self.summary,
            "metrics": dict(self.metrics),
        }


class ThinLiquidityTracker:
    """Tracks per-session completed 1-minute volumes keyed by IST start minute.

    Stores strictly positive volumes only (excluding zero-volume feed glitches)
    and overwrites duplicate minutes idempotently so mid-session seeding and
    live polling never double-count bars.
    """

    def __init__(self, baseline_days: int = 10):
        self._baseline_days = max(1, int(baseline_days))
        self._history: Dict[date, Dict[int, float]] = {}
        self._current_date: Optional[date] = None
        self._current_bars: Dict[int, float] = {}

    @property
    def baseline_day_count(self) -> int:
        """Number of completed prior trading days currently retained."""
        return len(self._history)

    @property
    def current_bar_count(self) -> int:
        """Number of positive completed 1-minute bars recorded for the active session."""
        return len(self._current_bars)

    def _trim_history(self) -> None:
        if len(self._history) > self._baseline_days:
            for old_date in sorted(self._history)[:-self._baseline_days]:
                del self._history[old_date]

    def seed_history(
        self,
        rows: Iterable[Tuple[datetime, float]],
        *,
        current_date: Optional[date] = None,
    ) -> int:
        """Seed prior sessions and (on mid-session restart) today's completed bars.

        Args:
            rows: Iterable of ``(completed_candle_start_ist, volume)`` tuples.
            current_date: Active IST session date. Defaults to ``today`` in IST.

        Returns:
            Count of newly merged minutes (skips duplicates and preserves existing live bars).
        """
        today = current_date or datetime.now(IST).date()
        seeded_today: Dict[int, float] = {}
        seeded_hist: Dict[date, Dict[int, float]] = {}
        for raw_ts, raw_vol in rows:
            ts = _floor_to_minute_ist(raw_ts)
            vol = _safe_pos_float(raw_vol)
            if ts is None or vol is None or not _is_session_minute(ts):
                continue
            row_date = ts.date()
            tod = ts.hour * 60 + ts.minute
            if row_date > today:
                continue
            if row_date == today:
                seeded_today[tod] = vol
            else:
                seeded_hist.setdefault(row_date, {})[tod] = vol

        # Merge without overwriting bars already observed live while a background
        # startup fetch was pending. Newest duplicate within `rows` still wins.
        pending_merges = [
            (self._history.setdefault(row_date, {}), bars)
            for row_date, bars in seeded_hist.items()
        ]
        if seeded_today:
            if self._current_date is None or self._current_date == today:
                self._current_date = today
                pending_merges.append((self._current_bars, seeded_today))
            elif self._current_date < today:
                if self._current_bars:
                    self._history[self._current_date] = self._current_bars
                self._current_bars = {}
                self._current_date = today
                pending_merges.append((self._current_bars, seeded_today))
            elif self._current_date > today:
                pending_merges.append((self._history.setdefault(today, {}), seeded_today))

        accepted = 0
        for dest, bars in pending_merges:
            for tod, vol in bars.items():
                if tod not in dest:
                    dest[tod] = vol
                    accepted += 1

        self._trim_history()
        return accepted

    def observe(self, timestamp: Any, volume: Any) -> None:
        """Record one completed 1-minute candle observation idempotently.

        Automatically promotes the completed prior session into ``_history``
        on IST date rollover so long-running processes stay current.
        """
        ts = _floor_to_minute_ist(timestamp)
        vol = _safe_pos_float(volume)
        if ts is None or vol is None or not _is_session_minute(ts):
            return
        bar_date = ts.date()
        tod = ts.hour * 60 + ts.minute

        if self._current_date is None:
            self._current_date = bar_date
        elif bar_date > self._current_date:
            if self._current_bars:
                self._history[self._current_date] = self._current_bars
                self._trim_history()
            self._current_bars = {}
            self._current_date = bar_date
        elif bar_date < self._current_date:
            return

        self._current_bars[tod] = vol

    def evaluate(self, timestamp: Any, *, config: Any) -> ThinLiquidityGateResult:
        """Evaluate whether current-session and recent 30-candle volume permit entry.

        Blocks only when BOTH ``rv10 < thin_liquidity_min_session_rel_vol`` AND
        ``rv30m < thin_liquidity_min_recent_rel_vol`` where ``rv30m`` compares
        the last ``N`` strictly positive completed 1-minute candles (default 30)
        against the prior-day median over the same candle-count window ending
        at or before the current completed candle's IST start minute.
        """
        baseline_days = max(1, int(getattr(config, "thin_liquidity_baseline_days", self._baseline_days)))
        min_baseline_days = max(1, int(getattr(config, "thin_liquidity_min_baseline_days", 3)))
        min_session_bars = max(1, int(getattr(config, "thin_liquidity_min_session_bars", 15)))
        recent_window = max(1, int(getattr(config, "thin_liquidity_recent_window_bars", 30)))
        min_recent_bars = max(1, int(getattr(config, "thin_liquidity_min_recent_bars", 5)))
        min_rv10 = float(getattr(config, "thin_liquidity_min_session_rel_vol", 0.60))
        min_rv30 = float(getattr(config, "thin_liquidity_min_recent_rel_vol", 0.70))

        ts = _floor_to_minute_ist(timestamp)
        if ts is None:
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="BASELINE_UNAVAILABLE",
                summary="invalid candle timestamp — failing open",
            )

        bar_date = ts.date()
        cur_tod = ts.hour * 60 + ts.minute
        cur_vols = (
            [vol for tod, vol in sorted(self._current_bars.items()) if tod <= cur_tod]
            if self._current_date == bar_date
            else []
        )
        metrics: Dict[str, Any] = {
            "candle_timestamp": ts.isoformat(),
            "session_bars": len(cur_vols),
            "recent_bars": min(len(cur_vols), recent_window),
            "min_session_rel_vol": min_rv10,
            "min_recent_rel_vol": min_rv30,
        }

        if len(cur_vols) < min_session_bars:
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="WARMUP_INSUFFICIENT_BARS",
                summary=f"only {len(cur_vols)}/{min_session_bars} positive session bars — failing open",
                metrics=metrics,
            )

        session_avg = mean(cur_vols)
        recent_vols = cur_vols[-recent_window:]
        recent_avg = mean(recent_vols) if recent_vols else None

        prior_dates = sorted(d for d in self._history if d < bar_date)[-baseline_days:]
        sess_baselines: List[float] = []
        rec_baselines: List[float] = []
        for pd in prior_dates:
            p_vols = [vol for tod, vol in sorted(self._history[pd].items()) if tod <= cur_tod]
            if len(p_vols) >= min_recent_bars:
                sess_baselines.append(mean(p_vols))
                rec_baselines.append(mean(p_vols[-recent_window:]))

        metrics["session_avg_vol"] = _round_opt(session_avg, 1)
        metrics["recent_avg_vol"] = _round_opt(recent_avg, 1)
        metrics["session_baseline_days"] = len(sess_baselines)
        metrics["recent_baseline_days"] = len(rec_baselines)

        if len(sess_baselines) < min_baseline_days:
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="BASELINE_UNAVAILABLE",
                summary=f"only {len(sess_baselines)}/{min_baseline_days} baseline days — failing open",
                metrics=metrics,
            )

        sess_med = median(sess_baselines)
        if sess_med <= 0.0:
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="BASELINE_UNAVAILABLE",
                summary="non-positive session volume baseline — failing open",
                metrics=metrics,
            )

        rv10 = session_avg / sess_med
        metrics["session_baseline_median"] = _round_opt(sess_med, 1)
        metrics["rv10"] = _round_opt(rv10, 3)

        if rv10 >= min_rv10:
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="VOLUME_HEALTHY",
                summary=f"rv10={rv10:.2f}x >= {min_rv10:.2f}x",
                metrics=metrics,
            )

        if (
            recent_avg is None
            or len(recent_vols) < min_recent_bars
            or len(rec_baselines) < min_baseline_days
        ):
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="BASELINE_UNAVAILABLE",
                summary=f"rv10={rv10:.2f}x low but recent {recent_window}-bar baseline unavailable — failing open",
                metrics=metrics,
            )

        rec_med = median(rec_baselines)
        if rec_med <= 0.0:
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="BASELINE_UNAVAILABLE",
                summary="non-positive recent volume baseline — failing open",
                metrics=metrics,
            )

        rv30m = recent_avg / rec_med
        metrics["recent_baseline_median"] = _round_opt(rec_med, 1)
        metrics["rv30m"] = _round_opt(rv30m, 3)

        if rv30m >= min_rv30:
            return ThinLiquidityGateResult(
                allowed=True,
                reason_code="RECENT_VOLUME_RECOVERY",
                summary=f"rv10={rv10:.2f}x low, overridden by rv30m={rv30m:.2f}x >= {min_rv30:.2f}x",
                metrics=metrics,
            )

        return ThinLiquidityGateResult(
            allowed=False,
            reason_code="THIN_LIQUIDITY_BLOCKED",
            summary=f"rv10={rv10:.2f}x < {min_rv10:.2f}x and rv30m={rv30m:.2f}x < {min_rv30:.2f}x",
            metrics=metrics,
        )
