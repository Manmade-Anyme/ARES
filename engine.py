from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, time, timedelta
from statistics import mean
from typing import Optional, List, Dict, Any

from models import OHLCVCandle, ATMStrikes, AresSignal, ResistanceLevel, Direction, SetupType, OIWallBias, OIWallEntryDecision
from config import settings
from oi_watch_context import IST, normalize_ist_timestamp, parse_ist_time as _parse_ist_time
from detectors.breakout import FailedBreakoutDetector
from detectors.oi_wall import OIWallDetector
from detectors.oi_wall_entry import (
    OIWallEntryFilter,
    evaluate_oi_wall_continuation,
    is_extended_oi_wall_entry,
)
from detectors.exhaustion import ExhaustionDetector
from detectors.continuation import TrendContinuationDetector
from detectors.iv_breakout import IVBreakoutDetector
from detectors.trend_expansion import TrendExpansionDetector
from iv_option_gate import ContractHistoryTracker, evaluate_iv_option_gate
from thin_liquidity_gate import ThinLiquidityTracker
from options_math import _calculate_entry_limit, _chain_spot_stale, _select_contract
from ml_signal.calibration_policy import DEFAULT_DETECTOR_CALIBRATION_POLICY

logger = logging.getLogger(__name__)


def _candle_ist_time(ts: datetime) -> time:
    """Return IST wall-clock time for naive (assumed IST) or timezone-aware candle timestamps."""
    return normalize_ist_timestamp(ts).time()



def apply_per_type_levels(signal: AresSignal, settings, levels=None) -> None:
    """Set the per-setup-type SL/T1/T2 for a signal in place (TASK-185).

    This is the single source of truth for a signal's trade levels — detectors
    no longer compute them. Keyed by setup type from the active profile:
      * SL and T1 are fixed absolute distances from the trigger price.
      * T2 is the nearest structural support/resistance (from ``levels``) that
        lies beyond T1 in the trade's favourable direction; when no such level
        exists it falls back to the per-type distance.
    Signals with detector-owned dynamic levels, plus unknown/unconfigured setup
    types, are left untouched.
    """
    if signal.use_detector_levels:
        return
    lv = settings.per_type_levels.get(signal.setup_type.value)
    if lv is None:
        return
    entry = signal.trigger_price
    sign = 1 if signal.direction == Direction.BULLISH else -1
    signal.stop_loss = entry - sign * lv.stop_pts
    signal.target_1 = entry + sign * lv.target_1_pts
    min_t2_gap = min(
        float(getattr(settings, "structural_target_min_distance_pts", 20.0)),
        max(1.0, float(lv.target_2_fallback_pts) - float(lv.target_1_pts)),
    )
    signal.target_2 = _resolve_target_2(entry, sign, signal.target_1, lv, levels, min_t2_gap=min_t2_gap)


def _resolve_target_2(entry, sign, target_1, lv, levels, min_t2_gap: float = 0.0):
    """T2 = nearest structural level meaningfully beyond T1 (favourable side),
    else per-type fallback distance from entry."""
    beyond = [
        lvl.price
        for lvl in (levels or [])
        if (lvl.price - target_1) * sign >= min_t2_gap - 1e-9 and (lvl.price - target_1) * sign > 0
    ]
    if beyond:
        return min(beyond, key=lambda p: (p - target_1) * sign)
    return entry + sign * lv.target_2_fallback_pts








class AresEngine:
    """
    AresEngine orchestrates the core ARES detectors on every cycle tick.
    
    It maintains rolling buffers for volume and IV, and strictly enforces a signal cooldown
    period to prevent spam during choppy market conditions.
    
    It operates completely standalone.
    """

    def __init__(self, calibration_policy=DEFAULT_DETECTOR_CALIBRATION_POLICY):
        """
        Initialize the detectors and rolling buffers.
        """
        self.breakout_detector = FailedBreakoutDetector(calibration_policy=calibration_policy)
        self.oi_wall_detector = OIWallDetector(calibration_policy=calibration_policy)
        self.oi_wall_filter = OIWallEntryFilter()
        self.continuation_detector = TrendContinuationDetector(calibration_policy=calibration_policy)
        self.trend_expansion_detector = TrendExpansionDetector(calibration_policy=calibration_policy)
        self.iv_breakout_detector = IVBreakoutDetector(calibration_policy=calibration_policy)
        self.exhaustion_detector = ExhaustionDetector(calibration_policy=calibration_policy)
        
        self.candle_buffer: deque = deque(maxlen=settings.candle_buffer_size)
        self.iv_buffer: deque = deque(maxlen=settings.iv_buffer_size)

        self.last_signal_time: Optional[datetime] = None
        self._latest_oi_wall_context: Optional[Dict[str, Any]] = None
        self._oi_wall_session_date = None
        self.iv_option_tracker = ContractHistoryTracker()
        self._latest_iv_gate_result: Optional[Dict[str, Any]] = None
        self.thin_liquidity_tracker = ThinLiquidityTracker(
            baseline_days=getattr(settings, "thin_liquidity_baseline_days", 10)
        )
        self._latest_thin_liquidity_result: Optional[Dict[str, Any]] = None

    @property
    def latest_iv_gate_result(self) -> Optional[Dict[str, Any]]:
        """Latest serialized IV & option responsiveness gate outcome for ML audit."""
        return self._latest_iv_gate_result

    @property
    def latest_thin_liquidity_result(self) -> Optional[Dict[str, Any]]:
        """Latest serialized thin-liquidity volume gate outcome for audit."""
        return self._latest_thin_liquidity_result

    @property
    def latest_oi_wall_context(self) -> Optional[Dict[str, Any]]:
        """Latest serialized OI wall context for ML collector and audit."""
        return self._latest_oi_wall_context

    @property
    def latest_watchlist_event(self) -> Optional[OIWallBias]:
        """Undelivered watchlist event while an OI wall remains RETEST_READY."""
        return self.oi_wall_filter.latest_watchlist_event

    @property
    def latest_expired_decision(self) -> Optional[OIWallEntryDecision]:
        """Latest decision that has expired/invalidated."""
        return self.oi_wall_filter.latest_expired_decision

    @property
    def latest_expired_oi_wall_context(self) -> Optional[Dict[str, Any]]:
        """Latest serialized telemetry for a decision expired during replacement or transition."""
        if self.oi_wall_filter.latest_expired_decision:
            return self.oi_wall_filter.latest_expired_decision.telemetry.to_dict()
        return None

    def _release_terminal_oi_wall(self, decision: OIWallEntryDecision) -> None:
        """Keep detector priority aligned with terminal filter decisions."""
        if decision.status in ("CONSUMED", "EXPIRED"):
            self.oi_wall_detector.release_terminal_wall(decision.wall_key)

    def _release_suppressed_detector_quota(self, signal: AresSignal) -> None:
        """Release detector daily quotas when an engine gate vetoes emission."""
        if signal.setup_type == SetupType.IV_GATED_BREAKOUT:
            self.iv_breakout_detector.fired_today = False
        elif signal.setup_type in (
            SetupType.TREND_EXPANSION_RECLAIM,
            SetupType.TREND_EXPANSION_BREAKOUT,
        ):
            self.trend_expansion_detector._trades_today = max(
                0, self.trend_expansion_detector._trades_today - 1
            )

    def _sync_oi_wall_interaction(self, decision: OIWallEntryDecision) -> None:
        """Keep detector priority informed of confirmed filter interaction state."""
        if decision.status in ("INTERACTED", "RETEST_READY", "QUALIFIED"):
            self.oi_wall_detector.register_interaction(decision.wall_key)


    def tick(
        self,
        candle: OHLCVCandle,
        full_chain: List[Dict[str, Any]],
        atm: ATMStrikes,
        iv_change_pct: Optional[float] = None,
        levels: List[ResistanceLevel] = None,
        pdh: Optional[float] = None,
        pdl: Optional[float] = None,
        pdc: Optional[float] = None,
    ) -> Optional[AresSignal]:
        """
        Process a single tick of data through the detection pipeline.

        Priority Order Rationale:
        1. OI Wall Rejection (High Precision, structural support/resistance)
        2. Failed Breakout (High Precision, stateful tracking)
        3. Gated Trend Expansion (trend-aligned regime breakout and reclaim)
        4. Trend Continuation (trend-aligned, TASK-177)
        5. Exhaustion Reversal (Medium Precision, volume/price extreme)

        Higher confidence setups are checked first. If a signal is found, the
        evaluation short-circuits and returns.

        Args:
            candle: The latest closed OHLCV candle.
            full_chain: The complete NIFTY option chain from OIFetcher.
            atm: The ATM strikes context including spot price and ATM IV/OI.
            iv_change_pct: Optional percentage change in ATM Implied Volatility.
            levels: A list of ResistanceLevel objects (structural levels + OI walls) used for target calculation.
            pdh: Previous day high, used by the trend-continuation detector's
                regime rule. Optional — the detector no-ops without it.
            pdl: Previous day low, used by the trend-continuation detector's
                regime rule. Optional — the detector no-ops without it.
            pdc: Previous day close, required by the trend-expansion regime gate.
                Optional — the detector remains dormant when it is unavailable.

        Returns:
            An AresSignal if a detector triggers and cooldown is clear, otherwise None.
        """
        self._latest_iv_gate_result = None
        self._latest_thin_liquidity_result = None
        candle_date = candle.timestamp.date()
        if self._oi_wall_session_date is None:
            self._oi_wall_session_date = candle_date
        elif candle_date != self._oi_wall_session_date:
            self.oi_wall_detector.release_terminal_wall(self.oi_wall_detector.current_wall_key)
            self.oi_wall_filter.reset_session(candle)
            self._latest_oi_wall_context = None
            self._oi_wall_session_date = candle_date

        levels = levels or []
        # 1. Update buffers
        self.candle_buffer.append(candle)
        if atm and atm.ce and atm.ce.iv is not None:
            self.iv_buffer.append(atm.ce.iv)
        if getattr(settings, "iv_breakout_enabled", True) and isinstance(candle, OHLCVCandle):
            self.iv_breakout_detector.observe(
                candle=candle,
                iv_current=atm.ce.iv if (atm and atm.ce) else None,
                strike=atm.ce.strike if (atm and atm.ce) else None,
            )
        if isinstance(candle, OHLCVCandle):
            self.iv_option_tracker.observe(
                timestamp=candle.timestamp,
                spot=atm.spot_price if atm else candle.close,
                full_chain=full_chain,
                atm=atm,
            )
            self.thin_liquidity_tracker.observe(candle.timestamp, candle.volume)

        # 2. Cooldown state measured against candle time so historical replays
        # and slow polls obey bar timing. Evaluated here, applied at step 5a.
        candle_ts = (
            normalize_ist_timestamp(candle.timestamp).replace(second=0, microsecond=0)
            if isinstance(getattr(candle, "timestamp", None), datetime)
            else datetime.now(IST).replace(second=0, microsecond=0)
        )
        in_cooldown = (
            isinstance(self.last_signal_time, datetime)
            and (candle_ts - normalize_ist_timestamp(self.last_signal_time))
            < timedelta(minutes=settings.signal_cooldown_minutes)
        )

        # 3. Calculate average volume
        if len(self.candle_buffer) > 0:
            avg_volume = mean([c.volume for c in self.candle_buffer])
        else:
            avg_volume = float(candle.volume)

        # 4. Get previous IV
        if len(self.iv_buffer) >= 2:
            iv_prev = self.iv_buffer[-2]
        elif len(self.iv_buffer) == 1:
            iv_prev = self.iv_buffer[-1]
        else:
            iv_prev = None

        # 5a. Advance the stateful OI wall detector and entry filter on EVERY candle (TASK-073).
        # It updates persistence, tracking, and qualification regardless of cooldown
        # or detector priority. Only signal emission is gated below.
        oi_wall_bias = self.oi_wall_detector.update(
            spot=atm.spot_price,
            full_chain=full_chain,
            candle=candle,
            levels=levels,
        )
        pb_contract_key = None
        pb_option_premium = None
        pb_option_entry_limit = None
        if isinstance(oi_wall_bias, OIWallBias) and self.oi_wall_filter.state == "PENDING_PULLBACK":
            pb_contract_key, pb_option_premium, pb_option_entry_limit = self._resolve_oi_wall_contract_quote(
                oi_wall_bias.direction, candle.close, candle.timestamp, full_chain,
            )
        if isinstance(oi_wall_bias, OIWallBias):
            update_kwargs = (
                {
                    "contract_key": pb_contract_key,
                    "option_premium": pb_option_premium,
                    "option_entry_limit": pb_option_entry_limit,
                    "in_cooldown": in_cooldown,
                }
                if self.oi_wall_filter.state == "PENDING_PULLBACK"
                else {}
            )
            oi_wall_decision = self.oi_wall_filter.update(
                bias=oi_wall_bias,
                candle=candle,
                levels=levels,
                **update_kwargs,
            )
            ctx = (
                oi_wall_decision.telemetry.to_dict()
                if oi_wall_decision.status != "NO_WALL"
                else None
            )
            if self.oi_wall_filter.latest_expired_decision is not None:
                expired_dict = self.oi_wall_filter.latest_expired_decision.telemetry.to_dict()
                if ctx is not None:
                    ctx.setdefault("expired_wall", expired_dict)
                else:
                    ctx = expired_dict
            self._latest_oi_wall_context = ctx

            oi_wall_candidate: Optional[AresSignal] = None
            if oi_wall_decision.status == "QUALIFIED":
                oi_wall_candidate = self.oi_wall_detector.build_signal(
                    decision=oi_wall_decision,
                    candle=candle,
                    spot=atm.spot_price,
                    levels=levels,
                )
        else:
            oi_wall_decision = self.oi_wall_filter.update(
                bias=None,
                candle=candle,
                levels=levels,
                no_bias_reason=self.oi_wall_detector.last_no_wall_reason,
            )
            self._latest_oi_wall_context = (
                oi_wall_decision.telemetry.to_dict()
                if oi_wall_decision.status != "NO_WALL"
                else None
            )
            oi_wall_candidate = oi_wall_bias

        self._sync_oi_wall_interaction(oi_wall_decision)
        self._release_terminal_oi_wall(oi_wall_decision)

        earliest_time = _parse_ist_time(getattr(settings, "signal_earliest_entry_time_ist", "09:30"))
        if (
            earliest_time is not None
            and isinstance(candle.timestamp, datetime)
            and _candle_ist_time(candle.timestamp) < earliest_time
        ):
            self._warm_detectors_without_signal(
                candle=candle,
                avg_volume=avg_volume,
                iv_change_pct=iv_change_pct,
                atm=atm,
                levels=levels,
                pdh=pdh,
                pdl=pdl,
                pdc=pdc,
            )
            if oi_wall_decision.status == "QUALIFIED":
                ack = self.oi_wall_filter.acknowledge(oi_wall_decision, "SUPPRESSED_BY_OPENING_FILTER")
                self._release_terminal_oi_wall(ack)
                self._latest_oi_wall_context = ack.telemetry.to_dict()
            return None

        if in_cooldown:
            self._warm_detectors_without_signal(
                candle=candle,
                avg_volume=avg_volume,
                iv_change_pct=iv_change_pct,
                atm=atm,
                levels=levels,
                pdh=pdh,
                pdl=pdl,
                pdc=pdc,
            )
            if oi_wall_decision.status == "QUALIFIED":
                ack = self.oi_wall_filter.acknowledge(oi_wall_decision, "SUPPRESSED_BY_COOLDOWN")
                self._release_terminal_oi_wall(ack)
                self._latest_oi_wall_context = ack.telemetry.to_dict()
            return None

        # 5a-ii. Adaptive entry gate for extended OI wall rejections (non-pullback-confirmed only).
        if (
            oi_wall_candidate is not None
            and oi_wall_decision.status == "QUALIFIED"
            and oi_wall_decision.bias is not None
            and not getattr(self.oi_wall_filter, "last_pullback_confirmed", False)
        ):
            cand_spot = (
                float(oi_wall_decision.trigger_price)
                if oi_wall_decision.trigger_price is not None
                else float(candle.close)
            )
            wall_strike = float(oi_wall_decision.bias.wall_strike)
            wall_dist = abs(cand_spot - wall_strike)
            candle_body = abs(float(candle.close) - float(candle.open))
            if not is_extended_oi_wall_entry(cand_spot, wall_strike, candle, settings):
                logger.info(
                    "OI_WALL_ENTRY_NORMAL wall=%s spot=%.2f dist=%.2f body=%.2f",
                    oi_wall_decision.wall_key, cand_spot, wall_dist, candle_body,
                )
            else:
                cont = evaluate_oi_wall_continuation(
                    direction=oi_wall_decision.bias.direction,
                    candidate_spot=cand_spot,
                    timestamp=candle.timestamp,
                    candles=list(self.candle_buffer),
                    full_chain=full_chain,
                    atm=atm,
                    tracker=self.iv_option_tracker,
                    levels=levels,
                    config=settings,
                )
                c_key, c_prem, c_limit = self._resolve_oi_wall_contract_quote(
                    oi_wall_decision.bias.direction, cand_spot, candle.timestamp, full_chain,
                )
                if cont.allowed and c_limit is not None:
                    logger.info(
                        "OI_WALL_ENTRY_MOMENTUM_OVERRIDE wall=%s spot=%.2f dist=%.2f body=%.2f metrics=%s",
                        oi_wall_decision.wall_key, cand_spot, wall_dist, candle_body, cont.metrics,
                    )
                else:
                    ack = self.oi_wall_filter.enter_pending_pullback(
                        oi_wall_decision,
                        candle,
                        contract_key=c_key,
                        option_premium=c_prem,
                        option_entry_limit=c_limit,
                        reason=(f"Extended entry awaiting pullback ({cont.reason})" if c_limit is not None
                                else "Extended entry missing fresh option quote"),
                    )
                    self._latest_oi_wall_context = ack.telemetry.to_dict()
                    oi_wall_decision = ack
                    oi_wall_candidate = None

        # 5. Run detectors in priority order (always advance breakout state to avoid clock drift)
        breakout_signal = self.breakout_detector.update(
            candle=candle,
            avg_volume=avg_volume,
            iv_change_pct=iv_change_pct,
            atm_ce_oi=atm.ce.oi if (atm and atm.ce) else None,
            atm_ce_oi_prev=atm.ce.oi_prev if (atm and atm.ce) else None,
            atm_pe_oi=atm.pe.oi if (atm and atm.pe) else None,
            atm_pe_oi_prev=atm.pe.oi_prev if (atm and atm.pe) else None,
            levels=levels,
        )

        trend_expansion_signal = self.trend_expansion_detector.update(
            candle=candle,
            pdc=pdc,
            pdl=pdl,
            levels=levels,
            allow_signal=not oi_wall_candidate and not breakout_signal,
            iv_current=atm.ce.iv if (atm and atm.ce) else None,
            strike=atm.ce.strike if (atm and atm.ce) else None,
        ) if settings.trend_expansion_enabled and isinstance(candle, OHLCVCandle) else None

        continuation_signal = None
        iv_breakout_signal = None
        exhaustion_signal = None

        if oi_wall_candidate:
            signal = oi_wall_candidate
        elif breakout_signal:
            signal = breakout_signal
        elif trend_expansion_signal:
            signal = trend_expansion_signal
        else:
            continuation_signal = (
                self.continuation_detector.update(
                    candle=candle,
                    avg_volume=avg_volume,
                    levels=levels,
                    pdh=pdh,
                    pdl=pdl,
                )
                if settings.continuation_enabled
                else None
            )
            if (
                continuation_signal is None
                and getattr(settings, "iv_breakout_enabled", True)
                and isinstance(candle, OHLCVCandle)
            ):
                iv_breakout_signal = self.iv_breakout_detector.update(
                    candle=candle,
                    avg_volume=avg_volume,
                    iv_current=atm.ce.iv if (atm and atm.ce) else None,
                    levels=levels,
                    strike=atm.ce.strike if (atm and atm.ce) else None,
                )
            if continuation_signal is None and iv_breakout_signal is None:
                exhaustion_signal = self.exhaustion_detector.update(
                    candle=candle,
                    iv_current=atm.ce.iv if (atm and atm.ce) else None,
                    iv_prev=iv_prev,
                    levels=levels,
                )
            signal = continuation_signal or iv_breakout_signal or exhaustion_signal

        # Advance multi-candle detector state on bars preempted by a higher-priority signal.
        preempted_before_continuation = bool(
            oi_wall_candidate or breakout_signal or trend_expansion_signal
        )
        if preempted_before_continuation and settings.continuation_enabled:
            self.continuation_detector.observe(
                candle=candle,
                levels=levels,
                pdh=pdh,
                pdl=pdl,
            )
        if (
            preempted_before_continuation
            or continuation_signal is not None
            or iv_breakout_signal is not None
        ):
            self.exhaustion_detector.observe(candle)

        # 5b. Per-setup-type SL/T1/T2 policy (TASK-185).
        if signal:
            apply_per_type_levels(signal, settings, levels)

        if signal:
            # Risk:Reward Gate (reject setups whose risk to SL exceeds reward to T1)
            risk = abs(signal.trigger_price - signal.stop_loss)
            reward = abs(signal.target_1 - signal.trigger_price)
            # Degenerate SL placement (zero/negative risk) is always rejected
            if risk <= 0 or (reward / risk) < settings.min_rr_ratio:
                rr = (reward / risk) if risk > 0 else 0.0
                print(f"[-] AresEngine: Suppressing {signal.setup_type.value} ({signal.direction.value}) signal. Reason: R:R {rr:.2f} below minimum {settings.min_rr_ratio:.2f} (risk {risk:.1f} pts vs reward {reward:.1f} pts).")
                if signal.setup_type == SetupType.OI_WALL_REJECTION and oi_wall_decision.status == "QUALIFIED":
                    ack = self.oi_wall_filter.acknowledge(oi_wall_decision, "REJECTED_BY_RR")
                    self._release_terminal_oi_wall(ack)
                    self._latest_oi_wall_context = ack.telemetry.to_dict()
                self._release_suppressed_detector_quota(signal)
                signal = None

        # 6a. Last-Point Real-Time IV & Option Responsiveness Gate (TASK-20261215b).
        if signal and getattr(settings, "iv_option_gate_enabled", True):
            gate_res = evaluate_iv_option_gate(
                signal=signal,
                full_chain=full_chain,
                atm=atm,
                tracker=self.iv_option_tracker,
                config=settings,
            )
            self._latest_iv_gate_result = gate_res.to_dict()
            if not gate_res.allowed:
                print(
                    f"[-] AresEngine: Suppressing {signal.setup_type.value} ({signal.direction.value}) "
                    f"signal. Reason: [IV_GATE:{gate_res.reason_code}] {gate_res.summary}"
                )
                if signal.setup_type == SetupType.OI_WALL_REJECTION and oi_wall_decision.status == "QUALIFIED":
                    ack = self.oi_wall_filter.acknowledge(oi_wall_decision, "REJECTED_BY_IV_GATE")
                    self._release_terminal_oi_wall(ack)
                    self._latest_oi_wall_context = ack.telemetry.to_dict()
                self._release_suppressed_detector_quota(signal)
                signal = None
            else:
                signal.market_context["iv_option_gate"] = gate_res.to_dict()
                if gate_res.reason_code in ("IV_SUDDEN_REBOUND_OVERRIDE", "OPTION_RESPONSIVE_OVERRIDE"):
                    signal.reasons.append(f"IV Gate confirmed ({gate_res.reason_code}): {gate_res.summary}")

        # 6a-ii. Thin-Liquidity Volume Gate (TASK-20270101).
        # Runs for every setup reaching the common entry gate right after IV gate.
        if signal and isinstance(candle, OHLCVCandle) and getattr(settings, "thin_liquidity_gate_enabled", True):
            tl_res = self.thin_liquidity_tracker.evaluate(candle.timestamp, config=settings)
            self._latest_thin_liquidity_result = tl_res.to_dict()
            if not tl_res.allowed:
                print(
                    f"[-] AresEngine: Suppressing {signal.setup_type.value} ({signal.direction.value}) "
                    f"signal. Reason: [THIN_LIQUIDITY_GATE:{tl_res.reason_code}] {tl_res.summary}"
                )
                if signal.setup_type == SetupType.OI_WALL_REJECTION and oi_wall_decision.status == "QUALIFIED":
                    ack = self.oi_wall_filter.acknowledge(oi_wall_decision, "REJECTED_BY_THIN_LIQUIDITY")
                    self._release_terminal_oi_wall(ack)
                    self._latest_oi_wall_context = ack.telemetry.to_dict()
                self._release_suppressed_detector_quota(signal)
                signal = None
            else:
                signal.market_context["thin_liquidity_gate"] = tl_res.to_dict()
                if tl_res.reason_code == "RECENT_VOLUME_RECOVERY":
                    signal.reasons.append(f"Thin-liquidity override ({tl_res.reason_code}): {tl_res.summary}")

        # Acknowledge emission for OI wall setup
        if signal and signal.setup_type == SetupType.OI_WALL_REJECTION and oi_wall_decision.status == "QUALIFIED":
            ack = self.oi_wall_filter.acknowledge(oi_wall_decision, "EMITTED")
            self._release_terminal_oi_wall(ack)
            self._latest_oi_wall_context = ack.telemetry.to_dict()
            signal.oi_wall_context = ack.telemetry.to_dict()

        # 6b. Flat-market annotation (TASK-182 follow-up).
        if signal:
            window = settings.speed_filter_window_candles
            if len(self.candle_buffer) >= window:
                recent = list(self.candle_buffer)[-window:]
                rolling_range = max(c.high for c in recent) - min(c.low for c in recent)
                if rolling_range < settings.speed_filter_min_range_pts:
                    signal.reasons.append(
                        f"Price is FLAT — market moving under "
                        f"{int(settings.speed_filter_min_range_pts)} points "
                        f"(last {window}-candle range: {rolling_range:.1f} pts)"
                    )

        # 7. Stamp execution eligibility and set cooldown if a signal fired.
        if signal:
            executable_setups = getattr(
                settings,
                "executable_setup_types",
                ("OI_WALL_REJECTION", "TREND_CONTINUATION"),
            )
            per_setup_flag = {
                SetupType.FAILED_BREAKOUT: "failed_breakout_execution_eligible",
                SetupType.EXHAUSTION_REVERSAL: "exhaustion_execution_eligible",
                SetupType.IV_GATED_BREAKOUT: "iv_breakout_execution_eligible",
                SetupType.TREND_EXPANSION_RECLAIM: "trend_expansion_execution_eligible",
                SetupType.TREND_EXPANSION_BREAKOUT: "trend_expansion_execution_eligible",
            }.get(signal.setup_type)
            not_manual = signal.market_context.get("signal_mode") != "MANUAL_SIGNAL_REFERENCE"
            if per_setup_flag is not None:
                is_eligible = bool(getattr(settings, per_setup_flag, False)) and not_manual
            else:
                is_eligible = (
                    signal.setup_type.value in executable_setups
                    and not_manual
                    and signal.market_context.get("execution_eligible", True) is not False
                )
            signal.market_context["execution_eligible"] = is_eligible
            self.last_signal_time = candle_ts

        # 8. Return the result
        return signal

    def _resolve_oi_wall_contract_quote(
        self,
        direction: Direction,
        spot: float,
        timestamp: datetime,
        full_chain: List[Dict[str, Any]],
    ):
        """Resolve exact contract key, sizing reference LTP, and calculated buy entry limit."""
        selected = _select_contract(
            direction.value, full_chain, as_of=timestamp, spot=spot, config=settings,
        )
        if selected is None:
            return None, None, None
        row, strike, opt_type, ref_premium, _greeks, _sec_id = selected
        expiry = str(row.get("expiry_date") or "").strip()
        if not expiry:
            return None, None, None
        key = (expiry, int(strike), str(opt_type).upper())
        # A substituted candle close would make the drift test pass by construction.
        if row.get("spot_from_chain") is False:
            return key, None, None
        levels = settings.per_type_levels.get(SetupType.OI_WALL_REJECTION.value)
        if levels is None:
            return key, None, None
        bullish = direction == Direction.BULLISH
        sign = 1 if bullish else -1
        if _chain_spot_stale(
            row.get("underlying_spot"), spot, spot - sign * levels.stop_pts,
            spot + sign * levels.target_1_pts, bullish,
        ):
            return key, None, None
        side = str(opt_type).lower()
        entry_limit = _calculate_entry_limit(
            float(ref_premium), row.get(f"{side}_ask"), float(settings.options_slippage_buffer_pts),
        )
        if entry_limit is None:
            return None, None, None
        return key, float(ref_premium), float(entry_limit)

    def _warm_detectors_without_signal(
        self,
        *,
        candle: OHLCVCandle,
        avg_volume: float,
        iv_change_pct: Optional[float],
        atm: ATMStrikes,
        levels: List[ResistanceLevel],
        pdh: Optional[float],
        pdl: Optional[float],
        pdc: Optional[float],
    ) -> None:
        """Advance detector buffers and state during warmup/cooldown without emitting."""
        self.breakout_detector.update(
            candle=candle,
            avg_volume=avg_volume,
            iv_change_pct=iv_change_pct,
            atm_ce_oi=atm.ce.oi if (atm and atm.ce) else None,
            atm_ce_oi_prev=atm.ce.oi_prev if (atm and atm.ce) else None,
            atm_pe_oi=atm.pe.oi if (atm and atm.pe) else None,
            atm_pe_oi_prev=atm.pe.oi_prev if (atm and atm.pe) else None,
            levels=levels,
        )
        if settings.trend_expansion_enabled and isinstance(candle, OHLCVCandle):
            self.trend_expansion_detector.update(
                candle=candle,
                pdc=pdc,
                pdl=pdl,
                levels=levels,
                allow_signal=False,
                iv_current=atm.ce.iv if (atm and atm.ce) else None,
                strike=atm.ce.strike if (atm and atm.ce) else None,
            )
        if settings.continuation_enabled:
            self.continuation_detector.observe(
                candle=candle,
                levels=levels,
                pdh=pdh,
                pdl=pdl,
            )
        self.exhaustion_detector.observe(candle)
