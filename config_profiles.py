"""
ARES Tuning Configuration Profiles

Two complete profiles: EXPIRY and NON_EXPIRY.
Selected automatically at startup based on whether today is an expiry day.
Secrets (API keys, webhooks) are NOT here — they live in .env only.
"""

from dataclasses import dataclass, field
from math import isfinite


@dataclass(frozen=True)
class OIWatchJevConfig:
    """Shared ready-watch forecast tuning for the app and Jev subprocess.

    These values belong to configuration, independently of expiry-day trading
    profiles. Credentials remain in .env. Both processes read this same file.
    """
    oi_watch_jev_enabled: bool = True
    oi_watch_jev_minimum_move_points: float = 25.0
    oi_watch_jev_wait_seconds: float = 8.0
    oi_watch_jev_max_age_seconds: float = 60.0

    def __post_init__(self):
        if type(self.oi_watch_jev_enabled) is not bool:
            raise ValueError("OI-watch Jev enabled must be boolean")
        for name in ("oi_watch_jev_minimum_move_points", "oi_watch_jev_wait_seconds",
                     "oi_watch_jev_max_age_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.oi_watch_jev_max_age_seconds > 60:
            raise ValueError("OI-watch Jev freshness cannot exceed 60 seconds")


# Edit ready-watch prediction settings here; no environment overrides.
OI_WATCH_JEV_CONFIG = OIWatchJevConfig()


@dataclass(frozen=True)
class SetupLevels:
    """
    Per-setup-type SL / T1 / T2 in ABSOLUTE points from entry (TASK-185).

    These are the single source of truth for a signal's trade levels; detectors
    no longer compute SL/T1/T2. engine.apply_per_type_levels sets, per setup:
      * stop_pts / target_1_pts — fixed distances from the trigger price.
      * target_2_fallback_pts — T2 when no structural support/resistance level
        sits beyond T1; otherwise T2 is that nearest structural level.

    Re-tune monthly by editing the numbers in each profile below; no code change.
    """
    stop_pts: float
    target_1_pts: float
    target_2_fallback_pts: float


# Strategy A Optimized Geometry (TASK-204 multi-detector audit across 129 recorded trades).
# Yields +907.55 pts net spot PnL (+42.1% boost) and 37.2% T1 touch rate.
#
# ORIGINAL BASELINE CONFIG (REVERT REFERENCE):
#   "EXHAUSTION_REVERSAL": SetupLevels(12.0, 24.0, 40.0),
#   "TREND_CONTINUATION":  SetupLevels(25.0, 40.0, 80.0),
#   "OI_WALL_REJECTION":   SetupLevels(12.0, 25.0, 40.0),
#   "FAILED_BREAKOUT":     SetupLevels(15.0, 30.0, 55.0),
#                          SL   T1   T2fb
_PER_TYPE_LEVELS_DEFAULT = {
    "EXHAUSTION_REVERSAL": SetupLevels(18.0, 24.0, 45.0),
    "TREND_CONTINUATION":  SetupLevels(18.0, 22.0, 55.0),
    "OI_WALL_REJECTION":   SetupLevels(16.0, 25.0, 40.0),
    "FAILED_BREAKOUT":     SetupLevels(16.0, 22.0, 55.0),
    "IV_GATED_BREAKOUT":   SetupLevels(18.0, 30.0, 70.0),
}


@dataclass
class TuningConfig:
    """
    All tunable trading parameters.
    Each profile is a full instance of this class — no partial overrides.
    """

    # Asset
    instrument_type: str = "INDEX"
    yahoo_symbol: str = "^NSEI"

    # Engine
    poll_interval_seconds: int = 60
    signal_cooldown_minutes: int = 10
    signal_earliest_entry_time_ist: str = "09:30"
    executable_setup_types: tuple[str, ...] = ("OI_WALL_REJECTION", "TREND_CONTINUATION")
    candle_buffer_size: int = 30
    iv_buffer_size: int = 10

    # Failed Breakout Detector
    breakout_confirmation_candles: int = 3
    # Minimum scored conditions (of 4) required alongside the mandatory
    # closed_back gate.
    #
    # TASK-184 — INTENTIONAL, NOT A BUG. Set back to 2 (from the 3 that TASK-172
    # introduced). At 3 the engine fired only HIGH-confidence breakouts (score
    # >= 60% of the matrix) and silenced every MEDIUM one (score 2/4 == 50%).
    # ARES is used as a manual-trading confirmation aid, not only an autotrader:
    # a MEDIUM breakout that agrees with an open position is useful confidence,
    # one that disagrees is a useful prompt to reconsider, and a silent detector
    # gives neither. The AresSignal already carries a `confidence` field so the
    # trader can weight MEDIUM vs HIGH themselves — the engine must not
    # pre-suppress the MEDIUM tier. closed_back remains a hard gate and the
    # score still filters pure noise (score 0-1 never fires). Do NOT raise this
    # back to 3 to "tighten precision"; see CHANGELOG TASK-184 and
    # tests/unit/test_task184_medium_breakout.py.
    breakout_failure_min_score: int = 2
    breakout_weak_volume_ratio: float = 0.75
    # Minimum ATM OI growth (%) for the writers_active scored condition
    # (TASK-174). Was hardcoded 3.0 — intraminute OI drift of 3-5% is common
    # noise; a scored "active defense" needs a decisive build.
    breakout_writers_active_min_pct: float = 10.0
    # Points the close must travel back past the level for the deep_close
    # scored condition (TASK-175; was hardcoded 5.0).
    breakout_deep_close_pts: float = 5.0
    # Minimum close excursion past the level (pts) required to arm BreakoutState.
    breakout_min_excursion_pts: float = 3.0
    # Maximum adverse VWAP distance (pts) allowed on counter-trend reversal fades.
    breakout_max_counter_vwap_pts: float = 25.0
    # Earliest IST wall-clock time (HH:MM) for timezone-aware breakout signals.
    breakout_earliest_signal_ist: str = "09:45"
    # Execution eligibility flag stamped onto FAILED_BREAKOUT signal market_context.
    failed_breakout_execution_eligible: bool = True
    # TASK-175: stop buffers removed — SL sits exactly at the structural
    # reference (breakout level / wall strike / exhaustion candle extreme).
    # The dead breakout_resistance_proximity field (never read) was dropped.

    # OI Wall Detector
    oi_wall_min_oi: int = 4000000
    oi_wall_min_oi_change_pct: float = 5.0
    oi_wall_arm_min_oi_change_pct: float = 1.0
    oi_wall_proximity_window_pts: float = 65.0
    oi_wall_approach_distance: float = 80.0
    oi_wall_test_distance: float = 20.0
    oi_wall_wick_rejection_ratio: float = 0.4
    # Multiplier over the min OI / min OI-change bars that upgrades wall
    # magnitude and OI growth to their "high conviction" scored variants
    # (TASK-175; was hardcoded 1.5 in both places).
    oi_wall_conviction_multiplier: float = 1.5
    # Minimum candle range (pts) before the wick-rejection scored condition is
    # evaluated — sub-range candles are all wick by noise (was hardcoded 2.0).
    oi_wall_wick_min_range_pts: float = 2.0
    # TASK-073: Decoupled entry, persistence gating, and re-test filter settings
    oi_wall_persistence_snapshots: int = 3
    oi_wall_min_excursion_pts: float = 20.0
    oi_wall_retest_distance_pts: float = 20.0
    oi_wall_rearm_cooldown_minutes: int = 60
    oi_wall_max_favorable_vwap_extension_pts: float = 45.0
    oi_wall_stale_oi_change_floor_pct: float = 1.0
    oi_wall_enable_watchlist_alert: bool = True
    # Adaptive entry optimization for extended OI wall rejections.
    oi_wall_extended_distance_pts: float = 16.0
    oi_wall_extended_body_pts: float = 8.0
    oi_wall_pullback_max_candles: int = 3
    oi_wall_pullback_fraction: float = 0.50
    oi_wall_continuation_er_window: int = 5
    oi_wall_continuation_min_er: float = 0.35

    # Exhaustion Detector
    exhaustion_volume_multiplier: float = 2.5
    exhaustion_body_ratio: float = 0.35
    exhaustion_iv_spike_threshold: float = 3.0
    exhaustion_min_candles: int = 6
    # Factor over the base volume-multiplier bar that upgrades a climax to the
    # "extreme volume" scored condition (TASK-175; was hardcoded 1.5).
    exhaustion_extreme_volume_factor: float = 1.5
    # Factor under the base body-ratio bar that upgrades a doji to the
    # "extreme doji" scored condition (TASK-175; was hardcoded 0.5).
    exhaustion_extreme_doji_factor: float = 0.5
    # Distance (pts) from a structural level for the level-test scored
    # condition (was hardcoded 10.0).
    exhaustion_level_proximity_pts: float = 10.0
    # Rolling volume-history window used for the climax baseline (was a
    # hardcoded deque maxlen of 20).
    exhaustion_volume_history_size: int = 20
    # Minimum Spot extension (pts) from VWAP / rolling mean close required for an
    # exhaustion extreme, and minimum rejection wick fraction on the exhausted side.
    exhaustion_min_extension_pts: float = 30.0
    exhaustion_min_wick_ratio: float = 0.30
    # Minimum confluence score (of 4) required to emit EXHAUSTION_REVERSAL.
    exhaustion_min_score: int = 2
    # Execution eligibility flag stamped onto EXHAUSTION_REVERSAL signal market_context.
    exhaustion_execution_eligible: bool = True

    # Min distance from entry close for a structural level to qualify. Still
    # used by the continuation detector's scoring (opposing-level distance);
    # the per-detector target-selection use was removed with TASK-185, when
    # SL/T1/T2 moved to per_type_levels + engine.apply_per_type_levels.
    structural_target_min_distance_pts: float = 20.0

    # Trade quality gates (TASK-171 audit P0). The R:R gate is the only
    # remaining protective filter — TASK-182 removed the observation-only gate
    # (exhaustion/continuation alert-only modes), the trend-regime filter, the
    # flat-market speed filter and the anti-IV-crush filter, which between them
    # silenced the system in trending sessions by neutering tradeable setups
    # into observation-only alerts or suppressing them outright.
    min_rr_ratio: float = 1.0

    # Last-Point Real-Time IV & Option Responsiveness Gate (TASK-20261215b).
    # Evaluates same-strike IV velocity + 1m flip validation + real-time option
    # delta-capture across all 7 setup types right before signal emission.
    iv_option_gate_enabled: bool = True
    iv_gate_vega_bleed_15m_pts: float = -2.5
    iv_gate_flat_spot_bleed_pts: float = -3.5
    iv_gate_min_expected_d_ltp: float = 2.0
    iv_gate_session_high_anchor_ist: str = "09:30"
    iv_gate_pullback_excess_bleed_pts: float = -2.0

    # Thin-Liquidity Volume Gate (TASK-20270101).
    # Blocks all setups reaching the common entry gate only when BOTH session
    # mean volume per positive 1m bar (rv10) and trailing 30-positive-candle
    # mean volume (rv30m) fall below threshold vs. trailing 10-day same-minute median.
    thin_liquidity_gate_enabled: bool = True
    thin_liquidity_baseline_days: int = 10
    thin_liquidity_min_baseline_days: int = 3
    thin_liquidity_min_session_bars: int = 15
    thin_liquidity_recent_window_bars: int = 30
    thin_liquidity_min_recent_bars: int = 5
    thin_liquidity_min_session_rel_vol: float = 0.60
    thin_liquidity_min_recent_rel_vol: float = 0.70

    # Cadence for tick-driven exit checks against the WebSocket feed between
    # the 60s REST poll cycles (TASK-173 audit item 18).
    tick_exit_check_interval_seconds: float = 2.0

    # Flat-market annotation (TASK-182 follow-up). The old speed filter used
    # these to SUPPRESS MEDIUM signals when the rolling window range fell below
    # the threshold; now they only drive an informational "Price is FLAT"
    # reason appended to the alert — the signal still trades, it is just
    # flagged so the user knows the market is consolidating.
    speed_filter_window_candles: int = 15
    speed_filter_min_range_pts: float = 15.0

    # Trend Continuation Detector (TASK-177). The only trend-aligned setup in
    # the suite — regime must persist, then a shallow pullback, then a
    # resumption candle. Runs on both profiles; continuation_enabled is a real
    # off-switch (independent of the removed observation gate, TASK-182).
    continuation_enabled: bool = True
    continuation_regime_min_candles: int = 15
    continuation_pullback_max_candles: int = 10
    continuation_resume_volume_ratio: float = 1.2
    continuation_min_score: int = 2
    continuation_min_session_efficiency: float = 0.35
    continuation_chop_er_window: int = 30
    continuation_min_chop_er: float = 0.15
    continuation_require_vwap_alignment: bool = True
    continuation_require_5m_ema_alignment: bool = True
    continuation_latest_entry_ist: str = "14:15"

    # IV-Gated Dynamic Breakout Detector
    iv_breakout_enabled: bool = True
    iv_breakout_lookback_candles: int = 25
    iv_breakout_max_base_range_pts: float = 55.0
    iv_breakout_volume_ratio: float = 1.15
    iv_breakout_buffer_pts: float = 2.0
    iv_breakout_min_zscore: float = 0.8
    iv_breakout_min_warmup_candles: int = 15
    iv_breakout_min_overhead_room_pts: float = 35.0
    iv_breakout_block_midday_lull: bool = True
    # No new IV_GATED_BREAKOUT entries at or after this IST HH:MM (late-session theta/chop).
    iv_breakout_latest_entry_ist: str = "14:30"
    iv_breakout_max_iv_percentile: float = 92.0
    iv_breakout_execution_eligible: bool = True

    # Gated Trend Expansion strategy (PR #157); live execution controlled by
    # trend_expansion_execution_eligible.
    trend_expansion_enabled: bool = True
    trend_expansion_pdc_extension_pts: float = 70.0
    trend_expansion_range_expansion_pts: float = 85.0
    trend_expansion_vwap_dispersion_pts: float = 25.0
    trend_expansion_directional_displacement_pts: float = 45.0
    trend_expansion_min_regime_score: int = 2
    trend_expansion_min_impulse_pts: float = 70.0
    trend_expansion_min_retrace_ratio: float = 0.35
    trend_expansion_max_retrace_ratio: float = 0.68
    trend_expansion_reclaim_min_stop_pts: float = 15.0
    trend_expansion_reclaim_stop_buffer_pts: float = 3.0
    trend_expansion_sweep_vwap_buffer_pts: float = 2.0
    trend_expansion_breakout_min_stop_pts: float = 12.0
    trend_expansion_max_stop_pts: float = 35.0
    trend_expansion_pdl_safety_buffer_pts: float = 30.0
    trend_expansion_t1_reward_pts: float = 35.0
    trend_expansion_min_volume_ratio: float = 0.95
    trend_expansion_min_bbw_expansion: float = 1.0
    trend_expansion_min_breakout_vwap_zscore: float = 0.8
    trend_expansion_max_breakout_vwap_zscore: float = 1.45
    trend_expansion_max_vwap_extension_pts: float = 65.0
    trend_expansion_min_overhead_room_pts: float = 25.0
    trend_expansion_breakout_buffer_pts: float = 2.0
    trend_expansion_max_trades_per_day: int = 2
    trend_expansion_target_2_fallback_pts: float = 70.0
    trend_expansion_iv_filter_enabled: bool = True
    trend_expansion_reclaim_max_pullback_bars: int = 8
    trend_expansion_reclaim_max_t1_pts: float = 35.0
    trend_expansion_execution_eligible: bool = True

    # Per-setup-type SL / T1 / T2 (TASK-185). Applied centrally in the engine,
    # keyed by SetupType.value. See SetupLevels above. Same table in both
    # profiles for now; expiry may diverge after a month of live re-tuning.
    per_type_levels: dict[str, SetupLevels] = field(
        default_factory=lambda: dict(_PER_TYPE_LEVELS_DEFAULT)
    )

    # Zones (T1/T2 distances now live per setup type in per_type_levels above)
    strike_interval: int = 50
    level_scan_range: float = 500.0

    # Options lot sizing calculations
    risk_per_trade_pct: float = 4.0
    nifty_lot_size: int = 65
    default_capital: float = 100000.0
    options_max_lots_cap: int = 10
    options_slippage_buffer_pts: float = 0.50
    option_sl_noise_buffer_pts: float = 3.0
    option_sl_stale_iv_buffer_pts: float = 1.5
    option_sl_max_loss_pct: float | None = None
    options_holding_horizon_minutes: float = 15.0
    options_delta_min: float = 0.45
    options_delta_max: float = 0.55
    options_max_atm_strikes: int = 3

    # Discord diagnostics; option entry, stops, targets and lots remain visible.
    discord_show_option_details: bool = False

    # Position manager — a new signal matching an open trade's setup/direction
    # with entry within this many points is treated as a duplicate (TASK-172
    # guard; tolerance was hardcoded 1.0).
    trade_dedupe_tolerance_pts: float = 1.0

    # Pre-T1 SL tightening on short-DTE open trades to cap late-session theta bleed.
    pre_t1_sl_tighten_enabled: bool = True
    pre_t1_sl_tighten_minutes: int = 35
    pre_t1_sl_tighten_max_dte: int = 1
    pre_t1_sl_tighten_risk_fraction: float = 0.5



# ─── The two profiles ────────────────────────────────────────────────────────

# Standard non-expiry profile — inherits all baseline defaults from TuningConfig.
NON_EXPIRY_CONFIG = TuningConfig()

EXPIRY_CONFIG = TuningConfig(
    # Breakout — faster confirmation and expiry-specific score sensitivity
    breakout_confirmation_candles=2,
    breakout_writers_active_min_pct=5.0,

    # OI Wall — tighter strike interaction and smaller retest geometry
    oi_wall_min_oi=6000000,
    oi_wall_approach_distance=60.0,
    oi_wall_test_distance=15.0,
    oi_wall_min_excursion_pts=15.0,
    oi_wall_retest_distance_pts=15.0,

    # Exhaustion — tighter body ratio and higher IV threshold
    exhaustion_body_ratio=0.30,
    exhaustion_iv_spike_threshold=3.5,

    # Level scanning
    level_scan_range=400.0,

    # Trend Continuation — faster candles on expiry
    continuation_regime_min_candles=10,
    continuation_pullback_max_candles=8,

    # Option SL & sizing — tighter 0DTE noise buffer, 20% premium loss cap, and lower risk-per-trade
    risk_per_trade_pct=2.5,
    option_sl_noise_buffer_pts=1.5,
    option_sl_stale_iv_buffer_pts=0.0,
    option_sl_max_loss_pct=0.20,

    # IV & Option Responsiveness Gate — tighter 0DTE vega/premium bleed thresholds
    iv_gate_vega_bleed_15m_pts=-2.0,
    iv_gate_flat_spot_bleed_pts=-2.5,
)
