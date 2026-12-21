from datetime import datetime, timedelta, timezone
from dataclasses import replace
from typing import Optional, List, Dict, Any, Set, Tuple
from models import OHLCVCandle, ResistanceLevel, Direction, OIWallBias, OIWallTelemetry, OIWallEntryDecision, OIWallWatchCancellation, OIWallWatchObservation, OIWallWatchLifecycle
from config import settings
from oi_watch_context import normalize_ist_timestamp as _normalize_ist_timestamp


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
    ) -> OIWallEntryDecision:
        self.latest_watchlist_event = None
        self.latest_expired_decision = None
        self._last_candle = candle

        if bias is None:
            if self.state not in ("NO_WALL", "CONSUMED", "EXPIRED") and self._latest_bias:
                previous_bias = self._latest_bias
                self.state = "EXPIRED"
                self.rejection_reason = no_bias_reason or "No qualifying wall in latest OI snapshot"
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
            # Excursion must be measured on a later candle
            if candle.timestamp > self.initial_interaction_timestamp:
                current_excursion = (strike - candle.low) if is_bearish else (candle.high - strike)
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
                    vwap = getattr(candle, "vwap", None)
                    max_vwap_ext = settings.oi_wall_max_favorable_vwap_extension_pts
                    stale_oi_floor = settings.oi_wall_stale_oi_change_floor_pct
                    oi_change_pct = bias.wall_oi_change_pct if bias.wall_oi_change_pct is not None else 0.0
                    overextended_vwap = False
                    if isinstance(vwap, (int, float)) and not isinstance(vwap, bool) and vwap > 0:
                        vwap_ext = (vwap - candle.close) if is_bearish else (candle.close - vwap)
                        if vwap_ext > max_vwap_ext and oi_change_pct < stale_oi_floor:
                            overextended_vwap = True

                    if overextended_vwap:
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
