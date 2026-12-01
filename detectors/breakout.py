from dataclasses import dataclass
from datetime import datetime, time
from math import isfinite
from typing import Optional, List, Any

from models import OHLCVCandle, ResistanceLevel, AresSignal, SetupType, Direction, confidence_from_score
from config import settings
from oi_watch_context import IST


def _parse_ist_time(value: Any) -> Optional[time]:
    """Parse HH:MM config string into a datetime.time, or None when invalid."""
    if not isinstance(value, str) or ":" not in value:
        return None
    parts = value.strip().split(":", 1)
    try:
        return time(int(parts[0]), int(parts[1]))
    except (TypeError, ValueError):
        return None


@dataclass
class BreakoutState:
    """
    Holds the state of an active breakout event that is currently being monitored
    for potential failure.
    """
    level: float
    source: str
    breakout_candle: OHLCVCandle
    breakout_time: datetime
    candles_since: int = 0


class FailedBreakoutDetector:
    """
    FailedBreakoutDetector identifies "Failed Breakout" setups.
    
    A failed breakout occurs when the price forcefully crosses a significant support or
    resistance level, but then fails to hold that direction and closes back across the level.
    This detector tracks the active breakout and scores the failure based on volume,
    implied volatility (IV) crush, and whether option writers (OI) held their positions.
    
    Crucially, this detector is fully bidirectional, handling both upward breakouts
    (looking at CE OI) and downward breakdowns (looking at PE OI).
    """

    def __init__(self, calibration_policy=None):
        """Initialize the detector with no active breakout."""
        self.active: Optional[BreakoutState] = None
        self.calibration_policy = calibration_policy

    def update(
        self,
        candle: OHLCVCandle,
        avg_volume: float,
        iv_change_pct: Optional[float] = None,
        atm_ce_oi: Optional[int] = None,
        atm_ce_oi_prev: Optional[int] = None,
        atm_pe_oi: Optional[int] = None,
        atm_pe_oi_prev: Optional[int] = None,
        levels: Optional[List[ResistanceLevel]] = None
    ) -> Optional[AresSignal]:
        """
        Evaluate the latest candle against the support/resistance levels to detect
        or monitor a breakout state.
        
        Args:
            candle: The latest closed 1-minute OHLCV candle.
            avg_volume: A rolling average volume to evaluate volume strength.
            iv_change_pct: Optional percentage change in ATM Implied Volatility.
            atm_ce_oi: Current Open Interest for the ATM Call option.
            atm_ce_oi_prev: Previous Open Interest for the ATM Call option.
            atm_pe_oi: Current Open Interest for the ATM Put option.
            atm_pe_oi_prev: Previous Open Interest for the ATM Put option.
            levels: Current key structural support and resistance levels.
            
        Returns:
            An AresSignal object if a high-confidence failed breakout is detected, otherwise None.
        """
        # Step 1: If no active breakout, scan for a new level cross
        if not self.active:
            min_excursion = getattr(settings, "breakout_min_excursion_pts", 3.0)
            for lvl in levels:
                # Crossed above resistance with real level clearance
                crossed_above = (
                    candle.open < lvl.price
                    and candle.close > lvl.price
                    and (candle.close - lvl.price) >= min_excursion
                )
                # Crossed below support with real level clearance
                crossed_below = (
                    candle.open > lvl.price
                    and candle.close < lvl.price
                    and (lvl.price - candle.close) >= min_excursion
                )
                
                if crossed_above or crossed_below:
                    self.active = BreakoutState(
                        level=lvl.price,
                        source=lvl.source,
                        breakout_candle=candle,
                        breakout_time=candle.timestamp
                    )
                    return None
            return None

        # Step 2: Monitor active breakout
        self.active.candles_since += 1
        
        if self.active.candles_since > settings.breakout_confirmation_candles:
            # Price held the breakout long enough; it's a real breakout, not a failure.
            self.active = None
            return None

        # Step 3: Score failure conditions
        was_upward = self.active.breakout_candle.close > self.active.level
        
        # Check bidirectional conditions appropriately
        if was_upward:
            closed_back = candle.close < self.active.level
            reversal_body_aligned = candle.close < candle.open
            writers_holding = (atm_ce_oi >= atm_ce_oi_prev) if (atm_ce_oi is not None and atm_ce_oi_prev is not None) else False
            direction = Direction.BEARISH
            oi_change = (
                ((atm_ce_oi - atm_ce_oi_prev) / atm_ce_oi_prev * 100.0)
                if (atm_ce_oi is not None and atm_ce_oi_prev is not None and atm_ce_oi_prev > 0)
                else 0.0
            )
            deep_close = (self.active.level - candle.close) >= settings.breakout_deep_close_pts
        else:
            closed_back = candle.close > self.active.level
            reversal_body_aligned = candle.close > candle.open
            writers_holding = (atm_pe_oi >= atm_pe_oi_prev) if (atm_pe_oi is not None and atm_pe_oi_prev is not None) else False
            direction = Direction.BULLISH
            oi_change = (
                ((atm_pe_oi - atm_pe_oi_prev) / atm_pe_oi_prev * 100.0)
                if (atm_pe_oi is not None and atm_pe_oi_prev is not None and atm_pe_oi_prev > 0)
                else 0.0
            )
            deep_close = (candle.close - self.active.level) >= settings.breakout_deep_close_pts

        iv_falling = (
            isinstance(iv_change_pct, (int, float))
            and not isinstance(iv_change_pct, bool)
            and isfinite(iv_change_pct)
            and iv_change_pct < 0
        )
        if closed_back and iv_falling:
            self.active = None
            return None

        if closed_back and not reversal_body_aligned:
            self.active = None
            return None

        vwap = getattr(candle, "vwap", 0.0)
        if (
            closed_back
            and isinstance(vwap, (int, float))
            and not isinstance(vwap, bool)
            and isfinite(vwap)
            and vwap > 0
        ):
            max_counter_vwap = getattr(settings, "breakout_max_counter_vwap_pts", 25.0)
            if direction == Direction.BEARISH and (candle.close - vwap) > max_counter_vwap:
                self.active = None
                return None
            if direction == Direction.BULLISH and (vwap - candle.close) > max_counter_vwap:
                self.active = None
                return None

        if closed_back and isinstance(candle.timestamp, datetime) and candle.timestamp.tzinfo is not None:
            earliest_time = _parse_ist_time(getattr(settings, "breakout_earliest_signal_ist", "09:45"))
            local_time = candle.timestamp.astimezone(IST).time()
            if earliest_time is not None and time(9, 15) <= local_time < earliest_time:
                self.active = None
                return None

        weak_volume = self.active.breakout_candle.volume < (avg_volume * settings.breakout_weak_volume_ratio)
        writers_active = oi_change >= settings.breakout_writers_active_min_pct

        # IV is a hard veto, not a score; retain the four-point confidence scale
        # so the existing MEDIUM/HIGH thresholds do not shift.
        # Score is the sum of the remaining True conditions (scale of 0 to 3).
        # closed_back is deliberately NOT scored (TASK-172, audit item 8): it is
        # the mandatory gate below, so counting it inflated every failure by a
        # free point and let "closed back + one coin-flip" fire a signal.
        # writers_holding is also NOT scored (TASK-174): OI merely holding
        # (including zero change) is satisfied by noise, and growth past the
        # writers_active threshold implies holding anyway — scoring both awarded
        # two points for a single OI reading. It survives as a reason string.
        score = sum([weak_volume, writers_active, deep_close])

        # If it closed back and meets the minimum failure score, trigger the signal
        if closed_back and score >= settings.breakout_failure_min_score:
            signal = self._build_signal(
                candle=candle,
                level=self.active.level,
                direction=direction,
                score=score,
                weak_vol=weak_volume,
                writers_held=writers_holding,
                writers_active=writers_active,
                deep_close=deep_close,
                levels=levels
            )
            self.active = None  # Reset state after generating signal
            return signal
            
        return None

    def _build_signal(
        self,
        candle: OHLCVCandle,
        level: float,
        direction: Direction,
        score: int,
        weak_vol: bool,
        writers_held: bool,
        writers_active: bool,
        deep_close: bool,
        levels: List[ResistanceLevel]
    ) -> AresSignal:
        """
        Constructs the final AresSignal based on the collected conditions.
        
        This method handles:
        1. Confidence scoring and reason string generation.
        2. Dynamic Target selection based on structural support/resistance.
        3. Fallback to fixed point targets if structural levels are too tight or missing.
        4. Deterministic sorting to ensure Target 1 (T1) is always the closer target,
           which is critical for the Position Manager's trailing stop logic.
        """
        confidence = confidence_from_score(score, max_score=4)

        # Dynamically build reasons
        reasons = [f"Price closed back past level {level}"]
        if weak_vol:
            reasons.append("Breakout candle volume was weak")
        if writers_held:
            reasons.append("Option writers did not cover their positions")
        if writers_active:
            reasons.append(
                f"Option writers actively defended and added positions "
                f"(>={settings.breakout_writers_active_min_pct}% OI growth)"
            )
        if deep_close:
            reasons.append(
                f"Price closed back deeply past level "
                f"(>={settings.breakout_deep_close_pts} points)"
            )
            
        # SL / T1 / T2 are assigned centrally by the engine per setup type
        # (TASK-185, apply_per_type_levels). Detectors only classify direction.
        option_type = "PE" if direction == Direction.BEARISH else "CE"

        # Calculate entry zone (+/- setting points around the close)
        entry_zone = (candle.close - settings.entry_zone_offset_pts, candle.close + settings.entry_zone_offset_pts)

        # Strike should be rounded to the nearest configured interval (e.g., 50)
        strike_to_trade = int(round(candle.close / settings.strike_interval) * settings.strike_interval)

        signal = AresSignal(
            setup_type=SetupType.FAILED_BREAKOUT,
            direction=direction,
            trigger_price=candle.close,
            entry_zone=entry_zone,
            stop_loss=0.0,      # set by engine.apply_per_type_levels (TASK-185)
            target_1=0.0,       # set by engine.apply_per_type_levels
            target_2=0.0,       # set by engine.apply_per_type_levels
            confidence=confidence,
            reasons=reasons,
            timestamp=candle.timestamp,
            strike_to_trade=strike_to_trade,
            option_type=option_type
        )
        signal.market_context["execution_eligible"] = bool(
            getattr(settings, "failed_breakout_execution_eligible", False)
        )
        return self.calibration_policy.apply_to_signal(signal) if self.calibration_policy else signal
