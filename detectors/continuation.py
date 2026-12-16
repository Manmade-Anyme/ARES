from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from models import OHLCVCandle, ResistanceLevel, AresSignal, SetupType, Direction, confidence_from_score
from config import settings
from oi_watch_context import normalize_ist_timestamp, parse_ist_time


@dataclass
class ContinuationState:
    """
    Tracks a single trend-continuation candidate through its state machine:
    EMA9/15 regime persistence -> armed -> EMA15 pullback -> 1-bar resumption.
    """
    direction: Direction
    regime_candles: int = 0
    armed: bool = False
    in_pullback: bool = False
    pullback_candles: int = 0


class TrendContinuationDetector:
    """
    TrendContinuationDetector identifies "Trend Continuation" setups — the
    one trend-aligned entry in the ARES suite (TASK-177, refactored TASK-20261216).

    Every other detector fades the move (failed breakout, OI wall rejection,
    exhaustion reversal). This detector tracks an intraday 1m EMA9/EMA15 trend
    regime (no PDH/PDL dependency, no 55-pt VWAP extension cap, and no opposing
    OI-wall room-to-run block), waits for a pullback to touch the 15 EMA while
    EMAs remain stacked, enters on a single confirmation candle closing back
    past the 9 EMA, and enforces five quality gates: (1) session directional
    efficiency, (2) local 30-bar non-chop ER, (3) hard VWAP alignment, (4)
    completed 5m EMA9/15 stack, and (5) one trade per 1m EMA9/15 leg +
    late-session IST cutoff.
    """

    def __init__(self, calibration_policy=None):
        """Initialize the detector with no active regime candidate."""
        self.calibration_policy = calibration_policy
        self._reset_session_state(None)

    def _reset_session_state(self, session_date) -> None:
        """Clear intraday EMAs, regime state, 5m bars, and leg locks for a session."""
        self.state: Optional[ContinuationState] = None
        self._ema9: Optional[float] = None
        self._ema15: Optional[float] = None
        self._session_date = session_date
        self._session_open: Optional[float] = None
        self._session_high: Optional[float] = None
        self._session_low: Optional[float] = None
        self._recent_closes: List[float] = []
        self._5m_bucket_key: Optional[tuple[int, int, int, int, int]] = None
        self._5m_bucket_close: Optional[float] = None
        self._ema9_5m: Optional[float] = None
        self._ema15_5m: Optional[float] = None
        self._leg_traded_bull: bool = False
        self._leg_traded_bear: bool = False

    def release_leg_lock(self, direction: Direction) -> None:
        """Release directional leg lock when downstream engine gates veto a signal."""
        if direction == Direction.BULLISH:
            self._leg_traded_bull = False
        elif direction == Direction.BEARISH:
            self._leg_traded_bear = False

    @staticmethod
    def _step_ema9_15(
        price: float,
        ema9: Optional[float],
        ema15: Optional[float],
    ) -> tuple[float, float]:
        """Advance EMA9 and EMA15 by one completed bar close."""
        next_ema9 = price if ema9 is None else (2.0 / 10.0) * price + (8.0 / 10.0) * ema9
        next_ema15 = price if ema15 is None else (2.0 / 16.0) * price + (14.0 / 16.0) * ema15
        return next_ema9, next_ema15

    def _update_5m_ema(self, close: float, ts_ist: Optional[datetime]) -> None:
        """Aggregate 1m candles into 5m buckets and update 5m EMA9/15 on bar close."""
        if ts_ist is None:
            return
        bucket_key = (ts_ist.year, ts_ist.month, ts_ist.day, ts_ist.hour, ts_ist.minute // 5)
        if (
            self._5m_bucket_key is not None
            and bucket_key != self._5m_bucket_key
            and self._5m_bucket_close is not None
        ):
            self._ema9_5m, self._ema15_5m = self._step_ema9_15(
                self._5m_bucket_close, self._ema9_5m, self._ema15_5m
            )
        self._5m_bucket_key = bucket_key
        self._5m_bucket_close = close
        if ts_ist.minute % 5 == 4:
            self._ema9_5m, self._ema15_5m = self._step_ema9_15(
                self._5m_bucket_close, self._ema9_5m, self._ema15_5m
            )
            self._5m_bucket_close = None

    def _session_efficiency(self, close: float) -> float:
        """Compute |close - session_open| / (session_high - session_low)."""
        if self._session_open is None or self._session_high is None or self._session_low is None:
            return 0.0
        session_range = self._session_high - self._session_low
        if session_range <= 0:
            return 0.0
        return abs(close - self._session_open) / session_range

    def _chop_efficiency_ratio(self, window: int) -> float:
        """Compute Kaufman-style efficiency ratio over up to N recent 1m closes."""
        closes = self._recent_closes[-max(2, window):]
        if len(closes) < 2:
            return 0.0
        path = sum(abs(closes[idx] - closes[idx - 1]) for idx in range(1, len(closes)))
        if path <= 0:
            return 0.0
        return abs(closes[-1] - closes[0]) / path

    def _passes_entry_gates(
        self,
        candle: OHLCVCandle,
        direction: Direction,
        *,
        ts_ist: Optional[datetime],
        window: int,
    ) -> Optional[Dict[str, Any]]:
        """Evaluate the five trend-quality entry gates before emitting a signal."""
        bull = direction == Direction.BULLISH

        # Gate 5b: Block late-session chop at or after configured IST cutoff.
        cutoff = parse_ist_time(getattr(settings, "continuation_latest_entry_ist", "14:15"))
        if ts_ist is not None and cutoff is not None and ts_ist.time() >= cutoff:
            return None

        # Gate 5a: Allow at most one signal per directional 1m EMA9/15 leg.
        one_trade_per_leg = bool(getattr(settings, "continuation_one_trade_per_leg", True))
        if one_trade_per_leg and (self._leg_traded_bull if bull else self._leg_traded_bear):
            return None

        # Gate 3: Hard trend-side VWAP alignment on confirmation candle.
        vwap_aligned = (
            candle.vwap > 0
            and (candle.close > candle.vwap if bull else candle.close < candle.vwap)
        )
        if getattr(settings, "continuation_require_vwap_alignment", True) and not vwap_aligned:
            return None

        # Gate 1: Intraday session directional efficiency threshold.
        day_eff = self._session_efficiency(candle.close)
        if day_eff < float(getattr(settings, "continuation_min_session_efficiency", 0.35)):
            return None

        # Gate 2: Local non-chop efficiency ratio over recent 1m closes.
        chop_er = self._chop_efficiency_ratio(window)
        if chop_er < float(getattr(settings, "continuation_min_chop_er", 0.15)):
            return None

        # Gate 4: Completed 5m EMA9/15 alignment in trade direction.
        if getattr(settings, "continuation_require_5m_ema_alignment", True):
            if self._ema9_5m is None or self._ema15_5m is None:
                return None
            if not (self._ema9_5m > self._ema15_5m if bull else self._ema9_5m < self._ema15_5m):
                return None

        return {
            "entry_time_ist": ts_ist.strftime("%H:%M") if ts_ist is not None else None,
            "one_trade_per_leg": one_trade_per_leg,
            "vwap_aligned": vwap_aligned,
            "session_efficiency": round(day_eff, 4),
            "chop_er": round(chop_er, 4),
            "ema9_5m": round(self._ema9_5m, 2) if self._ema9_5m is not None else None,
            "ema15_5m": round(self._ema15_5m, 2) if self._ema15_5m is not None else None,
        }

    def observe(
        self,
        candle: OHLCVCandle,
        levels: Optional[List[ResistanceLevel]] = None,
        pdh: Optional[float] = None,
        pdl: Optional[float] = None,
    ) -> None:
        """Advance regime/pullback state on suppressed ticks without emitting signals."""
        self._step(
            candle=candle,
            avg_volume=0.0,
            allow_signal=False,
        )

    def update(
        self,
        candle: OHLCVCandle,
        avg_volume: float,
        levels: List[ResistanceLevel],
        pdh: Optional[float] = None,
        pdl: Optional[float] = None,
    ) -> Optional[AresSignal]:
        """
        Evaluate the latest candle against the EMA9/15 regime/pullback/resumption
        state machine.

        Args:
            candle: The latest closed 1-minute OHLCV candle.
            avg_volume: A rolling average volume, for the resumption-volume
                scored condition.
            levels: Accepted for caller compatibility (unused by EMA9/15 logic).
            pdh: Accepted for caller compatibility (unused by EMA9/15 logic).
            pdl: Accepted for caller compatibility (unused by EMA9/15 logic).

        Returns:
            An AresSignal if a trend-continuation setup resolves, otherwise None.
        """
        return self._step(
            candle=candle,
            avg_volume=avg_volume,
            allow_signal=True,
        )

    def _step(
        self,
        candle: OHLCVCandle,
        avg_volume: float,
        *,
        allow_signal: bool,
    ) -> Optional[AresSignal]:
        ts_ist = normalize_ist_timestamp(candle.timestamp) if isinstance(candle.timestamp, datetime) else None
        if ts_ist is not None:
            candle_date = ts_ist.date()
            if self._session_date is not None and candle_date != self._session_date:
                self._reset_session_state(candle_date)
            else:
                self._session_date = candle_date

        if self._session_open is None:
            self._session_open = float(candle.open)
            self._session_high = float(candle.high)
            self._session_low = float(candle.low)
        else:
            self._session_high = max(self._session_high, float(candle.high))
            self._session_low = min(self._session_low, float(candle.low))

        window = max(2, int(getattr(settings, "continuation_chop_er_window", 30)))
        self._recent_closes.append(float(candle.close))
        max_keep = max(120, window)
        if len(self._recent_closes) > max_keep:
            del self._recent_closes[:-max_keep]

        self._update_5m_ema(float(candle.close), ts_ist)

        prev_ema9, prev_ema15 = self._ema9, self._ema15
        self._ema9, self._ema15 = self._step_ema9_15(float(candle.close), self._ema9, self._ema15)
        if self._ema9 <= self._ema15:
            self._leg_traded_bull = False
        if self._ema9 >= self._ema15:
            self._leg_traded_bear = False

        is_uptrend = prev_ema9 is not None and self._ema9 > self._ema15 and candle.close > self._ema15
        is_downtrend = prev_ema9 is not None and self._ema9 < self._ema15 and candle.close < self._ema15

        if self.state is None:
            if is_uptrend:
                self.state = ContinuationState(direction=Direction.BULLISH, regime_candles=1)
            elif is_downtrend:
                self.state = ContinuationState(direction=Direction.BEARISH, regime_candles=1)
            return None

        state = self.state
        bull = state.direction == Direction.BULLISH

        if not state.armed:
            # Pre-arming, hold the candidate to the strict EMA9/15 regime rule.
            # An opposite EMA9/15 regime flips direction immediately.
            aligned = is_uptrend if bull else is_downtrend
            opposite = is_downtrend if bull else is_uptrend
            if opposite:
                next_dir = Direction.BULLISH if is_uptrend else Direction.BEARISH
                self.state = ContinuationState(direction=next_dir, regime_candles=1)
                return None
            if aligned:
                state.regime_candles += 1
                if state.regime_candles >= settings.continuation_regime_min_candles:
                    state.armed = True
            return None

        # Once armed, abort only when EMA9 crosses EMA15 against the trend.
        hard_break = (self._ema9 < self._ema15) if bull else (self._ema9 > self._ema15)
        if hard_break:
            self.state = None
            return None

        if not state.in_pullback:
            aligned = is_uptrend if bull else is_downtrend
            if aligned:
                state.regime_candles += 1

            ema_stacked = (
                prev_ema9 is not None
                and prev_ema15 is not None
                and (prev_ema9 > prev_ema15 if bull else prev_ema9 < prev_ema15)
            )
            ema_pullback = ema_stacked and (
                (candle.low <= self._ema15) if bull else (candle.high >= self._ema15)
            )
            if ema_pullback:
                state.in_pullback = True
                state.pullback_candles = 1
            return None

        # In pullback: track duration, and watch for 1-bar resumption or timeout.
        state.pullback_candles += 1

        if state.pullback_candles > settings.continuation_pullback_max_candles:
            self.state = None
            return None

        resumed = (
            (bull and candle.close > candle.open and candle.close > self._ema9)
            or (not bull and candle.close < candle.open and candle.close < self._ema9)
        )
        if not resumed:
            return None

        gate_telemetry = (
            self._passes_entry_gates(
                candle=candle,
                direction=state.direction,
                ts_ist=ts_ist,
                window=window,
            )
            if allow_signal
            else None
        )
        if gate_telemetry is None:
            # Keep armed trend leg alive; drop only the blocked/suppressed pullback attempt.
            state.in_pullback = False
            state.pullback_candles = 0
            return None

        signal = self._build_signal(
            candle=candle,
            state=state,
            avg_volume=avg_volume,
            gate_telemetry=gate_telemetry,
        )
        if signal is not None:
            if state.direction == Direction.BULLISH:
                self._leg_traded_bull = True
            else:
                self._leg_traded_bear = True
        self.state = None  # Reset after resolving, win or under-score
        return signal

    def _build_signal(
        self,
        candle: OHLCVCandle,
        state: ContinuationState,
        avg_volume: float,
        gate_telemetry: Dict[str, Any],
    ) -> Optional[AresSignal]:
        """
        Scores the 1-bar EMA9 resumption candidate on 4 conditions and, if it
        clears continuation_min_score, builds the AresSignal.
        """
        direction = state.direction
        bull = direction == Direction.BULLISH

        # 1. EMA alignment: EMA9 remains stacked with EMA15 in trend direction.
        ema_aligned = (
            self._ema9 is not None
            and self._ema15 is not None
            and (self._ema9 > self._ema15 if bull else self._ema9 < self._ema15)
        )
        # 2. Regime confirmed: persisted at least continuation_regime_min_candles.
        regime_confirmed = state.regime_candles >= settings.continuation_regime_min_candles
        # 3. Resumption volume: this candle confirms with above-average participation.
        resume_volume = avg_volume > 0 and candle.volume >= settings.continuation_resume_volume_ratio * avg_volume
        # 4. VWAP alignment (enforced by Gate 3 when enabled; scored for confidence).
        vwap_aligned = bool(gate_telemetry["vwap_aligned"])

        # shortcut: ema_aligned, regime_confirmed, and default Gate 3 make score >= 3; keep continuation_min_score=2 for toggle/test compat
        score = sum([ema_aligned, regime_confirmed, resume_volume, vwap_aligned])
        if score < settings.continuation_min_score:
            return None

        confidence = confidence_from_score(score, max_score=4)

        reasons = [
            f"Trend continuation: EMA9/15 regime held {state.regime_candles} candles before pullback",
            f"EMA15 pullback held {state.pullback_candles} candle(s), resumed past EMA9 at {candle.close:.2f}",
        ]
        if ema_aligned:
            reasons.append("EMA9/EMA15 remain stacked in trend direction")
        if regime_confirmed:
            reasons.append("EMA9/15 trend regime met minimum persistence window")
        if resume_volume:
            reasons.append(
                f"Resumption volume confirms participation "
                f"(>= {settings.continuation_resume_volume_ratio}x average)"
            )
        if vwap_aligned:
            reasons.append("Resumption closed on trend side of VWAP")

        # SL / T1 / T2 are assigned centrally by the engine per setup type
        # (TASK-185, apply_per_type_levels). Detectors only classify direction.
        option_type = "CE" if bull else "PE"

        strike_to_trade = int(round(candle.close / settings.strike_interval) * settings.strike_interval)

        signal = AresSignal(
            setup_type=SetupType.TREND_CONTINUATION,
            direction=direction,
            trigger_price=candle.close,
            stop_loss=0.0,      # set by engine.apply_per_type_levels (TASK-185)
            target_1=0.0,       # set by engine.apply_per_type_levels
            target_2=0.0,       # set by engine.apply_per_type_levels
            confidence=confidence,
            reasons=reasons,
            timestamp=candle.timestamp,
            strike_to_trade=strike_to_trade,
            option_type=option_type,
            market_context={
                "recommended_exit_policy": "BOOK_FULL_AT_T1_SINGLE_LOT",
                **gate_telemetry,
            },
        )
        return self.calibration_policy.apply_to_signal(signal) if self.calibration_policy else signal
