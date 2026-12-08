from dataclasses import dataclass
from datetime import datetime
from typing import Optional, List

from models import OHLCVCandle, ResistanceLevel, AresSignal, SetupType, Direction, confidence_from_score
from config import settings


@dataclass
class ContinuationState:
    """
    Tracks a single trend-continuation candidate through its state machine:
    regime persistence -> armed -> pullback -> resumption.
    """
    direction: Direction
    regime_candles: int = 0
    armed: bool = False
    swing_extreme: Optional[float] = None
    in_pullback: bool = False
    pullback_candles: int = 0
    pullback_extreme: Optional[float] = None
    resume_pending: bool = False


class TrendContinuationDetector:
    """
    TrendContinuationDetector identifies "Trend Continuation" setups — the
    one trend-aligned entry in the ARES suite (TASK-177).

    Every other detector fades the move (failed breakout, OI wall rejection,
    exhaustion reversal); in a persistently trending session they can only
    produce counter-trend candidates, which the engine's trend filter
    correctly blocks. This detector instead requires the regime (the same
    VWAP + PDH/PDL rule as engine Filter E) to hold for a minimum run of
    candles, waits for a shallow pullback toward VWAP or a structural level,
    and enters once the trend resumes — so its signals are trend-aligned by
    construction and pass Filter E untouched.

    Resumption requires 2 consecutive trend-aligned candles (TASK-179), not
    just one: a single up-close (or down-close) inside an ongoing pullback
    is easy to mistake for the pullback ending when it's really just noise
    in an unfinished decline/rally — the entry then gets caught by the
    reversal continuing right after. Requiring the next candle to confirm
    filters that out at the cost of one candle's worth of entry price.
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

        if pdh is None or pdl is None:
            return None

        is_uptrend = candle.close > candle.vwap and candle.close > pdl
        is_downtrend = candle.close < candle.vwap and candle.close < pdh

        if self.state is None:
            if is_uptrend:
                self.state = ContinuationState(direction=Direction.BULLISH, regime_candles=1)
            elif is_downtrend:
                self.state = ContinuationState(direction=Direction.BEARISH, regime_candles=1)
            return None

        state = self.state
        bull = state.direction == Direction.BULLISH

        if not state.armed:
            # Pre-arming, the candidate hasn't proven itself yet: hold it to
            # the strict regime rule. A vwap-side flip here is a genuine
            # failure to establish, not a pullback to tolerate.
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
            # Flat (neither aligned nor opposite) candles before arming don't
            # advance the count but don't reset it either — brief pauses are
            # normal inside a building trend.
            return None

        # Once armed, a VWAP-side dip is the pullback we're waiting for, not
        # a regime break — only a genuine breach of the prior day's low/high
        # (a structural failure, not noise around the mean) aborts the
        # candidate. This is deliberately looser than the pre-arm rule.
        hard_break = (candle.close < pdl) if bull else (candle.close > pdh)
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
            # Standing OI walls sit on nearly every 50-pt strike (TASK-20261202b);
            # exclude them from pullback arming so they don't hijack retraces
            # while still enforcing the opposing room_to_run gate in _build_signal.
            near_level = any(
                not str(lvl.source).lower().startswith("oi_wall")
                and abs(lvl.price - candle.close) <= settings.continuation_pullback_vwap_pts
                for lvl in levels
            )
            if ema_pullback or near_level:
                state.in_pullback = True
                state.pullback_candles = 1
                state.pullback_extreme = candle.low if bull else candle.high
            return None

        # In pullback: track its depth, and watch for resumption or timeout.
        state.pullback_candles += 1
        if bull:
            state.pullback_extreme = min(state.pullback_extreme, candle.low)
        else:
            state.pullback_extreme = max(state.pullback_extreme, candle.high)

        if state.pullback_candles > settings.continuation_pullback_max_candles:
            self.state = None
            return None

        resumed = (
            (bull and candle.close > candle.open and candle.close > candle.vwap)
            or (not bull and candle.close < candle.open and candle.close < candle.vwap)
        )
        if not resumed:
            # A failed confirmation candle doesn't blow up the candidate --
            # just clears the pending flag so a later genuine 2-candle
            # confirm can still fire; the pullback itself keeps tracking.
            state.resume_pending = False
            return None

        if not state.resume_pending:
            # First trend-aligned candle only arms the confirmation gate
            # (TASK-179) -- proves nothing on its own yet.
            state.resume_pending = True
            return None

        if not allow_signal:
            # Keep armed trend regime alive; only drop the suppressed pullback attempt.
            state.in_pullback = False
            state.pullback_candles = 0
            state.pullback_extreme = 0.0
            state.resume_pending = False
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
        Scores the resumption candidate on 4 conditions and, if it clears
        continuation_min_score, builds the AresSignal: entry at the
        resumption close, SL at the exact pullback extreme (no buffer, per
        TASK-175), and structural targets shared with the other detectors.
        """
        direction = state.direction
        bull = direction == Direction.BULLISH

        if candle.vwap > 0 and abs(candle.close - candle.vwap) > settings.continuation_max_vwap_extension_pts:
            return None

        # 1. Shallow pullback: price never broke back across VWAP during the retrace.
        shallow_pullback = (
            state.pullback_extreme > candle.vwap if bull else state.pullback_extreme < candle.vwap
        )
        # 2. Resumption volume: this candle confirms with above-average participation.
        resume_volume = avg_volume > 0 and candle.volume >= settings.continuation_resume_volume_ratio * avg_volume
        # 3. Strong regime: persisted well past the bare arming minimum.
        strong_regime = state.regime_candles >= 2 * settings.continuation_regime_min_candles
        # 4. Room to run: the nearest opposing structural level is far enough
        #    away to be worth the trade (mandatory hard gate + score point).
        opposing = [lvl.price for lvl in levels if (lvl.price > candle.close if bull else lvl.price < candle.close)]
        room_to_run = (
            not opposing
            or min(abs(p - candle.close) for p in opposing) >= settings.structural_target_min_distance_pts
        )
        if not room_to_run:
            return None

        score = sum([shallow_pullback, resume_volume, strong_regime, room_to_run])
        if score < settings.continuation_min_score:
            return None

        confidence = confidence_from_score(score, max_score=4)

        reasons = [
            f"Trend continuation: regime held {state.regime_candles} candles before pullback",
            f"Pullback held {state.pullback_candles} candle(s), resumed at {candle.close:.2f}",
        ]
        if shallow_pullback:
            reasons.append("Pullback stayed on the trend side of VWAP — shallow retrace")
        if resume_volume:
            reasons.append(
                f"Resumption volume confirms participation "
                f"(>= {settings.continuation_resume_volume_ratio}x average)"
            )
        if strong_regime:
            reasons.append("Regime persisted well beyond the minimum arming window")
        if room_to_run:
            reasons.append("Sufficient room to the next opposing structural level")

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
