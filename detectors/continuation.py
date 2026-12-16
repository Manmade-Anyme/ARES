from dataclasses import dataclass
from datetime import datetime
from typing import Optional, List

from models import OHLCVCandle, ResistanceLevel, AresSignal, SetupType, Direction, confidence_from_score
from config import settings


@dataclass
class ContinuationState:
    """
    Tracks a single trend-continuation candidate through its state machine:
    EMA9/15 regime persistence -> armed -> EMA15 pullback -> 1-bar resumption.
    """
    direction: Direction
    regime_candles: int = 0
    armed: bool = False
    swing_extreme: Optional[float] = None
    in_pullback: bool = False
    pullback_candles: int = 0
    pullback_extreme: Optional[float] = None


class TrendContinuationDetector:
    """
    TrendContinuationDetector identifies "Trend Continuation" setups — the
    one trend-aligned entry in the ARES suite (TASK-177, refactored TASK-20261216).

    Every other detector fades the move (failed breakout, OI wall rejection,
    exhaustion reversal). This detector tracks an intraday EMA9/EMA15 trend
    regime (no VWAP or PDH/PDL dependency, no 55-pt VWAP extension cap, and
    no opposing OI-wall room-to-run block), waits for a pullback to touch the
    15 EMA while EMAs remain stacked, and enters on a single confirmation
    candle closing back past the 9 EMA in the trend direction.
    """

    def __init__(self, calibration_policy=None):
        """Initialize the detector with no active regime candidate."""
        self.state: Optional[ContinuationState] = None
        self.calibration_policy = calibration_policy
        self._ema9: Optional[float] = None
        self._ema15: Optional[float] = None
        self._session_date = None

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
            levels=levels or [],
            pdh=pdh,
            pdl=pdl,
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
        Evaluate the latest candle against the regime/pullback/resumption
        state machine.

        Args:
            candle: The latest closed 1-minute OHLCV candle.
            avg_volume: A rolling average volume, for the resumption-volume
                scored condition.
            levels: Current key structural support/resistance levels.
            pdh: Previous day high. Required for the regime rule; the
                detector no-ops without it (mirrors engine Filter E).
            pdl: Previous day low. Required for the regime rule.

        Returns:
            An AresSignal if a trend-continuation setup resolves, otherwise None.
        """
        return self._step(
            candle=candle,
            avg_volume=avg_volume,
            levels=levels,
            pdh=pdh,
            pdl=pdl,
            allow_signal=True,
        )

    def _step(
        self,
        candle: OHLCVCandle,
        avg_volume: float,
        levels: List[ResistanceLevel],
        pdh: Optional[float],
        pdl: Optional[float],
        *,
        allow_signal: bool,
    ) -> Optional[AresSignal]:
        if isinstance(candle.timestamp, datetime):
            candle_date = candle.timestamp.date()
            if self._session_date is not None and candle_date != self._session_date:
                self._ema9 = None
                self._ema15 = None
                self.state = None
            self._session_date = candle_date

        prev_ema9, prev_ema15 = self._ema9, self._ema15
        self._ema9 = candle.close if self._ema9 is None else (2.0 / 10.0) * candle.close + (8.0 / 10.0) * self._ema9
        self._ema15 = candle.close if self._ema15 is None else (2.0 / 16.0) * candle.close + (14.0 / 16.0) * self._ema15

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
                if is_uptrend:
                    self.state = ContinuationState(direction=Direction.BULLISH, regime_candles=1)
                elif is_downtrend:
                    self.state = ContinuationState(direction=Direction.BEARISH, regime_candles=1)
                else:
                    self.state = None
                return None
            if aligned:
                state.regime_candles += 1
                if state.regime_candles >= settings.continuation_regime_min_candles:
                    state.armed = True
                    state.swing_extreme = candle.high if bull else candle.low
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
                if bull:
                    state.swing_extreme = max(state.swing_extreme, candle.high)
                else:
                    state.swing_extreme = min(state.swing_extreme, candle.low)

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
                state.pullback_extreme = candle.low if bull else candle.high
            return None

        # In pullback: track its depth, and watch for 1-bar resumption or timeout.
        state.pullback_candles += 1
        if bull:
            state.pullback_extreme = min(state.pullback_extreme, candle.low)
        else:
            state.pullback_extreme = max(state.pullback_extreme, candle.high)

        if state.pullback_candles > settings.continuation_pullback_max_candles:
            self.state = None
            return None

        resumed = (
            (bull and candle.close > candle.open and candle.close > self._ema9)
            or (not bull and candle.close < candle.open and candle.close < self._ema9)
        )
        if not resumed:
            return None

        if not allow_signal:
            # Keep armed trend regime alive; only drop the suppressed pullback attempt.
            state.in_pullback = False
            state.pullback_candles = 0
            state.pullback_extreme = None
            return None

        signal = self._build_signal(candle=candle, state=state, avg_volume=avg_volume, levels=levels)
        self.state = None  # Reset after resolving, win or under-score
        return signal

    def _build_signal(
        self,
        candle: OHLCVCandle,
        state: ContinuationState,
        avg_volume: float,
        levels: List[ResistanceLevel],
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
        # 4. VWAP alignment (informational score factor, not a hard gate).
        vwap_aligned = (
            candle.vwap > 0
            and (candle.close > candle.vwap if bull else candle.close < candle.vwap)
        )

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
            market_context={"recommended_exit_policy": "BOOK_FULL_AT_T1_SINGLE_LOT"},
        )
        return self.calibration_policy.apply_to_signal(signal) if self.calibration_policy else signal
