"""
IV-Gated Dynamic Breakout Detector
==================================
Identifies genuine dynamic range breakouts confirmed by expanding Call IV,
while rejecting overhead-capped setups, midday theta-bleed windows,
vol-crush bull traps, and peak-IV climax traps.
"""

from collections import deque
from datetime import datetime
import math
from typing import Optional, List, Any, Tuple
from zoneinfo import ZoneInfo

from models import (
    OHLCVCandle,
    ResistanceLevel,
    AresSignal,
    SetupType,
    Direction,
)
from config import settings
from oi_watch_context import parse_ist_time
from options_math import evaluate_iv_velocity, select_iv_velocity_samples_with_age

IST_TZ = ZoneInfo("Asia/Kolkata")


class IVBreakoutDetector:
    """
    Detects dynamic consolidation base breakouts gated by Call IV velocity,
    VWAP momentum, overhead structural clearance, and session IV regime.
    """

    def __init__(self, calibration_policy=None):
        self.calibration_policy = calibration_policy
        self.session_high: float = 0.0
        self.current_date = None
        self.iv_history: deque = deque(maxlen=60)
        self.candle_history: deque = deque(maxlen=60)
        self.fired_today: bool = False
        self.latest_rejection_reason: Optional[str] = None

    def reset_session(self, candle_date) -> None:
        self.session_high = 0.0
        self.current_date = candle_date
        self.iv_history.clear()
        self.candle_history.clear()
        self.fired_today = False
        self.latest_rejection_reason = None

    def _parse_time(self, candle: OHLCVCandle) -> Tuple[Optional[Any], str]:
        """Defensively extract IST session date and HH:MM time string."""
        ts = getattr(candle, "timestamp", None)
        if isinstance(ts, datetime):
            dt = ts.astimezone(IST_TZ) if ts.tzinfo is not None else ts
            return dt.date(), dt.strftime("%H:%M")
        if isinstance(ts, str):
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone(IST_TZ)
                return dt.date(), dt.strftime("%H:%M")
            except Exception:
                return None, ts[11:16] if len(ts) >= 16 else "12:00"
        if hasattr(ts, "strftime"):
            try:
                val = ts.strftime("%H:%M")
                if isinstance(val, str):
                    c_date = getattr(ts, "date", lambda: None)()
                    return c_date, val
            except Exception:
                pass
        return None, "12:00"

    def observe(
        self,
        candle: OHLCVCandle,
        iv_current: Optional[float] = None,
        strike: Optional[float] = None,
    ) -> None:
        """
        Record candle and IV state across every tick regardless of cooldown or priority.
        Maintains rolling buffers for dynamic base evaluation.
        """
        if not isinstance(getattr(candle, "timestamp", None), datetime):
            return

        candle_date, _ = self._parse_time(candle)
        if candle_date is not None and self.current_date != candle_date:
            self.reset_session(candle_date)

        try:
            self.session_high = max(self.session_high, float(candle.high))
        except (TypeError, ValueError):
            pass

        # Avoid duplicating candle history if observe and update are called on the same tick
        if not self.candle_history or (
            self.candle_history[-1] is not candle
            and getattr(self.candle_history[-1], "timestamp", None) != candle.timestamp
        ):
            self.candle_history.append(candle)

        if iv_current is not None and iv_current > 0:
            if not self.iv_history or self.iv_history[-1][0] != candle.timestamp:
                self.iv_history.append((candle.timestamp, iv_current, strike))
            elif len(self.iv_history[-1]) > 2 and self.iv_history[-1][2] is None and strike is not None:
                self.iv_history[-1] = (candle.timestamp, iv_current, strike)

    def update(
        self,
        candle: OHLCVCandle,
        avg_volume: float,
        iv_current: Optional[float] = None,
        levels: Optional[List[ResistanceLevel]] = None,
        strike: Optional[float] = None,
    ) -> Optional[AresSignal]:
        if not isinstance(getattr(candle, "timestamp", None), datetime):
            return None

        self.latest_rejection_reason = None
        self.observe(candle, iv_current=iv_current, strike=strike)

        if self.fired_today:
            return None

        lookback = getattr(settings, "iv_breakout_lookback_candles", 25)
        min_warmup = getattr(settings, "iv_breakout_min_warmup_candles", 15)

        # Require minimum session candles to establish dynamic base
        if len(self.candle_history) < max(lookback + 1, min_warmup + 1):
            return None

        # Exclude immediate current candle to determine base resistance
        history_list = list(self.candle_history)
        base_candles = history_list[-(lookback + 1):-1]
        base_high = max(c.high for c in base_candles)
        base_low = min(c.low for c in base_candles)
        base_range = base_high - base_low

        max_base_range = getattr(settings, "iv_breakout_max_base_range_pts", 55.0)
        if base_range > max_base_range:
            return None

        # 1. Dynamic Price Breakout Conditions
        buffer_pts = getattr(settings, "iv_breakout_buffer_pts", 2.0)
        min_zscore = getattr(settings, "iv_breakout_min_zscore", 0.8)
        vol_ratio = getattr(settings, "iv_breakout_volume_ratio", 1.15)

        # Approximate 20-candle standard deviation for Z-score
        recent = history_list[-20:]
        if len(recent) >= 5:
            mean_c = sum(c.close for c in recent) / len(recent)
            variance = sum((c.close - mean_c) ** 2 for c in recent) / len(recent)
            rolling_std = max(1.0, math.sqrt(variance))
        else:
            rolling_std = 15.0

        if getattr(candle, "vwap", 0.0) and candle.vwap > 0:
            vwap_val = candle.vwap
        elif len(self.candle_history) >= 5:
            tot_vol = sum(c.volume for c in self.candle_history)
            vwap_val = sum(c.close * c.volume for c in self.candle_history) / tot_vol if tot_vol > 0 else candle.close
        else:
            vwap_val = candle.close

        vwap_zscore = (candle.close - vwap_val) / rolling_std

        # True 20-span EMA over session candle history closes
        closes = [c.close for c in history_list]
        alpha = 2.0 / 21.0
        ema20 = closes[0]
        for price in closes[1:]:
            ema20 = alpha * price + (1.0 - alpha) * ema20

        is_breakout = (
            candle.close > candle.open and
            candle.close > (base_high + buffer_pts) and
            candle.close > vwap_val and
            candle.close > ema20 and
            vwap_zscore >= min_zscore and
            candle.volume >= (vol_ratio * avg_volume)
        )

        if not is_breakout:
            return None

        # 1b. Midday theta-bleed window gate (12:00 <= IST HH:MM < 13:30)
        _, hhmm = self._parse_time(candle)
        if getattr(settings, "iv_breakout_block_midday_lull", True) and "12:00" <= hhmm < "13:30":
            self.latest_rejection_reason = "MIDDAY_THETA_LULL"
            return None

        # 1c. Late-session cutoff: block new entries at/after the configured IST HH:MM
        cutoff_time = parse_ist_time(getattr(settings, "iv_breakout_latest_entry_ist", "14:30"))
        candle_time = parse_ist_time(hhmm)
        if cutoff_time is not None and candle_time is not None and candle_time >= cutoff_time:
            self.latest_rejection_reason = "LATE_SESSION_CUTOFF"
            return None

        # 1c. Overhead structural resistance clearance gate
        if levels:
            min_overhead_room = getattr(settings, "iv_breakout_min_overhead_room_pts", 35.0)
            overhead = [
                lvl.price - candle.close
                for lvl in levels
                if getattr(lvl, "price", None) is not None and lvl.price > candle.close
            ]
            if overhead and min(overhead) < min_overhead_room:
                self.latest_rejection_reason = "OVERHEAD_RESISTANCE_TOO_CLOSE"
                return None

        # 2. IV Microstructure Velocity Gate
        # Fail-closed: require valid IV data confirmation before emitting signal
        if iv_current is None or not math.isfinite(iv_current) or iv_current <= 0:
            self.latest_rejection_reason = "NO_IV_DATA"
            return None

        # A baseline is valid only when both samples belong to the active strike.
        active_strike = strike
        if active_strike is None and self.iv_history:
            last_entry = self.iv_history[-1]
            if len(last_entry) > 2:
                active_strike = last_entry[2]

        (iv_prev_1m, dt_1m_seconds), (iv_prev_3m, dt_3m_seconds) = select_iv_velocity_samples_with_age(
            self.iv_history, candle.timestamp, active_strike
        )

        iv_ok, iv_reason = evaluate_iv_velocity(
            iv_current=iv_current,
            iv_prev_1m=iv_prev_1m,
            iv_prev_3m=iv_prev_3m,
            vwap_zscore=vwap_zscore,
            require_iv=True,
            dt_1m_seconds=dt_1m_seconds,
            dt_3m_seconds=dt_3m_seconds,
        )

        if not iv_ok:
            self.latest_rejection_reason = iv_reason
            return None

        # 2b. Session IV percentile climax gate
        iv_values = [
            entry[1] for entry in self.iv_history
            if entry[1] is not None and math.isfinite(entry[1]) and entry[1] > 0
        ]
        if len(iv_values) >= 20 and max(iv_values) > min(iv_values):
            iv_pct = (sum(1 for v in iv_values if v <= iv_current) / len(iv_values)) * 100.0
            max_iv_pct = getattr(settings, "iv_breakout_max_iv_percentile", 92.0)
            if iv_pct >= max_iv_pct and vwap_zscore < 1.5:
                self.latest_rejection_reason = "IV_PEAK_CRUSH_RISK"
                return None

        # 3. Construct Signal (only lock fired_today after all gates pass)
        self.fired_today = True
        strike_to_trade = int(round(candle.close / settings.strike_interval) * settings.strike_interval)

        reasons = [
            f"Dynamic Base Breakout past {base_high:.2f} ({lookback}-bar consolidation range: {base_range:.1f} pts)",
            f"VWAP Z-Score {vwap_zscore:.2f} confirms directional momentum",
            f"IV Velocity confirmed ({iv_reason})"
        ]

        signal = AresSignal(
            setup_type=SetupType.IV_GATED_BREAKOUT,
            direction=Direction.BULLISH,
            trigger_price=candle.close,
            stop_loss=0.0,   # Set centrally by apply_per_type_levels
            target_1=0.0,    # Set centrally by apply_per_type_levels
            target_2=0.0,    # Set centrally by apply_per_type_levels
            confidence="HIGH",
            reasons=reasons,
            timestamp=candle.timestamp,
            strike_to_trade=strike_to_trade,
            option_type="CE"
        )
        signal.market_context["execution_eligible"] = bool(
            getattr(settings, "iv_breakout_execution_eligible", False)
        )

        return self.calibration_policy.apply_to_signal(signal) if self.calibration_policy else signal
