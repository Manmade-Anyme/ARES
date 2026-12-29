"""Last-point real-time IV and option responsiveness gate (TASK-20261215b).

Evaluates same-strike implied volatility velocity, 1-minute IV flip validity,
and real-time option premium responsiveness against spot movement immediately
before signal emission across all ARES setup types.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import mean
from typing import Any, Callable, Optional, Sequence, TypeVar

from oi_watch_context import normalize_ist_timestamp, parse_ist_time
from options_math import _select_contract

_T = TypeVar("_T")

# Empirically calibrated gate thresholds (90-day audit, 2026-09-16..2026-12-15)
SUSTAINED_15M_DROP = -0.50
DEEP_SESSION_DROP_PCT = -20.0
DEEP_SESSION_1M_DROP = -0.35
FAKE_FLIP_SESSION_DROP_PCT = -15.0
FAKE_FLIP_15M_DROP = -0.35
REBOUND_1M_OVERRIDE = 0.25
REBOUND_3M_OVERRIDE = 0.25
MIN_SPOT_MOVE_PTS = 6.0
MIN_DELTA_CAPTURE_RATIO = 0.40
RESPONSIVE_OVERRIDE_CAPTURE_RATIO = 0.75
RESPONSIVE_OVERRIDE_MIN_LTP_GAIN = 3.0
FLAT_SPOT_BLEED_PCT = -0.06
FLAT_SPOT_IV_DROP_5M = -0.20
# TASK-20261229b calibrated false-block refinements (10-day DhanHQ + Supabase audit)
FAKE_FLIP_MAX_1M_IV = 0.50
PULLBACK_REBOUND_1M_IV = 0.20
LOW_CAPTURE_RISING_15M_IV_EXEMPT = 0.50
DEEP_CRUSH_OVERRIDE_MIN_5M_SPOT_PTS = 5.0
STRIKE_BAND_PTS = 300.0
HISTORY_MAXLEN = 45
# shortcut: 1500 slots (~3.9x a 385-bar 1m IST session) keeps full post-anchor history without evicting 09:30 peaks
ATM_AVG_IV_MAXLEN = 1500
SAMPLE_TOLERANCE_SECONDS = 45


def _safe_float(value: Any) -> Optional[float]:
    """Return a finite float or None, rejecting booleans and non-numeric values."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if isfinite(num) else None


def _safe_pos_float(value: Any) -> Optional[float]:
    """Return a strictly positive finite float or None."""
    num = _safe_float(value)
    return num if (num is not None and num > 0.0) else None


def _round_opt(value: Optional[float], digits: int = 4) -> Optional[float]:
    return round(value, digits) if value is not None else None


def _format_signed(value: Optional[float]) -> str:
    return f"{value:+.2f}" if value is not None else "N/A"


def _closest_prior(
    entries: Sequence[_T],
    timestamp: datetime,
    minutes: int,
    tolerance_seconds: int,
    ts_getter: Callable[[_T], datetime],
) -> Optional[_T]:
    """Return closest strictly prior entry near `minutes` before `timestamp`."""
    if not entries:
        return None
    ts = normalize_ist_timestamp(timestamp)
    target_sec = minutes * 60.0
    best_dist: Optional[float] = None
    best_entry: Optional[_T] = None
    for entry in entries:
        age = (ts - ts_getter(entry)).total_seconds()
        if age <= 0.0:
            continue
        dist = abs(age - target_sec)
        if dist <= tolerance_seconds and (best_dist is None or dist < best_dist):
            best_dist = dist
            best_entry = entry
    return best_entry


def _effective_option_price(
    ltp: Any,
    bid: Any = None,
    ask: Any = None,
) -> Optional[float]:
    """Return bid-ask midpoint when book is valid and tight, else fall back to LTP."""
    ltp_val = _safe_pos_float(ltp)
    bid_val = _safe_float(bid)
    ask_val = _safe_float(ask)
    if bid_val is not None and ask_val is not None and 0.0 < bid_val <= ask_val:
        max_spread = max(5.0, 0.15 * ltp_val) if ltp_val is not None else 5.0
        mid = 0.5 * (bid_val + ask_val)
        if (ask_val - bid_val) <= max_spread and (
            ltp_val is None or abs(mid - ltp_val) <= max_spread
        ):
            return mid
    return ltp_val


def _make_snapshot(
    ts: datetime,
    raw_spot: Any,
    raw_ltp: Any,
    raw_iv: Any,
    raw_delta: Any,
    raw_vega: Any,
    raw_bid: Any = None,
    raw_ask: Any = None,
    raw_theta: Any = None,
    spot_from_chain: Optional[bool] = None,
) -> Optional[ContractSnapshot]:
    """Build a normalized ContractSnapshot or return None when required fields are invalid."""
    spot = _safe_pos_float(raw_spot)
    ltp = _effective_option_price(raw_ltp, raw_bid, raw_ask)
    iv = _safe_pos_float(raw_iv)
    if spot is None or ltp is None or iv is None:
        return None
    delta = _safe_float(raw_delta)
    vega = _safe_float(raw_vega)
    if vega is not None and vega < 0.0:
        vega = None
    theta = _safe_float(raw_theta)
    return ContractSnapshot(
        timestamp=ts,
        spot=spot,
        ltp=ltp,
        iv=iv,
        delta=delta,
        vega=vega,
        theta=theta,
        spot_from_chain=spot_from_chain,
    )


@dataclass(frozen=True)
class ContractSnapshot:
    """Point-in-time option contract quote and Greeks for a single strike/side."""

    timestamp: datetime
    spot: float
    ltp: float
    iv: float
    delta: Optional[float] = None
    vega: Optional[float] = None
    theta: Optional[float] = None
    spot_from_chain: Optional[bool] = None


@dataclass(frozen=True)
class IVOptionGateResult:
    """Outcome and diagnostic telemetry of the last-point IV & option gate."""

    allowed: bool
    reason_code: str
    summary: str
    strike: Optional[int] = None
    option_type: Optional[str] = None
    setup_type: Optional[str] = None
    direction: Optional[str] = None
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize gate outcome to a JSON-safe dictionary for context/audit logs."""
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "summary": self.summary,
            "strike": self.strike,
            "option_type": self.option_type,
            "setup_type": self.setup_type,
            "direction": self.direction,
            "metrics": dict(self.metrics),
        }


class ContractHistoryTracker:
    """Rolling per-contract ring buffer avoiding ATM strike-switch skew artifacts."""

    def __init__(self) -> None:
        self._session_date: Optional[date] = None
        self._contracts: dict[tuple[str, int, str], deque[ContractSnapshot]] = {}
        self._atm_avg_iv: deque[tuple[datetime, float]] = deque(maxlen=ATM_AVG_IV_MAXLEN)
        self._session_high_avg_iv: Optional[float] = None

    def reset_session(self, session_date: Optional[date]) -> None:
        """Clear intraday buffers when transitioning to a new IST trading session."""
        self._session_date = session_date
        self._contracts.clear()
        self._atm_avg_iv.clear()
        self._session_high_avg_iv = None

    def _append_contract_snapshot(
        self,
        key: tuple[str, int, str],
        snap: ContractSnapshot,
        maxlen: int,
    ) -> None:
        buf = self._contracts.get(key)
        if buf is None:
            buf = deque(maxlen=max(1, int(maxlen)))
            self._contracts[key] = buf
        if buf and snap.timestamp <= buf[-1].timestamp:
            return
        buf.append(snap)

    def observe(
        self,
        timestamp: datetime,
        spot: Any,
        full_chain: Optional[Sequence[dict[str, Any]]],
        atm: Any = None,
        *,
        strike_band_pts: float = STRIKE_BAND_PTS,
        maxlen: int = HISTORY_MAXLEN,
    ) -> None:
        """Record same-strike snapshots from full_chain (and atm fallback) on each tick."""
        if not isinstance(timestamp, datetime):
            return
        ts = normalize_ist_timestamp(timestamp)
        if self._session_date is None:
            self._session_date = ts.date()
        elif ts.date() != self._session_date:
            self.reset_session(ts.date())

        spot_val = _safe_pos_float(spot)
        if spot_val is None and atm is not None:
            spot_val = _safe_pos_float(getattr(atm, "spot_price", None))

        observed_any_from_chain = False
        atm_candidates: list[tuple[str, float, Optional[float], Optional[float]]] = []

        for row in full_chain or ():
            if not isinstance(row, dict):
                continue
            raw_strike = _safe_pos_float(row.get("strike"))
            if raw_strike is None or int(raw_strike) != raw_strike:
                continue
            strike = int(raw_strike)
            row_spot = _safe_pos_float(row.get("underlying_spot")) or spot_val
            if row_spot is not None and strike_band_pts > 0 and abs(strike - row_spot) > strike_band_pts:
                continue

            expiry = str(row.get("expiry_date") or "").strip()
            ce_iv = _safe_pos_float(row.get("ce_iv"))
            pe_iv = _safe_pos_float(row.get("pe_iv"))
            if row_spot is not None and (ce_iv is not None or pe_iv is not None):
                atm_candidates.append((expiry, abs(strike - row_spot), ce_iv, pe_iv))

            for side_lower, side_upper in (("ce", "CE"), ("pe", "PE")):
                snap = _make_snapshot(
                    ts,
                    row_spot,
                    row.get(f"{side_lower}_ltp"),
                    row.get(f"{side_lower}_iv"),
                    row.get(f"{side_lower}_delta"),
                    row.get(f"{side_lower}_vega"),
                    raw_bid=row.get(f"{side_lower}_bid"),
                    raw_ask=row.get(f"{side_lower}_ask"),
                    raw_theta=row.get(f"{side_lower}_theta"),
                    spot_from_chain=row.get("spot_from_chain"),
                )
                if snap is None:
                    continue
                self._append_contract_snapshot((expiry, strike, side_upper), snap, maxlen)
                observed_any_from_chain = True

        # Record ATM fallback if chain rows lacked LTP/IV, and compute session avg IV.
        atm_ce_iv, atm_pe_iv = _extract_atm_ivs(atm)
        if not observed_any_from_chain and atm is not None and spot_val is not None:
            for side_attr, side_upper in (("ce", "CE"), ("pe", "PE")):
                opt_row = getattr(atm, side_attr, None)
                if opt_row is None:
                    continue
                k_val = _safe_pos_float(getattr(opt_row, "strike", None))
                if k_val is None:
                    continue
                snap = _make_snapshot(
                    ts,
                    spot_val,
                    getattr(opt_row, "ltp", None),
                    getattr(opt_row, "iv", None),
                    getattr(opt_row, "delta", None),
                    getattr(opt_row, "vega", None),
                    raw_theta=getattr(opt_row, "theta", None),
                )
                if snap is None:
                    continue
                self._append_contract_snapshot(("", int(k_val), side_upper), snap, maxlen)

        avg_iv = _combine_ce_pe_iv(atm_ce_iv, atm_pe_iv)
        if avg_iv is None and atm_candidates:
            dated = [exp for exp, _, _, _ in atm_candidates if exp]
            nearest_exp = min(dated) if dated else None
            pool = (
                [c for c in atm_candidates if c[0] == nearest_exp]
                if nearest_exp is not None
                else atm_candidates
            )
            _, _, best_ce, best_pe = min(pool, key=lambda item: item[1])
            avg_iv = _combine_ce_pe_iv(best_ce, best_pe)

        if avg_iv is not None:
            if not self._atm_avg_iv or ts > self._atm_avg_iv[-1][0]:
                self._atm_avg_iv.append((ts, avg_iv))
            if self._session_high_avg_iv is None or avg_iv > self._session_high_avg_iv:
                self._session_high_avg_iv = avg_iv

    def _resolve_buffer(
        self, key: tuple[str, int, str]
    ) -> Optional[deque[ContractSnapshot]]:
        buf = self._contracts.get(key)
        if buf:
            return buf
        expiry, strike, side = key
        if expiry:
            return self._contracts.get(("", strike, side))
        matching = sorted(
            (
                (k_exp, candidate)
                for (k_exp, k_strike, k_side), candidate in self._contracts.items()
                if k_strike == strike and k_side == side and candidate
            ),
            key=lambda item: item[0],
        )
        return matching[0][1] if matching else None

    def latest_snapshot(self, key: tuple[str, int, str]) -> Optional[ContractSnapshot]:
        """Return the latest recorded snapshot for `key` (with expiry fallback)."""
        buf = self._resolve_buffer(key)
        return buf[-1] if buf else None

    def sample_ago(
        self,
        key: tuple[str, int, str],
        timestamp: datetime,
        minutes: int,
        tolerance_seconds: int = SAMPLE_TOLERANCE_SECONDS,
    ) -> Optional[ContractSnapshot]:
        """Return closest strictly prior contract snapshot near `minutes` ago."""
        buf = self._resolve_buffer(key)
        return _closest_prior(
            buf or (), timestamp, minutes, tolerance_seconds, lambda snap: snap.timestamp
        )

    def atm_avg_iv_sample_ago(
        self,
        timestamp: datetime,
        minutes: int = 1,
        tolerance_seconds: int = SAMPLE_TOLERANCE_SECONDS,
    ) -> Optional[tuple[datetime, float]]:
        """Return closest strictly prior `(sample_ts, avg_iv)` near `minutes` ago."""
        return _closest_prior(
            self._atm_avg_iv, timestamp, minutes, tolerance_seconds, lambda item: item[0]
        )

    def atm_avg_iv_ago(
        self,
        timestamp: datetime,
        minutes: int = 1,
        tolerance_seconds: int = SAMPLE_TOLERANCE_SECONDS,
    ) -> Optional[float]:
        """Return closest strictly prior ATM average IV near `minutes` ago."""
        hit = self.atm_avg_iv_sample_ago(timestamp, minutes, tolerance_seconds)
        return hit[1] if hit is not None else None

    def smoothed_iv_drift_15m(
        self,
        key: tuple[str, int, str],
        timestamp: datetime,
    ) -> Optional[float]:
        """Compute smoothed 15-minute same-strike IV drift (late mean minus early mean)."""
        buf = self._resolve_buffer(key)
        if not buf:
            return None
        ts = normalize_ist_timestamp(timestamp)
        cutoff = ts - timedelta(minutes=15)
        vals = [snap.iv for snap in buf if cutoff <= snap.timestamp <= ts]
        return _smoothed_window_diff(vals)

    def smoothed_atm_avg_iv_drift_15m(self, timestamp: datetime) -> Optional[float]:
        """Compute smoothed 15-minute ATM average IV drift as a same-strike fallback."""
        if not self._atm_avg_iv:
            return None
        ts = normalize_ist_timestamp(timestamp)
        cutoff = ts - timedelta(minutes=15)
        vals = [iv_val for sample_ts, iv_val in self._atm_avg_iv if cutoff <= sample_ts <= ts]
        return _smoothed_window_diff(vals)

    def session_drop_pct(
        self,
        current_avg_iv: Optional[float],
        timestamp: Optional[datetime] = None,
        anchor_ist: str = "09:30",
    ) -> Optional[float]:
        """Percentage change of current ATM average IV relative to anchored session high."""
        if current_avg_iv is None:
            return None
        ref_high: Optional[float] = None
        if timestamp is not None:
            ts_norm = normalize_ist_timestamp(timestamp)
            anchor_time = parse_ist_time(anchor_ist)
            if anchor_time is not None:
                post_anchor = [
                    iv_val
                    for sample_ts, iv_val in self._atm_avg_iv
                    if sample_ts.time() >= anchor_time and sample_ts <= ts_norm
                ]
                if post_anchor:
                    ref_high = max(post_anchor)
        if ref_high is None:
            ref_high = self._session_high_avg_iv
        if ref_high is None or ref_high <= 0.0:
            return None
        return ((current_avg_iv - ref_high) / ref_high) * 100.0

    def latest_atm_avg_iv(self) -> Optional[float]:
        """Return the most recently recorded ATM average IV, if any."""
        return self._atm_avg_iv[-1][1] if self._atm_avg_iv else None


def _smoothed_window_diff(values: Sequence[float]) -> Optional[float]:
    if len(values) < 4:
        return None
    k = min(3, len(values) // 2)
    return mean(values[-k:]) - mean(values[:k])


def _extract_atm_ivs(atm: Any) -> tuple[Optional[float], Optional[float]]:
    if atm is None:
        return None, None
    ce_row = getattr(atm, "ce", None)
    pe_row = getattr(atm, "pe", None)
    ce_iv = _safe_pos_float(getattr(ce_row, "iv", None)) if ce_row is not None else None
    pe_iv = _safe_pos_float(getattr(pe_row, "iv", None)) if pe_row is not None else None
    return ce_iv, pe_iv


def _combine_ce_pe_iv(ce_iv: Optional[float], pe_iv: Optional[float]) -> Optional[float]:
    if ce_iv is not None and pe_iv is not None:
        return (ce_iv + pe_iv) / 2.0
    return ce_iv if ce_iv is not None else pe_iv


def _same_strike_pair_ivs(
    expiry: str,
    strike: int,
    ts: datetime,
    full_chain: Optional[Sequence[dict[str, Any]]],
    atm: Any,
    tracker: ContractHistoryTracker,
) -> tuple[Optional[float], Optional[float]]:
    """Read current-tick CE and PE IV for the exact `(expiry, strike)` contract pair."""
    ce_iv: Optional[float] = None
    pe_iv: Optional[float] = None
    for row in full_chain or ():
        if not isinstance(row, dict):
            continue
        raw_k = _safe_pos_float(row.get("strike"))
        if raw_k is None or int(raw_k) != strike:
            continue
        row_exp = str(row.get("expiry_date") or "").strip()
        if expiry and row_exp and row_exp != expiry:
            continue
        ce_iv = _safe_pos_float(row.get("ce_iv"))
        pe_iv = _safe_pos_float(row.get("pe_iv"))
        if ce_iv is not None or pe_iv is not None:
            break

    if atm is not None and (ce_iv is None or pe_iv is None):
        for attr, is_ce in (("ce", True), ("pe", False)):
            opt_row = getattr(atm, attr, None)
            if opt_row is None:
                continue
            k_val = _safe_pos_float(getattr(opt_row, "strike", None))
            if k_val is not None and int(k_val) == strike:
                iv_val = _safe_pos_float(getattr(opt_row, "iv", None))
                if is_ce and ce_iv is None:
                    ce_iv = iv_val
                elif not is_ce and pe_iv is None:
                    pe_iv = iv_val

    if ce_iv is None:
        snap = tracker.latest_snapshot((expiry, strike, "CE"))
        ce_iv = snap.iv if (snap is not None and snap.timestamp == ts) else None
    if pe_iv is None:
        snap = tracker.latest_snapshot((expiry, strike, "PE"))
        pe_iv = snap.iv if (snap is not None and snap.timestamp == ts) else None
    return ce_iv, pe_iv


def _resolve_target_contract(
    signal: Any,
    full_chain: Optional[Sequence[dict[str, Any]]],
    atm: Any,
    config: Any,
) -> Optional[tuple[str, int, str, float, Optional[float], Optional[float], Optional[float], Optional[float], Optional[float]]]:
    """Select the exact contract that option sizing will trade (with ATM fallback)."""
    direction_val = getattr(getattr(signal, "direction", None), "value", None)
    trigger_price = _safe_pos_float(getattr(signal, "trigger_price", None))
    ts = getattr(signal, "timestamp", None)

    if direction_val in ("BULLISH", "BEARISH") and isinstance(full_chain, list):
        selected = _select_contract(
            direction_val,
            full_chain,
            as_of=ts,
            spot=trigger_price,
            config=config,
        )
        if selected is not None:
            row, strike, opt_type, ltp, greeks, _ = selected
            expiry = str(row.get("expiry_date") or "").strip()
            spot = _safe_pos_float(row.get("underlying_spot")) or trigger_price
            side_lower = str(opt_type).lower()
            price_now = _effective_option_price(
                ltp, row.get(f"{side_lower}_bid"), row.get(f"{side_lower}_ask")
            )
            theta_now = _safe_float(greeks.theta)
            return (
                expiry,
                int(strike),
                str(opt_type).upper(),
                float(greeks.iv),
                price_now,
                float(greeks.delta),
                float(greeks.vega),
                spot,
                theta_now,
            )

    if atm is not None and direction_val in ("BULLISH", "BEARISH"):
        opt_row = getattr(atm, "ce" if direction_val == "BULLISH" else "pe", None)
        if opt_row is not None:
            k_val = _safe_pos_float(getattr(opt_row, "strike", None))
            iv_val = _safe_pos_float(getattr(opt_row, "iv", None))
            if k_val is not None and iv_val is not None:
                ltp_val = _effective_option_price(getattr(opt_row, "ltp", None))
                delta_val = _safe_float(getattr(opt_row, "delta", None))
                vega_val = _safe_float(getattr(opt_row, "vega", None))
                if vega_val is not None and vega_val < 0.0:
                    vega_val = None
                theta_val = _safe_float(getattr(opt_row, "theta", None))
                spot_val = _safe_pos_float(getattr(atm, "spot_price", None)) or trigger_price
                return (
                    "",
                    int(k_val),
                    "CE" if direction_val == "BULLISH" else "PE",
                    iv_val,
                    ltp_val,
                    delta_val,
                    vega_val,
                    spot_val,
                    theta_val,
                )
    return None


def _evaluate_pillar_2_responsiveness(
    *,
    option_type: str,
    spot_now: Optional[float],
    ltp_now: Optional[float],
    delta_now: Optional[float],
    theta_now: Optional[float],
    ts: datetime,
    d1_price: Optional[float],
    s3: Optional[ContractSnapshot],
    s5: Optional[ContractSnapshot],
    d1_iv: Optional[float],
    d3_iv: Optional[float],
    d5_iv: Optional[float],
    tr15_iv: Optional[float],
    iv_crushing: bool,
    config: Any,
) -> tuple[Optional[str], Optional[str], bool, dict[str, Any]]:
    """Check whether the selected option actually translates spot moves into premium."""
    metrics: dict[str, Any] = {}
    if spot_now is None or ltp_now is None or delta_now is None or abs(delta_now) <= 0.0:
        return None, None, False, metrics

    flat_bleed_pts = float(getattr(config, "iv_gate_flat_spot_bleed_pts", -3.5))
    min_exp = float(getattr(config, "iv_gate_min_expected_d_ltp", 2.0))
    pullback_bleed_pts = float(getattr(config, "iv_gate_pullback_excess_bleed_pts", -2.0))
    rising_15m_iv = tr15_iv is not None and tr15_iv >= LOW_CAPTURE_RISING_15M_IV_EXEMPT
    sign = 1.0 if option_type == "CE" else -1.0
    abs_delta = abs(delta_now)
    strong_response = False
    veto_code: Optional[str] = None
    veto_summary: Optional[str] = None
    excess_5m: Optional[float] = None
    signed_d_spot_5m: Optional[float] = None

    for label, snap in (("3m", s3), ("5m", s5)):
        if snap is None or snap.ltp <= 0.0 or snap.spot <= 0.0:
            continue
        dt_sec = max(1.0, (ts - snap.timestamp).total_seconds())
        avg_delta = (
            0.5 * (abs_delta + abs(snap.delta))
            if (snap.delta is not None and abs(snap.delta) > 0.0)
            else abs_delta
        )
        theta_decay = abs(theta_now) * (dt_sec / 86400.0) if (theta_now is not None) else 0.0
        signed_d_spot = (spot_now - snap.spot) * sign
        actual_d_ltp = ltp_now - snap.ltp
        expected_d_ltp = (avg_delta * signed_d_spot) - theta_decay
        excess_d_ltp = actual_d_ltp - expected_d_ltp
        capture_ratio = (
            (actual_d_ltp / expected_d_ltp)
            if (signed_d_spot >= MIN_SPOT_MOVE_PTS and expected_d_ltp >= min_exp)
            else None
        )
        if label == "5m":
            excess_5m = excess_d_ltp
            signed_d_spot_5m = signed_d_spot
        metrics[f"resp_{label}"] = {
            "signed_d_spot": round(signed_d_spot, 2),
            "actual_d_ltp": round(actual_d_ltp, 2),
            "expected_d_ltp": round(expected_d_ltp, 2),
            "excess_d_ltp": round(excess_d_ltp, 2),
            "capture_ratio": _round_opt(capture_ratio, 3),
        }

        if signed_d_spot >= MIN_SPOT_MOVE_PTS:
            if actual_d_ltp <= 0.0 and veto_code is None:
                veto_code = "OPTION_BLEEDING_ON_FAVORABLE_SPOT"
                veto_summary = (
                    f"{label} spot moved +{signed_d_spot:.1f} pts favorably "
                    f"yet option changed {actual_d_ltp:+.2f} pts"
                )
            elif (
                capture_ratio is not None
                and capture_ratio < MIN_DELTA_CAPTURE_RATIO
                and veto_code is None
                and not rising_15m_iv
                and (
                    iv_crushing
                    or (d3_iv is not None and d3_iv < 0.0)
                    or (tr15_iv is not None and tr15_iv < -0.25)
                )
            ):
                veto_code = "OPTION_LOW_DELTA_CAPTURE"
                veto_summary = (
                    f"{label} option captured {capture_ratio * 100:.0f}% of delta move "
                    f"({actual_d_ltp:+.2f} vs exp {expected_d_ltp:+.2f}) while IV fell"
                )
            elif (
                veto_code is None
                and not rising_15m_iv
                and excess_d_ltp <= -1.0
                and d1_iv is not None
                and d1_iv <= -0.25
                and (capture_ratio is None or capture_ratio < RESPONSIVE_OVERRIDE_CAPTURE_RATIO)
                and (
                    iv_crushing
                    or d3_iv is None
                    or d3_iv <= 0.0
                    or (d1_price is not None and d1_price < 0.0)
                )
            ):
                veto_code = "OPTION_LOW_DELTA_CAPTURE"
                veto_summary = (
                    f"{label} option lagged expected move by {excess_d_ltp:+.2f} pts "
                    f"during sharp 1m IV drop ({d1_iv:+.2f})"
                )
            if (
                capture_ratio is not None
                and capture_ratio >= RESPONSIVE_OVERRIDE_CAPTURE_RATIO
                and actual_d_ltp >= RESPONSIVE_OVERRIDE_MIN_LTP_GAIN
            ):
                strong_response = True

    if veto_code is None and s5 is not None and s5.ltp > 0.0 and s5.spot > 0.0:
        assert signed_d_spot_5m is not None
        actual_d_ltp_5m = ltp_now - s5.ltp
        pct_change_5m = actual_d_ltp_5m / s5.ltp
        if (
            abs(signed_d_spot_5m) < MIN_SPOT_MOVE_PTS
            and d5_iv is not None
            and d5_iv < FLAT_SPOT_IV_DROP_5M
            and (actual_d_ltp_5m <= flat_bleed_pts or pct_change_5m <= FLAT_SPOT_BLEED_PCT)
        ):
            veto_code = "OPTION_BLEEDING_FLAT_SPOT"
            veto_summary = (
                f"5m spot flat ({signed_d_spot_5m:+.1f} pts) while option bled "
                f"{actual_d_ltp_5m:+.2f} pts ({pct_change_5m * 100:.1f}%) and IV {d5_iv:+.2f}"
            )
        elif (
            excess_5m is not None
            and signed_d_spot_5m <= -MIN_SPOT_MOVE_PTS
            and excess_5m <= pullback_bleed_pts
            and d5_iv is not None
            and d5_iv <= -0.25
            and tr15_iv is not None
            and tr15_iv <= -0.15
            and (d1_iv is None or d1_iv < PULLBACK_REBOUND_1M_IV)
        ):
            veto_code = "OPTION_EXCESS_BLEED_ON_PULLBACK"
            veto_summary = (
                f"5m pullback ({signed_d_spot_5m:+.1f} pts) with excess vega bleed "
                f"{excess_5m:+.2f} pts (d5={d5_iv:+.2f}, tr15={tr15_iv:+.2f})"
            )

    return veto_code, veto_summary, strong_response, metrics


def evaluate_iv_option_gate(
    signal: Any,
    full_chain: Optional[Sequence[dict[str, Any]]],
    atm: Any,
    tracker: ContractHistoryTracker,
    config: Any,
) -> IVOptionGateResult:
    """Evaluate real-time same-strike IV and option responsiveness for a signal."""
    setup_type = getattr(getattr(signal, "setup_type", None), "value", None)
    direction = getattr(getattr(signal, "direction", None), "value", None)

    if not getattr(config, "iv_option_gate_enabled", True):
        return IVOptionGateResult(
            allowed=True,
            reason_code="GATE_DISABLED",
            summary="IV & option gate disabled by config",
            setup_type=setup_type,
            direction=direction,
        )

    raw_ts = getattr(signal, "timestamp", None)
    if not isinstance(raw_ts, datetime):
        return IVOptionGateResult(
            allowed=True,
            reason_code="INSUFFICIENT_DATA",
            summary="Missing datetime signal timestamp; failing open",
            setup_type=setup_type,
            direction=direction,
        )
    ts = normalize_ist_timestamp(raw_ts)

    resolved = _resolve_target_contract(signal, full_chain, atm, config)
    if resolved is None:
        return IVOptionGateResult(
            allowed=True,
            reason_code="INSUFFICIENT_DATA",
            summary="Target contract IV unavailable; failing open",
            setup_type=setup_type,
            direction=direction,
        )
    expiry, strike, opt_type, iv_now, ltp_now, delta_now, vega_now, spot_now, theta_now = resolved
    key = (expiry, strike, opt_type)

    s1 = tracker.sample_ago(key, ts, 1)
    s3 = tracker.sample_ago(key, ts, 3)
    s5 = tracker.sample_ago(key, ts, 5)

    dt_1 = (ts - s1.timestamp).total_seconds() if s1 is not None else None
    dt_3 = (ts - s3.timestamp).total_seconds() if s3 is not None else None
    dt_5 = (ts - s5.timestamp).total_seconds() if s5 is not None else None
    d1_iv = (iv_now - s1.iv) / (dt_1 / 60.0) if (s1 is not None and dt_1 is not None and dt_1 > 0.0) else None
    d3_iv = (iv_now - s3.iv) / (dt_3 / 180.0) if (s3 is not None and dt_3 is not None and dt_3 > 0.0) else None
    d5_iv = (iv_now - s5.iv) / (dt_5 / 300.0) if (s5 is not None and dt_5 is not None and dt_5 > 0.0) else None
    d1_price = (ltp_now - s1.ltp) if (ltp_now is not None and s1 is not None) else None

    tr15_same = tracker.smoothed_iv_drift_15m(key, ts)
    tr15_avg = tracker.smoothed_atm_avg_iv_drift_15m(ts)
    tr15_iv = tr15_same if tr15_same is not None else tr15_avg
    vega_bleed_15m = (vega_now * tr15_iv) if (vega_now is not None and tr15_iv is not None) else None

    atm_ce_iv, atm_pe_iv = _extract_atm_ivs(atm)
    current_avg_iv = _combine_ce_pe_iv(atm_ce_iv, atm_pe_iv)
    if current_avg_iv is None:
        current_avg_iv = tracker.latest_atm_avg_iv()
    anchor_ist = getattr(config, "iv_gate_session_high_anchor_ist", "09:30")
    session_drop_pct = tracker.session_drop_pct(
        current_avg_iv, timestamp=ts, anchor_ist=anchor_ist
    )

    # Prefer same-strike CE+PE average 1m delta so 50-pt ATM switches never fake a skew drop.
    pair_ce_now, pair_pe_now = _same_strike_pair_ivs(expiry, strike, ts, full_chain, atm, tracker)
    pair_ce_1m = tracker.sample_ago((expiry, strike, "CE"), ts, 1)
    pair_pe_1m = tracker.sample_ago((expiry, strike, "PE"), ts, 1)
    if (
        pair_ce_now is not None
        and pair_pe_now is not None
        and pair_ce_1m is not None
        and pair_pe_1m is not None
    ):
        raw_d1_avg = ((pair_ce_now + pair_pe_now) / 2.0) - ((pair_ce_1m.iv + pair_pe_1m.iv) / 2.0)
        dt_pair_1 = 0.5 * (
            (ts - pair_ce_1m.timestamp).total_seconds()
            + (ts - pair_pe_1m.timestamp).total_seconds()
        )
        d1_avg_iv = raw_d1_avg / (dt_pair_1 / 60.0) if dt_pair_1 > 0.0 else raw_d1_avg
    else:
        prev_avg_sample = tracker.atm_avg_iv_sample_ago(ts, 1)
        if current_avg_iv is not None and prev_avg_sample is not None:
            prev_ts, prev_1m_avg = prev_avg_sample
            raw_d1_avg = current_avg_iv - prev_1m_avg
            dt_avg_1 = (ts - prev_ts).total_seconds()
            d1_avg_iv = raw_d1_avg / (dt_avg_1 / 60.0) if dt_avg_1 > 0.0 else raw_d1_avg
        else:
            d1_avg_iv = None

    if all(v is None for v in (d1_iv, d3_iv, d5_iv, tr15_iv)):
        return IVOptionGateResult(
            allowed=True,
            reason_code="INSUFFICIENT_HISTORY",
            summary=f"{strike} {opt_type} has insufficient history; failing open",
            strike=strike,
            option_type=opt_type,
            setup_type=setup_type,
            direction=direction,
            metrics={"iv_now": _round_opt(iv_now)},
        )

    vega_bleed_thresh = float(getattr(config, "iv_gate_vega_bleed_15m_pts", -2.5))

    fake_skew_bar = (
        d1_iv is not None
        and 0.0 < d1_iv < FAKE_FLIP_MAX_1M_IV
        and d1_avg_iv is not None
        and d1_avg_iv <= 0.0
    )
    genuine_1m_flip = (
        d1_iv is not None
        and d1_iv >= REBOUND_1M_OVERRIDE
        and not fake_skew_bar
    )

    sustained_bleed = (
        (
            (tr15_iv is not None and tr15_iv <= SUSTAINED_15M_DROP)
            or (vega_bleed_15m is not None and vega_bleed_15m <= vega_bleed_thresh)
        )
        and (d1_iv is not None and d1_iv < 0.0)
        and (d3_iv is None or d3_iv <= 0.0)
    )
    deep_session_crush = (
        session_drop_pct is not None
        and session_drop_pct <= DEEP_SESSION_DROP_PCT
        and d1_iv is not None
        and d1_iv <= DEEP_SESSION_1M_DROP
    )
    fake_single_side_flip = (
        (
            (session_drop_pct is not None and session_drop_pct <= FAKE_FLIP_SESSION_DROP_PCT)
            or (tr15_iv is not None and tr15_iv <= FAKE_FLIP_15M_DROP)
        )
        and fake_skew_bar
    )
    acute_hard_crash = d1_iv is not None and d1_iv <= -0.45
    acute_mild_crush = (
        d3_iv is not None and d3_iv <= -0.30 and d1_iv is not None and d1_iv <= -0.15
    )
    prelim_crush = (not genuine_1m_flip) and (
        sustained_bleed
        or deep_session_crush
        or fake_single_side_flip
        or acute_hard_crash
        or acute_mild_crush
    )

    p2_kwargs: dict[str, Any] = {
        "option_type": opt_type,
        "spot_now": spot_now,
        "ltp_now": ltp_now,
        "delta_now": delta_now,
        "theta_now": theta_now,
        "ts": ts,
        "d1_price": d1_price,
        "s3": s3,
        "s5": s5,
        "d1_iv": d1_iv,
        "d3_iv": d3_iv,
        "d5_iv": d5_iv,
        "tr15_iv": tr15_iv,
        "config": config,
    }
    p2_code, p2_summary, strong_response, resp_metrics = _evaluate_pillar_2_responsiveness(
        **p2_kwargs,
        iv_crushing=prelim_crush,
    )

    resp_5m_metrics = resp_metrics.get("resp_5m") or {}
    excess_5m = resp_5m_metrics.get("excess_d_ltp")
    signed_d_spot_5m = resp_5m_metrics.get("signed_d_spot")
    acute_mild_exempt = (
        tr15_iv is not None
        and tr15_iv > 0.0
        and excess_5m is not None
        and excess_5m >= 0.0
    )
    acute_iv_crush = acute_hard_crash or (acute_mild_crush and not acute_mild_exempt)
    crush_candidate = (
        sustained_bleed or deep_session_crush or fake_single_side_flip or acute_iv_crush
    )

    sustained_3m_flip = (
        d3_iv is not None
        and d3_iv >= REBOUND_3M_OVERRIDE
        and not fake_skew_bar
        and (
            d1_iv is None
            or d1_iv >= -0.10
            or strong_response
            or (d1_price is not None and d1_price >= 0.0)
        )
    )
    iv_rebounding = genuine_1m_flip or sustained_3m_flip
    iv_crushing = (not iv_rebounding) and crush_candidate
    if not iv_crushing and prelim_crush and p2_code == "OPTION_LOW_DELTA_CAPTURE":
        p2_code, p2_summary, strong_response, resp_metrics = _evaluate_pillar_2_responsiveness(
            **p2_kwargs,
            iv_crushing=False,
        )
        resp_5m_metrics = resp_metrics.get("resp_5m") or {}
        signed_d_spot_5m = resp_5m_metrics.get("signed_d_spot")

    metrics: dict[str, Any] = {
        "iv_now": _round_opt(iv_now),
        "d1_iv": _round_opt(d1_iv),
        "d3_iv": _round_opt(d3_iv),
        "d5_iv": _round_opt(d5_iv),
        "d1_avg_iv": _round_opt(d1_avg_iv),
        "tr15_iv": _round_opt(tr15_iv),
        "vega_bleed_15m": _round_opt(vega_bleed_15m, 3),
        "session_drop_pct": _round_opt(session_drop_pct, 2),
        "iv_rebounding": iv_rebounding,
        "strong_option_response": strong_response,
        **resp_metrics,
    }

    if p2_code is not None:
        return IVOptionGateResult(
            allowed=False,
            reason_code=p2_code,
            summary=f"{strike} {opt_type}: {p2_summary}",
            strike=strike,
            option_type=opt_type,
            setup_type=setup_type,
            direction=direction,
            metrics=metrics,
        )

    if iv_crushing:
        only_sustained_or_acute = (
            (sustained_bleed or acute_iv_crush)
            and not deep_session_crush
            and not fake_single_side_flip
        )
        try:
            expiry_date = date.fromisoformat(expiry) if expiry else None
        except ValueError:
            expiry_date = None
        is_0dte = expiry_date is not None and expiry_date == ts.date()
        deep_crush_0dte_override = (
            is_0dte
            and deep_session_crush
            and not fake_single_side_flip
            and strong_response
            and (d1_price is None or d1_price >= 0.0)
            and (
                signed_d_spot_5m is not None
                and signed_d_spot_5m >= DEEP_CRUSH_OVERRIDE_MIN_5M_SPOT_PTS
            )
        )
        if (only_sustained_or_acute and strong_response) or deep_crush_0dte_override:
            return IVOptionGateResult(
                allowed=True,
                reason_code="OPTION_RESPONSIVE_OVERRIDE",
                summary=f"{strike} {opt_type}: strong option delta capture overrode IV crush",
                strike=strike,
                option_type=opt_type,
                setup_type=setup_type,
                direction=direction,
                metrics=metrics,
            )
        if deep_session_crush:
            code = "DEEP_SESSION_IV_CRUSH"
            summary = (
                f"{strike} {opt_type}: session IV {session_drop_pct:.1f}% from high "
                f"with active 1m drop {d1_iv:+.2f}"
            )
        elif fake_single_side_flip:
            code = "FAKE_SINGLE_SIDE_IV_FLIP"
            summary = (
                f"{strike} {opt_type}: 1m IV flipped {d1_iv:+.2f} while same-strike avg IV "
                f"fell {d1_avg_iv:+.2f} in falling regime"
            )
        elif acute_iv_crush:
            code = "ACUTE_IV_CRUSH"
            summary = (
                f"{strike} {opt_type}: acute short-horizon IV crush "
                f"(d1={_format_signed(d1_iv)}, d3={_format_signed(d3_iv)})"
            )
        else:
            code = "SUSTAINED_15M_BLEED"
            summary = (
                f"{strike} {opt_type}: sustained IV bleed (tr15={_format_signed(tr15_iv)}, "
                f"vega_bleed={_format_signed(vega_bleed_15m)}, d1={_format_signed(d1_iv)})"
            )
        return IVOptionGateResult(
            allowed=False,
            reason_code=code,
            summary=summary,
            strike=strike,
            option_type=opt_type,
            setup_type=setup_type,
            direction=direction,
            metrics=metrics,
        )

    falling_background = (
        (session_drop_pct is not None and session_drop_pct <= -10.0)
        or (tr15_iv is not None and tr15_iv <= -0.25)
    )
    if iv_rebounding and falling_background:
        return IVOptionGateResult(
            allowed=True,
            reason_code="IV_SUDDEN_REBOUND_OVERRIDE",
            summary=(
                f"{strike} {opt_type}: sudden IV rebound "
                f"(d1={_format_signed(d1_iv)}, d3={_format_signed(d3_iv)}) confirmed"
            ),
            strike=strike,
            option_type=opt_type,
            setup_type=setup_type,
            direction=direction,
            metrics=metrics,
        )

    return IVOptionGateResult(
        allowed=True,
        reason_code="IV_HEALTHY",
        summary=f"{strike} {opt_type}: IV & option responsiveness healthy",
        strike=strike,
        option_type=opt_type,
        setup_type=setup_type,
        direction=direction,
        metrics=metrics,
    )
