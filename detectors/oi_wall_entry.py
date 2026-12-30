import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from math import ceil, floor, isfinite
from types import SimpleNamespace
from typing import Optional, List, Dict, Any, Sequence, Set, Tuple
from models import OHLCVCandle, ResistanceLevel, Direction, OIWallBias, OIWallTelemetry, OIWallEntryDecision, OIWallWatchCancellation, OIWallWatchObservation, OIWallWatchLifecycle
from config import settings
from iv_option_gate import (
    ContractHistoryTracker,
    MIN_SPOT_MOVE_PTS,
    RESPONSIVE_OVERRIDE_CAPTURE_RATIO,
    SAMPLE_TOLERANCE_SECONDS,
    _resolve_target_contract,
    _safe_float,
    _safe_pos_float,
)
from oi_watch_context import normalize_ist_timestamp as _normalize_ist_timestamp

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OIWallContinuationResult:
    """Outcome of the three-part continuation check for extended OI wall entries."""
    allowed: bool
    momentum_ok: bool
    premium_ok: bool
    room_ok: bool
    reason: str
    metrics: Dict[str, Any]


@dataclass(frozen=True)
class PendingOIWallPullback:
    """Immutable reference snapshot for an extended candidate awaiting pullback."""
    wall_key: str
    wall_strike: float
    direction: Direction
    original_candidate_price: float
    original_distance_pts: float
    original_body_pts: float
    pullback_level: float
    contract_key: Optional[Tuple[str, int, str]]
    original_option_premium: Optional[float]
    original_entry_limit: Optional[float]
    created_timestamp: datetime
    last_evaluated_timestamp: datetime
    max_candles: int
    candles_elapsed: int = 0


def _overextended_on_stale_wall(bias: OIWallBias, candle: OHLCVCandle) -> bool:
    vwap = getattr(candle, "vwap", None)
    if not isinstance(vwap, (int, float)) or isinstance(vwap, bool) or vwap <= 0:
        return False
    extension = vwap - candle.close if bias.direction == Direction.BEARISH else candle.close - vwap
    return (
        extension > settings.oi_wall_max_favorable_vwap_extension_pts
        and (bias.wall_oi_change_pct or 0.0) < settings.oi_wall_stale_oi_change_floor_pct
    )


def is_extended_oi_wall_entry(
    candidate_spot: float,
    wall_strike: float,
    candle: OHLCVCandle,
    config: Any = None,
) -> bool:
    """Return True when entry distance or confirmation body triggers adaptive evaluation."""
    cfg = config if config is not None else settings
    max_dist = float(getattr(cfg, "oi_wall_extended_distance_pts", 16.0))
    max_body = float(getattr(cfg, "oi_wall_extended_body_pts", 8.0))
    wall_distance = abs(float(candidate_spot) - float(wall_strike))
    confirmation_body = abs(float(candle.close) - float(candle.open))
    return wall_distance >= max_dist or confirmation_body >= max_body


def _directional_efficiency_and_move(
    candles: Sequence[OHLCVCandle],
    direction: Direction,
    er_window: int,
    ext_body: Optional[float] = None,
) -> Tuple[bool, Optional[float], Optional[float], str]:
    """Reuse Kaufman-style efficiency ratio signed in trade direction over completed 1m bars."""
    sign = 1.0 if direction == Direction.BULLISH else -1.0
    needed = max(2, int(er_window)) + 1
    if not candles or len(candles) < needed:
        return False, None, None, "insufficient_candle_history"
    window = candles[-needed:]
    times = [_normalize_ist_timestamp(c.timestamp) for c in window]
    if times[0].date() != times[-1].date() or any(
        b - a != timedelta(minutes=1) for a, b in zip(times, times[1:])
    ):
        return False, None, None, "non_contiguous_momentum_history"
    window_closes = [float(c.close) for c in window]
    path = sum(abs(window_closes[i] - window_closes[i - 1]) for i in range(1, len(window_closes)))
    if not isfinite(path) or path <= 0.0:
        return False, None, None, "flat_price_path"
    signed_er = ((window_closes[-1] - window_closes[0]) * sign) / path
    move_3m = (
        (float(candles[-1].close) - float(candles[-4].close)) * sign
        if len(candles) >= 4
        else None
    )
    min_er = float(getattr(settings, "oi_wall_continuation_min_er", 0.35))
    if move_3m is None:
        return False, round(signed_er, 4), None, "insufficient_3m_history"
    if signed_er < min_er or move_3m <= 0.0:
        # Allow a decisive single-bar reversal impulse off the wall when the
        # required prior approach into the wall skews the 3m/5m window.
        min_ext_body = (
            float(ext_body)
            if ext_body is not None
            else float(getattr(settings, "oi_wall_extended_body_pts", 8.0))
        )
        last = candles[-1]
        candle_range = float(last.high) - float(last.low)
        signed_body = (float(last.close) - float(last.open)) * sign
        if (
            isfinite(candle_range)
            and candle_range > 0.0
            and signed_body >= min_ext_body
            and (signed_body / candle_range) >= 0.65
        ):
            return True, round(signed_er, 4), round(move_3m, 2), "strong_reversal_impulse"
        return False, round(signed_er, 4), round(move_3m, 2), "weak_directional_momentum"
    return True, round(signed_er, 4), round(move_3m, 2), "strong_directional_momentum"


def _option_responsiveness_for_continuation(
    direction: Direction,
    candidate_spot: float,
    timestamp: datetime,
    full_chain: Optional[Sequence[Dict[str, Any]]],
    atm: Any,
    tracker: Optional[ContractHistoryTracker],
    config: Any,
) -> Tuple[bool, Optional[float], str]:
    """Compare same-contract actual vs expected delta-adjusted premium move (fail closed)."""
    if tracker is None or not isinstance(timestamp, datetime):
        return False, None, "premium_tracker_unavailable"

    probe = SimpleNamespace(direction=direction, trigger_price=candidate_spot, timestamp=timestamp)
    resolved = _resolve_target_contract(probe, full_chain, atm, config)
    if resolved is None:
        return False, None, "contract_unresolved"

    expiry, strike, opt_type, _iv_now, ltp_now, delta_now, _vega, spot_now, _theta = resolved
    if not expiry:
        # Never risk cross-expiry comparison when expiry identity is absent.
        return False, None, "contract_expiry_missing"
    ltp_val = _safe_pos_float(ltp_now)
    spot_val = _safe_pos_float(spot_now)
    delta_val = _safe_float(delta_now)
    if ltp_val is None or spot_val is None or delta_val is None or abs(delta_val) <= 0.0:
        return False, None, "invalid_quote_or_delta"

    key = (expiry, int(strike), str(opt_type).upper())
    expected_sign = 1.0 if opt_type == "CE" else -1.0
    if (delta_val > 0.0) != (expected_sign > 0.0):
        return False, None, "delta_sign_mismatch"

    ts_norm = _normalize_ist_timestamp(timestamp)
    min_exp = float(getattr(config, "iv_gate_min_expected_d_ltp", 2.0))
    saw_valid_snapshot = False
    for lookback in (3, 5, 1):
        snap = tracker.sample_ago(key, ts_norm, lookback, tolerance_seconds=SAMPLE_TOLERANCE_SECONDS)
        if snap is None or snap.spot_from_chain is False or snap.ltp <= 0.0 or snap.spot <= 0.0:
            continue
        saw_valid_snapshot = True
        signed_d_spot = (spot_val - snap.spot) * expected_sign
        if signed_d_spot < MIN_SPOT_MOVE_PTS:
            continue
        expected_move = signed_d_spot * abs(delta_val)
        if expected_move < min_exp or expected_move <= 0.0:
            continue
        actual_move = ltp_val - snap.ltp
        if actual_move <= 0.0:
            return False, round(actual_move / expected_move, 3), "option_non_responsive"
        ratio = actual_move / expected_move
        if ratio >= RESPONSIVE_OVERRIDE_CAPTURE_RATIO:
            return True, round(ratio, 3), "option_responsive"
        return False, round(ratio, 3), "option_low_capture_ratio"

    if saw_valid_snapshot:
        return False, None, "spot_move_below_min_threshold"
    return False, None, "missing_or_stale_same_contract_history"


def _structural_room_for_continuation(
    direction: Direction,
    candidate_spot: float,
    levels: Optional[Sequence[ResistanceLevel]],
    full_chain: Optional[Sequence[Dict[str, Any]]],
    config: Any,
) -> Tuple[bool, Optional[float], str]:
    """Verify sufficient room before the nearest opposing structural level or OI wall."""
    per_type = getattr(config, "per_type_levels", None) or {}
    oiw_levels = per_type.get("OI_WALL_REJECTION")
    min_room = float(getattr(oiw_levels, "target_1_pts", 25.0))
    min_oi = float(getattr(config, "oi_wall_min_oi", 4_000_000))
    sign = 1.0 if direction == Direction.BULLISH else -1.0
    opposing_key = "pe_oi" if direction == Direction.BEARISH else "ce_oi"

    valid_levels = [
        float(lvl.price)
        for lvl in (levels or ())
        if lvl is not None and _safe_pos_float(getattr(lvl, "price", None)) is not None
    ]
    valid_chain_rows: List[Tuple[float, float]] = []
    for row in (full_chain or ()):
        if not isinstance(row, dict):
            continue
        strike_val = _safe_pos_float(row.get("strike"))
        if strike_val is None:
            continue
        ahead = (strike_val - candidate_spot) * sign
        oi_val = _safe_float(row.get(opposing_key))
        if oi_val is None or oi_val < 0.0:
            # Incomplete forward OI coverage within the required room must fail closed.
            if 0.0 < ahead < min_room:
                return False, None, "incomplete_forward_oi_coverage"
            continue
        valid_chain_rows.append((strike_val, oi_val))
    if not valid_levels and not valid_chain_rows:
        return False, None, "structural_data_unavailable"

    # An omitted strike is just as unknown as an explicit null OI value.
    step = config.strike_interval
    lower, upper = sorted((candidate_spot, candidate_spot + sign * min_room))
    first = (floor(lower / step) + 1) * step
    covered = {strike for strike, _ in valid_chain_rows}
    if any(strike not in covered for strike in range(first, ceil(upper), step)):
        return False, None, "incomplete_forward_oi_coverage"

    opposing_distances: List[float] = []
    for price in valid_levels:
        ahead = (price - candidate_spot) * sign
        if ahead > 0.0:
            opposing_distances.append(ahead)
    for strike, oi_val in valid_chain_rows:
        ahead = (strike - candidate_spot) * sign
        if ahead > 0.0 and oi_val > min_oi:
            opposing_distances.append(ahead)

    if not opposing_distances:
        return False, None, "opposing_structure_unavailable"
    nearest_room = min(opposing_distances)
    if nearest_room < min_room:
        return False, round(nearest_room, 2), "insufficient_structural_room"
    return True, round(nearest_room, 2), "sufficient_structural_room"


def evaluate_oi_wall_continuation(
    *,
    direction: Direction,
    candidate_spot: float,
    timestamp: datetime,
    candles: Sequence[OHLCVCandle],
    full_chain: Optional[Sequence[Dict[str, Any]]],
    atm: Any,
    tracker: Optional[ContractHistoryTracker],
    levels: Optional[Sequence[ResistanceLevel]],
    config: Any = None,
) -> OIWallContinuationResult:
    """Require momentum, same-contract premium responsiveness, and structural room."""
    cfg = config if config is not None else settings
    er_window = int(getattr(cfg, "oi_wall_continuation_er_window", 5))
    ext_body = float(getattr(cfg, "oi_wall_extended_body_pts", 8.0))
    mom_ok, signed_er, move_3m, mom_reason = _directional_efficiency_and_move(
        candles, direction, er_window, ext_body=ext_body
    )
    prem_ok, capture_ratio, prem_reason = _option_responsiveness_for_continuation(
        direction, candidate_spot, timestamp, full_chain, atm, tracker, cfg
    )
    room_ok, nearest_room, room_reason = _structural_room_for_continuation(
        direction, candidate_spot, levels, full_chain, cfg
    )
    allowed = bool(mom_ok and prem_ok and room_ok)
    if allowed:
        reason = "All continuation checks passed"
    else:
        failed = [
            label for ok, label in (
                (mom_ok, f"momentum:{mom_reason}"),
                (prem_ok, f"premium:{prem_reason}"),
                (room_ok, f"room:{room_reason}"),
            ) if not ok
        ]
        reason = ", ".join(failed)
    return OIWallContinuationResult(
        allowed=allowed,
        momentum_ok=mom_ok,
        premium_ok=prem_ok,
        room_ok=room_ok,
        reason=reason,
        metrics={
            "signed_er": signed_er,
            "move_3m": move_3m,
            "capture_ratio": capture_ratio,
            "nearest_room_pts": nearest_room,
            "momentum_reason": mom_reason,
            "premium_reason": prem_reason,
            "room_reason": room_reason,
        },
    )


class OIWallEntryFilter:
    """
    Deterministic state machine for secondary re-test entry qualification.

    Transitions:
    NO_WALL -> TRACKING -> PERSISTENT -> INTERACTED -> RETEST_READY -> QUALIFIED -> CONSUMED
    Any breach / invalidation -> EXPIRED
    """

    def __init__(self):
        self.state: str = "NO_WALL"
        self.current_wall_key: Optional[str] = None
        self.consumed_wall_timestamps: Dict[str, datetime] = {}
        self.initial_interaction_timestamp: Optional[datetime] = None
        self.initial_interaction_price: Optional[float] = None
        self.favourable_excursion_pts: float = 0.0
        self.retest_timestamp: Optional[datetime] = None
        self.retest_ready_timestamp: Optional[datetime] = None
        self.rejection_reason: Optional[str] = None
        self._latest_bias: Optional[OIWallBias] = None
        self.latest_watchlist_event: Optional[OIWallBias] = None
        self.latest_expired_decision: Optional[OIWallEntryDecision] = None
        self._watchlist_emitted_keys: Set[str] = set()
        # Wall keys sharing one RETEST_READY watch episode (same-direction roll-overs).
        self._episode_wall_keys: Set[str] = set()
        self._delivered_watch: Optional[Tuple[OIWallBias, datetime]] = None
        self._pending_cancellations: List[OIWallWatchCancellation] = []
        self._last_candle: Optional[OHLCVCandle] = None
        self._watch_observation: Optional[OIWallWatchObservation] = None
        self._pending_watch_lifecycle: List[OIWallWatchLifecycle] = []
        self._pending_pullback: Optional[PendingOIWallPullback] = None
        self._last_pullback_confirmed: bool = False
        self._expired_pullback_guard: Optional[Tuple[str, datetime]] = None

    def _expire_pending_pullback(
        self,
        bias: OIWallBias,
        candle: OHLCVCandle,
        reason: str,
    ) -> OIWallEntryDecision:
        """Expire the pending episode and require a fresh setup on this wall."""
        pending = self._pending_pullback
        bars = pending.candles_elapsed if pending is not None else 0
        logger.info(
            "OI_WALL_PULLBACK_EXPIRED wall=%s bars=%d reason=%s",
            bias.wall_key, bars, reason,
        )
        self._cancel_delivered_watch(reason, candle)
        telemetry = self._build_telemetry(
            bias, entry_status="EXPIRED", filter_state="EXPIRED",
            candle=candle, rejection_reason=reason,
        )
        self._reset_candidate()
        self.current_wall_key = None
        self._expired_pullback_guard = (bias.wall_key, _normalize_ist_timestamp(candle.timestamp))
        return OIWallEntryDecision(
            status="EXPIRED",
            wall_key=bias.wall_key,
            decision_id=None,
            bias=bias,
            telemetry=telemetry,
            trigger_price=None,
            retest_timestamp=None,
            rejection_reason=reason,
            reference_price=bias.wall_strike,
        )

    @property
    def pending_pullback(self) -> Optional[PendingOIWallPullback]:
        """Active extended-entry pullback reference, if awaiting a better entry."""
        return self._pending_pullback

    @property
    def last_pullback_confirmed(self) -> bool:
        """True when the most recent QUALIFIED decision came from a confirmed pullback."""
        return self._last_pullback_confirmed

    def enter_pending_pullback(
        self,
        decision: OIWallEntryDecision,
        candle: OHLCVCandle,
        *,
        contract_key: Optional[Tuple[str, int, str]],
        option_premium: Optional[float],
        option_entry_limit: Optional[float] = None,
        reason: str,
    ) -> OIWallEntryDecision:
        """Hold a newly qualified extended candidate in PENDING_PULLBACK without consuming it."""
        if decision.status != "QUALIFIED" or decision.bias is None:
            return decision
        bias = decision.bias
        candidate_price = float(decision.trigger_price if decision.trigger_price is not None else candle.close)
        strike = float(bias.wall_strike)
        original_distance = abs(candidate_price - strike)
        original_body = abs(float(candle.close) - float(candle.open))
        fraction = float(getattr(settings, "oi_wall_pullback_fraction", 0.50))
        max_candles = int(getattr(settings, "oi_wall_pullback_max_candles", 3))
        if bias.direction == Direction.BEARISH:
            pullback_level = candidate_price + (original_distance * fraction)
        else:
            pullback_level = candidate_price - (original_distance * fraction)
        self._pending_pullback = PendingOIWallPullback(
            wall_key=bias.wall_key,
            wall_strike=strike,
            direction=bias.direction,
            original_candidate_price=candidate_price,
            original_distance_pts=original_distance,
            original_body_pts=original_body,
            pullback_level=pullback_level,
            contract_key=contract_key,
            original_option_premium=_safe_pos_float(option_premium),
            original_entry_limit=_safe_pos_float(option_entry_limit),
            created_timestamp=candle.timestamp,
            last_evaluated_timestamp=candle.timestamp,
            max_candles=max_candles,
            candles_elapsed=0,
        )
        self.state = "PENDING_PULLBACK"
        self.retest_timestamp = None
        self.rejection_reason = reason
        self._last_pullback_confirmed = False
        logger.info(
            "OI_WALL_PULLBACK_WAIT wall=%s cand=%.2f dist=%.2f body=%.2f pb_level=%.3f "
            "orig_opt=%s orig_limit=%s contract=%s max_bars=%d reason=%s",
            bias.wall_key, candidate_price, original_distance, original_body, pullback_level,
            f"{option_premium:.2f}" if option_premium is not None else "None",
            f"{option_entry_limit:.2f}" if option_entry_limit is not None else "None",
            contract_key, max_candles, reason,
        )
        telemetry = self._build_telemetry(
            bias,
            entry_status="WAITING",
            filter_state="PENDING_PULLBACK",
            candle=candle,
            rejection_reason=reason,
        )
        return OIWallEntryDecision(
            status="WAITING",
            wall_key=bias.wall_key,
            decision_id=None,
            bias=bias,
            telemetry=telemetry,
            trigger_price=None,
            retest_timestamp=None,
            rejection_reason=reason,
            reference_price=strike,
        )

    def acknowledge_watchlist(self, wall_key: str) -> None:
        """Mark a watchlist heads-up delivered only after the webhook succeeds."""
        if self.state == "RETEST_READY" and self.current_wall_key == wall_key:
            if self._latest_bias is not None and self.retest_ready_timestamp is not None:
                self._delivered_watch = (self._latest_bias, self.retest_ready_timestamp)
            self._watchlist_emitted_keys.add(wall_key)
            self._watchlist_emitted_keys.update(self._episode_wall_keys)
            self.latest_watchlist_event = None

    @property
    def consumed_wall_keys(self) -> Set[str]:
        """Wall keys currently inside their consumed cooldown window."""
        return set(self.consumed_wall_timestamps.keys())

    @property
    def latest_watch_observation(self) -> Optional[OIWallWatchObservation]:
        return self._watch_observation if self.latest_watchlist_event is not None else None

    @property
    def watch_episode_id(self) -> Optional[str]:
        """Retain episode identity through CONSUME until final alert resolution."""
        return self._watch_observation.event_id if self._watch_observation is not None else None

    @property
    def pending_watch_lifecycle(self) -> Tuple[OIWallWatchLifecycle, ...]:
        return tuple(self._pending_watch_lifecycle)

    def acknowledge_watch_lifecycle(self, event: OIWallWatchLifecycle) -> None:
        self._pending_watch_lifecycle = [item for item in self._pending_watch_lifecycle if item is not event]

    def acknowledge_watch_outbox(self, event_id: str) -> None:
        """Acknowledge queue ownership, without claiming webhook delivery."""
        if self._watch_observation is not None and self._watch_observation.event_id == event_id:
            self._watchlist_emitted_keys.add(self._watch_observation.bias.wall_key)
            self._watchlist_emitted_keys.update(self._episode_wall_keys)
            self.latest_watchlist_event = None

    def _terminal_watch(self, action: str, reason: str = "", candle=None) -> None:
        observation = self._watch_observation
        if observation is None:
            return
        cancellation = None
        if action in ("CANCEL", "RESOLVE") and candle is not None:
            cancellation = OIWallWatchCancellation(
                bias=observation.bias, watch_timestamp=observation.timestamp,
                timestamp=datetime.now(timezone.utc), spot=candle.close, reason=reason,
                event_id=observation.event_id,
            )
        self._pending_watch_lifecycle.append(OIWallWatchLifecycle(observation.event_id, action, cancellation))
        if action in ("CANCEL", "RESOLVE"):
            if action == "CANCEL":
                self._watchlist_emitted_keys.discard(observation.bias.wall_key)
                self._watchlist_emitted_keys.difference_update(self._episode_wall_keys)
            else:
                # RESOLVE: only the traded wall stays muted (consumed cooldown owns it).
                keep = {self.current_wall_key} if self.current_wall_key else set()
                self._watchlist_emitted_keys.difference_update(self._episode_wall_keys - keep)
            self._episode_wall_keys.clear()
            self._watch_observation = None

    @property
    def pending_watchlist_cancellations(self) -> Tuple[OIWallWatchCancellation, ...]:
        return tuple(self._pending_cancellations)

    def acknowledge_watchlist_cancellation(self, event_id: str) -> None:
        self._pending_cancellations = [
            event for event in self._pending_cancellations if event.event_id != event_id
        ]

    def _cancel_delivered_watch(self, reason: str, candle: OHLCVCandle) -> None:
        episode_keys = set(self._episode_wall_keys)
        self._terminal_watch("CANCEL", reason, candle)
        self._watchlist_emitted_keys.difference_update(episode_keys)
        self._episode_wall_keys.clear()
        if self._delivered_watch is None:
            return
        bias, watch_timestamp = self._delivered_watch
        self._pending_cancellations.append(OIWallWatchCancellation(
            bias=bias, watch_timestamp=watch_timestamp, timestamp=candle.timestamp,
            spot=candle.close, reason=reason,
        ))
        self._watchlist_emitted_keys.discard(bias.wall_key)
        self._delivered_watch = None

    def acknowledge_signal_alert(
        self, wall_key: str, delivered: bool, candle: OHLCVCandle, reason: str,
    ) -> None:
        """Resolve the watch only after final signal persistence/delivery is known."""
        in_episode = wall_key in self._episode_wall_keys
        episode_keys = set(self._episode_wall_keys)
        if self._watch_observation is not None and (
            self._watch_observation.bias.wall_key == wall_key or in_episode
        ):
            self._terminal_watch(
                "RESOLVE" if delivered else "CANCEL",
                "Watch superseded by confirmed signal" if delivered else reason,
                candle,
            )
        if delivered and in_episode:
            # Also covers the no-observation path: unmute rolled-from strikes.
            self._watchlist_emitted_keys.difference_update(episode_keys - {wall_key})
            self._episode_wall_keys.clear()
        if self._delivered_watch is None or (
            self._delivered_watch[0].wall_key != wall_key and not in_episode
        ):
            return
        if delivered:
            self._delivered_watch = None
        else:
            self._cancel_delivered_watch(reason, candle)

    def reset_session(self, candle: OHLCVCandle) -> None:
        """Reset trading state but retain undelivered cancellation notices."""
        self._cancel_delivered_watch("Trading session changed", candle)
        self._reset_candidate()
        self.current_wall_key = None
        self._latest_bias = None
        self.latest_expired_decision = None
        self.consumed_wall_timestamps.clear()
        self._watchlist_emitted_keys.clear()
        self._episode_wall_keys.clear()
        self._expired_pullback_guard = None
        self._last_candle = None

    def _reset_candidate(self) -> None:
        self.initial_interaction_timestamp = None
        self.initial_interaction_price = None
        self.favourable_excursion_pts = 0.0
        self.retest_timestamp = None
        self.retest_ready_timestamp = None
        self.rejection_reason = None
        self.latest_watchlist_event = None
        self._watch_observation = None
        self._episode_wall_keys.clear()
        self._pending_pullback = None
        self._last_pullback_confirmed = False
        self.state = "NO_WALL"

    def _build_telemetry(
        self,
        bias: Optional[OIWallBias],
        entry_status: str,
        filter_state: str,
        candle: OHLCVCandle,
        rejection_reason: Optional[str] = None,
        expired_wall: Optional[Dict[str, Any]] = None,
    ) -> OIWallTelemetry:
        raw_vwap = getattr(candle, "vwap", None)
        vwap = float(raw_vwap) if isinstance(raw_vwap, (int, float)) and raw_vwap > 0 else None
        if expired_wall is None and self.latest_expired_decision is not None:
            expired_wall = self.latest_expired_decision.telemetry.to_dict()
        return OIWallTelemetry(
            bias=bias,
            entry_status=entry_status,
            filter_state=filter_state,
            rejection_reason=rejection_reason,
            initial_interaction_timestamp=self.initial_interaction_timestamp,
            initial_interaction_price=self.initial_interaction_price,
            favourable_excursion_pts=self.favourable_excursion_pts if self.initial_interaction_timestamp else None,
            retest_timestamp=self.retest_timestamp,
            reference_price=bias.wall_strike if bias else None,
            vwap=vwap,
            opening_range=None,
            expired_wall=expired_wall,
        )

    def update(
        self,
        bias: Optional[OIWallBias],
        candle: OHLCVCandle,
        levels: List[ResistanceLevel],
        no_bias_reason: Optional[str] = None,
        *,
        contract_key: Optional[Tuple[str, int, str]] = None,
        option_premium: Optional[float] = None,
        option_entry_limit: Optional[float] = None,
        in_cooldown: bool = False,
    ) -> OIWallEntryDecision:
        self.latest_watchlist_event = None
        self.latest_expired_decision = None
        self._last_pullback_confirmed = False
        self._last_candle = candle

        if bias is None:
            if self.state not in ("NO_WALL", "CONSUMED", "EXPIRED") and self._latest_bias:
                previous_bias = self._latest_bias
                self.state = "EXPIRED"
                self.rejection_reason = no_bias_reason or "No qualifying wall in latest OI snapshot"
                if self._pending_pullback is not None:
                    logger.info(
                        "OI_WALL_PULLBACK_INVALIDATED wall=%s bars=%d reason=%s",
                        self._pending_pullback.wall_key,
                        self._pending_pullback.candles_elapsed,
                        self.rejection_reason,
                    )
                    self._pending_pullback = None
                self._cancel_delivered_watch(self.rejection_reason, candle)
                telemetry = self._build_telemetry(
                    previous_bias,
                    entry_status="EXPIRED",
                    filter_state="EXPIRED",
                    candle=candle,
                    rejection_reason=self.rejection_reason,
                )
                self.current_wall_key = None
                self._latest_bias = None
                return OIWallEntryDecision(
                    status="EXPIRED",
                    wall_key=previous_bias.wall_key,
                    decision_id=None,
                    bias=previous_bias,
                    telemetry=telemetry,
                    trigger_price=None,
                    retest_timestamp=None,
                    rejection_reason=self.rejection_reason,
                    reference_price=previous_bias.wall_strike,
                )

            self._reset_candidate()
            self.current_wall_key = None
            self._latest_bias = None
            telemetry = self._build_telemetry(None, entry_status="NO_WALL", filter_state="NO_WALL", candle=candle)
            return OIWallEntryDecision(
                status="NO_WALL",
                wall_key=None,
                decision_id=None,
                bias=None,
                telemetry=telemetry,
                trigger_price=None,
                retest_timestamp=None,
                rejection_reason=None,
                reference_price=None,
            )

        # If wall identity changed while a previous wall was actively tracked,
        # record EXPIRED decision for the prior wall and initialize + evaluate the replacement.
        if self.current_wall_key != bias.wall_key:
            prev = self._latest_bias
            is_bearish_new = bias.direction == Direction.BEARISH
            # Same-direction writers rolling the wall WITH the trend (e.g. PE 25900 -> PE 25950)
            # is fresh trend confirmation, not invalidation: keep the armed RETEST_READY
            # episode. A later pullback to the new strike is still required to qualify.
            favorable_same_dir_roll = (
                self.state == "RETEST_READY"
                and prev is not None
                and prev.direction == bias.direction
                and (
                    bias.wall_strike < prev.wall_strike
                    if is_bearish_new
                    else bias.wall_strike > prev.wall_strike
                )
                and not (
                    candle.close > bias.wall_strike
                    if is_bearish_new
                    else candle.close < bias.wall_strike
                )
                and bias.wall_key not in self.consumed_wall_timestamps
            )
            if favorable_same_dir_roll:
                self._episode_wall_keys.update((prev.wall_key, bias.wall_key))
                if prev.wall_key in self._watchlist_emitted_keys:
                    self._watchlist_emitted_keys.add(bias.wall_key)
                self.current_wall_key = bias.wall_key
                # Roll bar itself must not qualify; entry needs a later pullback candle.
                self.retest_ready_timestamp = candle.timestamp
                self.rejection_reason = None
            else:
                if self.state not in ("NO_WALL", "CONSUMED", "EXPIRED") and self._latest_bias:
                    previous_bias = self._latest_bias
                    reason = "Wall replaced by another qualifying strike"
                    self._cancel_delivered_watch(reason, candle)
                    telemetry = self._build_telemetry(
                        previous_bias,
                        entry_status="EXPIRED",
                        filter_state="EXPIRED",
                        candle=candle,
                        rejection_reason=reason,
                    )
                    self.latest_expired_decision = OIWallEntryDecision(
                        status="EXPIRED",
                        wall_key=previous_bias.wall_key,
                        decision_id=None,
                        bias=previous_bias,
                        telemetry=telemetry,
                        trigger_price=None,
                        retest_timestamp=None,
                        rejection_reason=reason,
                        reference_price=previous_bias.wall_strike,
                    )

                self._reset_candidate()
                self.current_wall_key = bias.wall_key
                self.state = "TRACKING"

        self._latest_bias = bias

        # Check if wall is currently in consumed cooldown; re-arm after cooldown if price moved away >= min_excursion
        consumed_at = self.consumed_wall_timestamps.get(bias.wall_key)
        if consumed_at is not None:
            cooldown_minutes = settings.oi_wall_rearm_cooldown_minutes
            elapsed = (
                _normalize_ist_timestamp(candle.timestamp) - _normalize_ist_timestamp(consumed_at)
            )
            moved_away = abs(candle.close - bias.wall_strike) >= settings.oi_wall_min_excursion_pts
            if cooldown_minutes > 0 and elapsed >= timedelta(minutes=cooldown_minutes) and moved_away:
                self.consumed_wall_timestamps.pop(bias.wall_key, None)
                self._watchlist_emitted_keys.discard(bias.wall_key)
                self._reset_candidate()
                self.current_wall_key = bias.wall_key
                self.state = "TRACKING"
            else:
                self.state = "CONSUMED"
                reason = "Wall already consumed in this session"
                telemetry = self._build_telemetry(bias, entry_status="CONSUMED", filter_state="CONSUMED", candle=candle, rejection_reason=reason)
                return OIWallEntryDecision(
                    status="CONSUMED",
                    wall_key=bias.wall_key,
                    decision_id=None,
                    bias=bias,
                    telemetry=telemetry,
                    trigger_price=None,
                    retest_timestamp=self.retest_timestamp,
                    rejection_reason=reason,
                    reference_price=bias.wall_strike,
                )

        strike = bias.wall_strike
        is_bearish = (bias.direction == Direction.BEARISH)  # CE wall above spot

        # Invalidation check: wrong side close (breach)
        breached = (candle.close > strike) if is_bearish else (candle.close < strike)
        if self.state == "EXPIRED" or breached:
            if self.state != "EXPIRED":
                self.state = "EXPIRED"
                self.rejection_reason = "Price closed beyond wall strike (breach)"
                if self._pending_pullback is not None:
                    logger.info(
                        "OI_WALL_PULLBACK_INVALIDATED wall=%s bars=%d reason=%s",
                        self._pending_pullback.wall_key,
                        self._pending_pullback.candles_elapsed,
                        self.rejection_reason,
                    )
                    self._pending_pullback = None
                self._cancel_delivered_watch(self.rejection_reason, candle)
            telemetry = self._build_telemetry(bias, entry_status="EXPIRED", filter_state="EXPIRED", candle=candle, rejection_reason=self.rejection_reason)
            return OIWallEntryDecision(
                status="EXPIRED",
                wall_key=bias.wall_key,
                decision_id=None,
                bias=bias,
                telemetry=telemetry,
                trigger_price=None,
                retest_timestamp=None,
                rejection_reason=self.rejection_reason,
                reference_price=strike,
            )

        # Prevent immediate replay of the exact expiry candle from re-arming the same wall.
        if self._expired_pullback_guard is not None:
            guard_key, guard_ts = self._expired_pullback_guard
            candle_ts_guard = _normalize_ist_timestamp(candle.timestamp)
            if bias.wall_key == guard_key and candle_ts_guard <= guard_ts:
                telemetry = self._build_telemetry(
                    bias, entry_status="WAITING", filter_state="TRACKING",
                    candle=candle, rejection_reason="Awaiting fresh post-expiry candle",
                )
                return OIWallEntryDecision(
                    status="WAITING", wall_key=bias.wall_key, decision_id=None,
                    bias=bias, telemetry=telemetry, trigger_price=None,
                    retest_timestamp=None, rejection_reason="Awaiting fresh post-expiry candle",
                    reference_price=bias.wall_strike,
                )
            self._expired_pullback_guard = None

        # Evaluate an active extended-entry pullback wait before normal RETEST_READY logic.
        if self.state == "PENDING_PULLBACK" and self._pending_pullback is not None:
            if in_cooldown:
                return self._expire_pending_pullback(
                    bias, candle, "Signal cooldown during pullback wait",
                )
            pending = self._pending_pullback
            if (
                pending.contract_key is not None
                and contract_key is not None
                and contract_key != pending.contract_key
            ):
                return self._expire_pending_pullback(
                    bias, candle,
                    "Selected option contract changed during pullback wait",
                )

            candle_ts = _normalize_ist_timestamp(candle.timestamp)
            last_ts = _normalize_ist_timestamp(pending.last_evaluated_timestamp)
            if candle_ts <= last_ts:
                telemetry = self._build_telemetry(
                    bias, entry_status="WAITING", filter_state="PENDING_PULLBACK",
                    candle=candle, rejection_reason=self.rejection_reason,
                )
                return OIWallEntryDecision(
                    status="WAITING", wall_key=bias.wall_key, decision_id=None,
                    bias=bias, telemetry=telemetry, trigger_price=None,
                    retest_timestamp=None, rejection_reason=self.rejection_reason, reference_price=strike,
                )

            # Enforce absolute deadline from original qualification BEFORE evaluating qualification.
            deadline_ts = _normalize_ist_timestamp(pending.created_timestamp) + timedelta(minutes=pending.max_candles)
            if candle_ts > deadline_ts:
                return self._expire_pending_pullback(
                    bias, candle,
                    f"Adaptive pullback absolute deadline expired ({pending.max_candles}m)",
                )

            elapsed = pending.candles_elapsed + 1
            pending = replace(pending, candles_elapsed=elapsed, last_evaluated_timestamp=candle.timestamp)
            self._pending_pullback = pending

            retraced = (
                (candle.close >= pending.pullback_level - 1e-9)
                if is_bearish
                else (candle.close <= pending.pullback_level + 1e-9)
            )
            improved_spot = (
                (candle.close > pending.original_candidate_price)
                if is_bearish
                else (candle.close < pending.original_candidate_price)
            )
            defended = (candle.close <= strike) if is_bearish else (candle.close >= strike)
            rejected = (candle.close < candle.open) if is_bearish else (candle.close > candle.open)
            curr_prem = _safe_pos_float(option_premium)
            curr_limit = _safe_pos_float(option_entry_limit)
            cheaper_premium = (
                curr_prem is not None
                and pending.original_option_premium is not None
                and curr_prem < pending.original_option_premium
                and curr_limit is not None
                and pending.original_entry_limit is not None
                and curr_limit < pending.original_entry_limit
            )
            within_retest_cap = abs(candle.close - strike) <= settings.oi_wall_retest_distance_pts

            if (
                retraced
                and improved_spot
                and defended
                and rejected
                and cheaper_premium
                and not _overextended_on_stale_wall(bias, candle)
                and within_retest_cap
            ):
                logger.info(
                    "OI_WALL_PULLBACK_CONFIRMED wall=%s bars=%d orig_spot=%.2f new_spot=%.2f "
                    "orig_opt=%.2f new_opt=%.2f orig_limit=%.2f new_limit=%.2f pb_level=%.3f",
                    pending.wall_key, elapsed, pending.original_candidate_price, candle.close,
                    pending.original_option_premium, curr_prem,
                    pending.original_entry_limit, curr_limit, pending.pullback_level,
                )
                self._pending_pullback = None
                self._last_pullback_confirmed = True
                decision_id = f"{bias.wall_key}:{int(candle.timestamp.timestamp())}"
                self.retest_timestamp = candle.timestamp
                self.rejection_reason = None
                self.state = "QUALIFIED"
                telemetry = self._build_telemetry(
                    bias, entry_status="QUALIFIED", filter_state="QUALIFIED", candle=candle,
                )
                return OIWallEntryDecision(
                    status="QUALIFIED", wall_key=bias.wall_key, decision_id=decision_id,
                    bias=bias, telemetry=telemetry, trigger_price=candle.close,
                    retest_timestamp=candle.timestamp, rejection_reason=None, reference_price=strike,
                )

            if elapsed >= pending.max_candles:
                return self._expire_pending_pullback(
                    bias, candle,
                    f"Adaptive pullback window expired ({pending.max_candles} candles)",
                )

            telemetry = self._build_telemetry(
                bias, entry_status="WAITING", filter_state="PENDING_PULLBACK",
                candle=candle, rejection_reason=self.rejection_reason,
            )
            return OIWallEntryDecision(
                status="WAITING", wall_key=bias.wall_key, decision_id=None,
                bias=bias, telemetry=telemetry, trigger_price=None,
                retest_timestamp=None, rejection_reason=self.rejection_reason, reference_price=strike,
            )

        # Track initial interaction (can happen on snapshot 1, 2, or later)
        req_persistence = settings.oi_wall_persistence_snapshots
        min_excursion = settings.oi_wall_min_excursion_pts
        retest_dist = settings.oi_wall_retest_distance_pts

        approach_dist = settings.oi_wall_approach_distance
        test_dist = settings.oi_wall_test_distance

        if self.initial_interaction_timestamp is None:
            # Original direction-candidate semantics
            # Use candle.close as spot proxy (spot is only available in OIWallDetector).
            distance_to_wall = abs(strike - candle.close)
            approaching = distance_to_wall < approach_dist
            
            tested_wall = (candle.high >= strike - test_dist) if is_bearish else (candle.low <= strike + test_dist)
            rejected = (candle.close < candle.open) if is_bearish else (candle.close > candle.open)
            defended = (candle.close <= strike) if is_bearish else (candle.close >= strike)
            
            if approaching and tested_wall and rejected and defended:
                self.initial_interaction_timestamp = candle.timestamp
                self.initial_interaction_price = candle.close
                self.state = "INTERACTED"
            else:
                if bias.persistence_snapshots >= req_persistence:
                    self.state = "PERSISTENT"
                else:
                    self.state = "TRACKING"

        too_far_reason = None
        if self.initial_interaction_timestamp is not None:
            # Excursion must be measured on a later candle from the interaction anchor
            if candle.timestamp > self.initial_interaction_timestamp:
                anchor_price = (
                    self.initial_interaction_price
                    if self.initial_interaction_price is not None
                    else strike
                )
                raw_excursion = (
                    (anchor_price - candle.low) if is_bearish else (candle.high - anchor_price)
                )
                current_excursion = max(0.0, raw_excursion)
                if current_excursion > self.favourable_excursion_pts:
                    self.favourable_excursion_pts = current_excursion

            # Check if persistence and excursion allow RETEST_READY
            persistence_met = bias.persistence_snapshots >= req_persistence
            excursion_met = self.favourable_excursion_pts >= min_excursion

            if self.state in ("INTERACTED", "PERSISTENT") and persistence_met and excursion_met:
                self.state = "RETEST_READY"
                self.retest_ready_timestamp = candle.timestamp
                self._episode_wall_keys.add(bias.wall_key)

            # In RETEST_READY, check for secondary re-test
            if (
                self.state == "RETEST_READY"
                and self.retest_ready_timestamp is not None
                and candle.timestamp > self.retest_ready_timestamp
            ):
                retested = (
                    (candle.high >= strike - retest_dist)
                    if is_bearish
                    else (candle.low <= strike + retest_dist)
                )
                defended = (candle.close <= strike) if is_bearish else (candle.close >= strike)
                rejected = (candle.close < candle.open) if is_bearish else (candle.close > candle.open)
                
                if retested and defended and rejected:
                    if _overextended_on_stale_wall(bias, candle):
                        too_far_reason = "Overextended beyond VWAP on stale wall"
                    elif abs(candle.close - strike) > retest_dist:
                        # Do not chase: keep the watch armed for a closer retest.
                        too_far_reason = "Retest close too far from wall"
                    else:
                        decision_id = f"{bias.wall_key}:{int(candle.timestamp.timestamp())}"
                        self.retest_timestamp = candle.timestamp
                        self.state = "QUALIFIED"
                        telemetry = self._build_telemetry(bias, entry_status="QUALIFIED", filter_state="QUALIFIED", candle=candle)
                        return OIWallEntryDecision(
                            status="QUALIFIED",
                            wall_key=bias.wall_key,
                            decision_id=decision_id,
                            bias=bias,
                            telemetry=telemetry,
                            trigger_price=candle.close,
                            retest_timestamp=candle.timestamp,
                            rejection_reason=None,
                            reference_price=strike,
                        )

        # Retry a failed heads-up on later evaluations while this wall is still ready.
        if self.state == "RETEST_READY":
            if self._watch_observation is None:
                self._watch_observation = OIWallWatchObservation(
                    bias=replace(
                        bias,
                        initial_interaction_timestamp=self.initial_interaction_timestamp,
                        initial_interaction_price=self.initial_interaction_price,
                        favourable_excursion_pts=self.favourable_excursion_pts,
                    ),
                    timestamp=datetime.now(timezone.utc), spot=candle.close,
                )
            if bias.wall_key not in self._watchlist_emitted_keys:
                self.latest_watchlist_event = bias

        # Still waiting / tracking
        telemetry = self._build_telemetry(
            bias,
            entry_status="WAITING",
            filter_state=self.state,
            candle=candle,
            rejection_reason=too_far_reason,
        )
        return OIWallEntryDecision(
            status="WAITING",
            wall_key=bias.wall_key,
            decision_id=None,
            bias=bias,
            telemetry=telemetry,
            trigger_price=None,
            retest_timestamp=None,
            rejection_reason=too_far_reason,
            reference_price=strike,
        )

    def acknowledge(
        self,
        decision: OIWallEntryDecision,
        outcome: str,
    ) -> OIWallEntryDecision:
        candle_vwap = decision.telemetry.vwap if decision.telemetry else None

        if outcome == "EMITTED":
            self._terminal_watch("CONSUME")
            # Engine emission consumes the setup; Discord delivery is confirmed later.
            self.state = "CONSUMED"
            if decision.wall_key:
                consumed_at = (
                    decision.retest_timestamp
                    or (self._last_candle.timestamp if self._last_candle else datetime.now(timezone.utc))
                )
                self.consumed_wall_timestamps[decision.wall_key] = consumed_at
            telemetry = OIWallTelemetry(
                bias=decision.bias,
                entry_status="CONSUMED",
                filter_state="CONSUMED",
                rejection_reason=None,
                initial_interaction_timestamp=self.initial_interaction_timestamp,
                initial_interaction_price=self.initial_interaction_price,
                favourable_excursion_pts=self.favourable_excursion_pts,
                retest_timestamp=self.retest_timestamp,
                reference_price=decision.reference_price,
                vwap=candle_vwap,
                opening_range=None,
            )
            return OIWallEntryDecision(
                status="CONSUMED",
                wall_key=decision.wall_key,
                decision_id=decision.decision_id,
                bias=decision.bias,
                telemetry=telemetry,
                trigger_price=decision.trigger_price,
                retest_timestamp=decision.retest_timestamp,
                rejection_reason=None,
                reference_price=decision.reference_price,
            )

        elif outcome in ("SUPPRESSED_BY_COOLDOWN", "SUPPRESSED_BY_PRIORITY", "SUPPRESSED_BY_OPENING_FILTER"):
            self.state = "RETEST_READY"
            self.retest_timestamp = None
            self.retest_ready_timestamp = decision.retest_timestamp
            telemetry = OIWallTelemetry(
                bias=decision.bias,
                entry_status="WAITING",
                filter_state="RETEST_READY",
                rejection_reason=outcome,
                initial_interaction_timestamp=self.initial_interaction_timestamp,
                initial_interaction_price=self.initial_interaction_price,
                favourable_excursion_pts=self.favourable_excursion_pts,
                retest_timestamp=None,
                reference_price=decision.reference_price,
                vwap=candle_vwap,
                opening_range=None,
            )
            return OIWallEntryDecision(
                status="WAITING",
                wall_key=decision.wall_key,
                decision_id=None,
                bias=decision.bias,
                telemetry=telemetry,
                trigger_price=None,
                retest_timestamp=None,
                rejection_reason=outcome,
                reference_price=decision.reference_price,
            )

        elif outcome in ("REJECTED_BY_RR", "REJECTED_BY_IV_GATE"):
            self.state = "EXPIRED"
            self.rejection_reason = (
                "Rejected by R:R gate"
                if outcome == "REJECTED_BY_RR"
                else "Rejected by IV & option responsiveness gate"
            )
            if self._last_candle is not None:
                self._cancel_delivered_watch(self.rejection_reason, self._last_candle)
            telemetry = OIWallTelemetry(
                bias=decision.bias,
                entry_status="EXPIRED",
                filter_state="EXPIRED",
                rejection_reason=self.rejection_reason,
                initial_interaction_timestamp=self.initial_interaction_timestamp,
                initial_interaction_price=self.initial_interaction_price,
                favourable_excursion_pts=self.favourable_excursion_pts,
                retest_timestamp=None,
                reference_price=decision.reference_price,
                vwap=candle_vwap,
                opening_range=None,
            )
            return OIWallEntryDecision(
                status="EXPIRED",
                wall_key=decision.wall_key,
                decision_id=None,
                bias=decision.bias,
                telemetry=telemetry,
                trigger_price=None,
                retest_timestamp=None,
                rejection_reason=self.rejection_reason,
                reference_price=decision.reference_price,
            )

        return decision
