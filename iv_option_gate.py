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
from typing import Any, Optional, Sequence

from oi_watch_context import normalize_ist_timestamp
from options_math import _select_contract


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


@dataclass(frozen=True)
class ContractSnapshot:
    """Point-in-time option contract quote and Greeks for a single strike/side."""

    timestamp: datetime
    spot: float
    ltp: float
    iv: float
    delta: Optional[float] = None
    vega: Optional[float] = None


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
        self._atm_avg_iv: deque[tuple[datetime, float]] = deque(maxlen=400)
        self._session_high_avg_iv: Optional[float] = None
        self._session_open_avg_iv: Optional[float] = None

    def reset_session(self, session_date: Optional[date]) -> None:
        """Clear intraday buffers when transitioning to a new IST trading session."""
        self._session_date = session_date
        self._contracts.clear()
        self._atm_avg_iv.clear()
        self._session_high_avg_iv = None
        self._session_open_avg_iv = None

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
        strike_band_pts: float = 300.0,
        maxlen: int = 45,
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
        atm_candidates: list[tuple[float, Optional[float], Optional[float]]] = []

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
                atm_candidates.append((abs(strike - row_spot), ce_iv, pe_iv))

            for side_lower, side_upper in (("ce", "CE"), ("pe", "PE")):
                iv = _safe_pos_float(row.get(f"{side_lower}_iv"))
                ltp = _safe_pos_float(row.get(f"{side_lower}_ltp"))
                if iv is None or ltp is None or row_spot is None:
                    continue
                delta = _safe_float(row.get(f"{side_lower}_delta"))
                vega = _safe_float(row.get(f"{side_lower}_vega"))
                if vega is not None and vega < 0.0:
                    vega = None
                snap = ContractSnapshot(
                    timestamp=ts,
                    spot=row_spot,
                    ltp=ltp,
                    iv=iv,
                    delta=delta,
                    vega=vega,
                )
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
                iv = _safe_pos_float(getattr(opt_row, "iv", None))
                ltp = _safe_pos_float(getattr(opt_row, "ltp", None))
                if k_val is None or iv is None or ltp is None:
                    continue
                delta = _safe_float(getattr(opt_row, "delta", None))
                vega = _safe_float(getattr(opt_row, "vega", None))
                if vega is not None and vega < 0.0:
                    vega = None
                snap = ContractSnapshot(
                    timestamp=ts, spot=spot_val, ltp=ltp, iv=iv, delta=delta, vega=vega,
                )
                self._append_contract_snapshot(("", int(k_val), side_upper), snap, maxlen)

        avg_iv = _combine_ce_pe_iv(atm_ce_iv, atm_pe_iv)
        if avg_iv is None and atm_candidates:
            _, best_ce, best_pe = min(atm_candidates, key=lambda item: item[0])
            avg_iv = _combine_ce_pe_iv(best_ce, best_pe)

        if avg_iv is not None:
            if not self._atm_avg_iv or ts > self._atm_avg_iv[-1][0]:
                self._atm_avg_iv.append((ts, avg_iv))
            if self._session_open_avg_iv is None:
                self._session_open_avg_iv = avg_iv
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
        for (k_exp, k_strike, k_side), candidate in self._contracts.items():
            if k_strike == strike and k_side == side and candidate:
                return candidate
        return None

    def sample_ago(
        self,
        key: tuple[str, int, str],
        timestamp: datetime,
        minutes: int,
        tolerance_seconds: int = 45,
    ) -> Optional[ContractSnapshot]:
        """Return closest strictly prior contract snapshot near `minutes` ago."""
        buf = self._resolve_buffer(key)
        if not buf:
            return None
        ts = normalize_ist_timestamp(timestamp)
        target_sec = minutes * 60.0
        best_dist: Optional[float] = None
        best_snap: Optional[ContractSnapshot] = None
        for snap in buf:
            age = (ts - snap.timestamp).total_seconds()
            if age <= 0.0:
                continue
            dist = abs(age - target_sec)
            if dist <= tolerance_seconds and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_snap = snap
        return best_snap

    def atm_avg_iv_ago(
        self,
        timestamp: datetime,
        minutes: int = 1,
        tolerance_seconds: int = 45,
    ) -> Optional[float]:
        """Return closest strictly prior ATM average IV near `minutes` ago."""
        if not self._atm_avg_iv:
            return None
        ts = normalize_ist_timestamp(timestamp)
        target_sec = minutes * 60.0
        best_dist: Optional[float] = None
        best_iv: Optional[float] = None
        for sample_ts, iv_val in self._atm_avg_iv:
            age = (ts - sample_ts).total_seconds()
            if age <= 0.0:
                continue
            dist = abs(age - target_sec)
            if dist <= tolerance_seconds and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_iv = iv_val
        return best_iv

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

    def session_drop_pct(self, current_avg_iv: Optional[float]) -> Optional[float]:
        """Percentage change of current ATM average IV relative to session high."""
        if (
            current_avg_iv is None
            or self._session_high_avg_iv is None
            or self._session_high_avg_iv <= 0.0
        ):
            return None
        return ((current_avg_iv - self._session_high_avg_iv) / self._session_high_avg_iv) * 100.0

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


def _resolve_target_contract(
    signal: Any,
    full_chain: Optional[Sequence[dict[str, Any]]],
    atm: Any,
    config: Any,
) -> Optional[tuple[str, int, str, float, Optional[float], Optional[float], Optional[float], Optional[float]]]:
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
            return (
                expiry,
                int(strike),
                str(opt_type).upper(),
                float(greeks.iv),
                float(ltp),
                float(greeks.delta),
                float(greeks.vega),
                spot,
            )

    if atm is not None and direction_val in ("BULLISH", "BEARISH"):
        opt_row = getattr(atm, "ce" if direction_val == "BULLISH" else "pe", None)
        if opt_row is not None:
            k_val = _safe_pos_float(getattr(opt_row, "strike", None))
            iv_val = _safe_pos_float(getattr(opt_row, "iv", None))
            if k_val is not None and iv_val is not None:
                ltp_val = _safe_pos_float(getattr(opt_row, "ltp", None))
                delta_val = _safe_float(getattr(opt_row, "delta", None))
                vega_val = _safe_float(getattr(opt_row, "vega", None))
                if vega_val is not None and vega_val < 0.0:
                    vega_val = None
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
                )
    return None


def _evaluate_pillar_2_responsiveness(
    *,
    option_type: str,
    spot_now: Optional[float],
    ltp_now: Optional[float],
    delta_now: Optional[float],
    s3: Optional[ContractSnapshot],
    s5: Optional[ContractSnapshot],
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

    min_spot_move = float(getattr(config, "iv_gate_min_spot_move_pts", 6.0))
    min_capture = float(getattr(config, "iv_gate_min_delta_capture_ratio", 0.40))
    override_capture = float(getattr(config, "iv_gate_responsive_override_capture_ratio", 0.75))
    override_min_gain = float(getattr(config, "iv_gate_responsive_override_min_ltp_gain", 3.0))
    flat_bleed_pts = float(getattr(config, "iv_gate_flat_spot_bleed_pts", -3.5))
    flat_bleed_pct = float(getattr(config, "iv_gate_flat_spot_bleed_pct", -0.06))
    flat_iv_drop_5m = float(getattr(config, "iv_gate_flat_spot_iv_drop_5m", -0.20))

    sign = 1.0 if option_type == "CE" else -1.0
    abs_delta = abs(delta_now)
    strong_response = False
    veto_code: Optional[str] = None
    veto_summary: Optional[str] = None

    for label, snap in (("3m", s3), ("5m", s5)):
        if snap is None or snap.ltp <= 0.0 or snap.spot <= 0.0:
            continue
        signed_d_spot = (spot_now - snap.spot) * sign
        actual_d_ltp = ltp_now - snap.ltp
        expected_d_ltp = abs_delta * signed_d_spot
        capture_ratio = (actual_d_ltp / expected_d_ltp) if expected_d_ltp > 0.0 else None
        metrics[f"resp_{label}"] = {
            "signed_d_spot": round(signed_d_spot, 2),
            "actual_d_ltp": round(actual_d_ltp, 2),
            "expected_d_ltp": round(expected_d_ltp, 2),
            "capture_ratio": _round_opt(capture_ratio, 3),
        }

        if signed_d_spot >= min_spot_move and expected_d_ltp > 0.0 and capture_ratio is not None:
            if actual_d_ltp <= 0.0 and veto_code is None:
                veto_code = "OPTION_BLEEDING_ON_FAVORABLE_SPOT"
                veto_summary = (
                    f"{label} spot moved +{signed_d_spot:.1f} pts favorably "
                    f"yet option changed {actual_d_ltp:+.2f} pts"
                )
            elif (
                capture_ratio < min_capture
                and veto_code is None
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
            if capture_ratio >= override_capture and actual_d_ltp >= override_min_gain:
                strong_response = True

    if veto_code is None and s5 is not None and s5.ltp > 0.0 and s5.spot > 0.0:
        signed_d_spot_5m = (spot_now - s5.spot) * sign
        actual_d_ltp_5m = ltp_now - s5.ltp
        pct_change_5m = actual_d_ltp_5m / s5.ltp
        if (
            abs(signed_d_spot_5m) < min_spot_move
            and d5_iv is not None
            and d5_iv < flat_iv_drop_5m
            and (actual_d_ltp_5m <= flat_bleed_pts or pct_change_5m <= flat_bleed_pct)
        ):
            veto_code = "OPTION_BLEEDING_FLAT_SPOT"
            veto_summary = (
                f"5m spot flat ({signed_d_spot_5m:+.1f} pts) while option bled "
                f"{actual_d_ltp_5m:+.2f} pts ({pct_change_5m * 100:.1f}%) and IV {d5_iv:+.2f}"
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
    expiry, strike, opt_type, iv_now, ltp_now, delta_now, vega_now, spot_now = resolved
    key = (expiry, strike, opt_type)

    tol = int(getattr(config, "iv_gate_sample_tolerance_seconds", 45))
    s1 = tracker.sample_ago(key, ts, 1, tol)
    s3 = tracker.sample_ago(key, ts, 3, tol)
    s5 = tracker.sample_ago(key, ts, 5, tol)

    d1_iv = (iv_now - s1.iv) if s1 is not None else None
    d3_iv = (iv_now - s3.iv) if s3 is not None else None
    d5_iv = (iv_now - s5.iv) if s5 is not None else None

    tr15_same = tracker.smoothed_iv_drift_15m(key, ts)
    tr15_avg = tracker.smoothed_atm_avg_iv_drift_15m(ts)
    tr15_iv = tr15_same if tr15_same is not None else tr15_avg
    vega_bleed_15m = (vega_now * tr15_iv) if (vega_now is not None and tr15_iv is not None) else None

    atm_ce_iv, atm_pe_iv = _extract_atm_ivs(atm)
    current_avg_iv = _combine_ce_pe_iv(atm_ce_iv, atm_pe_iv)
    if current_avg_iv is None:
        current_avg_iv = tracker.latest_atm_avg_iv()
    session_drop_pct = tracker.session_drop_pct(current_avg_iv)
    prev_1m_avg = tracker.atm_avg_iv_ago(ts, 1, tol)
    d1_avg_iv = (current_avg_iv - prev_1m_avg) if (current_avg_iv is not None and prev_1m_avg is not None) else None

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

    # Pillar 1 thresholds
    sust_15m_thresh = float(getattr(config, "iv_gate_sustained_15m_drop", -0.50))
    vega_bleed_thresh = float(getattr(config, "iv_gate_vega_bleed_15m_pts", -2.5))
    deep_sess_pct = float(getattr(config, "iv_gate_deep_session_drop_pct", -20.0))
    deep_sess_1m = float(getattr(config, "iv_gate_deep_session_1m_drop", -0.35))
    fake_flip_sess_pct = float(getattr(config, "iv_gate_fake_flip_session_drop_pct", -15.0))
    fake_flip_15m = float(getattr(config, "iv_gate_fake_flip_15m_drop", -0.35))
    rebound_1m = float(getattr(config, "iv_gate_rebound_1m_override", 0.25))
    rebound_3m = float(getattr(config, "iv_gate_rebound_3m_override", 0.25))

    fake_skew_bar = (
        d1_iv is not None
        and d1_iv > 0.0
        and d1_avg_iv is not None
        and d1_avg_iv <= 0.0
    )
    genuine_1m_flip = (
        d1_iv is not None
        and d1_iv >= rebound_1m
        and not fake_skew_bar
    )
    sustained_3m_flip = d3_iv is not None and d3_iv >= rebound_3m and not fake_skew_bar
    iv_rebounding = genuine_1m_flip or sustained_3m_flip

    sustained_bleed = (
        (
            (tr15_iv is not None and tr15_iv <= sust_15m_thresh)
            or (vega_bleed_15m is not None and vega_bleed_15m <= vega_bleed_thresh)
        )
        and (d1_iv is not None and d1_iv < 0.0)
        and (d3_iv is None or d3_iv <= 0.0)
    )
    deep_session_crush = (
        session_drop_pct is not None
        and session_drop_pct <= deep_sess_pct
        and d1_iv is not None
        and d1_iv <= deep_sess_1m
    )
    fake_single_side_flip = (
        (
            (session_drop_pct is not None and session_drop_pct <= fake_flip_sess_pct)
            or (tr15_iv is not None and tr15_iv <= fake_flip_15m)
        )
        and d1_iv is not None
        and d1_iv > 0.0
        and d1_avg_iv is not None
        and d1_avg_iv <= 0.0
    )
    iv_crushing = (not iv_rebounding) and (
        sustained_bleed or deep_session_crush or fake_single_side_flip
    )

    p2_code, p2_summary, strong_response, resp_metrics = _evaluate_pillar_2_responsiveness(
        option_type=opt_type,
        spot_now=spot_now,
        ltp_now=ltp_now,
        delta_now=delta_now,
        s3=s3,
        s5=s5,
        d3_iv=d3_iv,
        d5_iv=d5_iv,
        tr15_iv=tr15_iv,
        iv_crushing=iv_crushing,
        config=config,
    )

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
        only_sustained = sustained_bleed and not deep_session_crush and not fake_single_side_flip
        if only_sustained and strong_response:
            return IVOptionGateResult(
                allowed=True,
                reason_code="OPTION_RESPONSIVE_OVERRIDE",
                summary=f"{strike} {opt_type}: strong option delta capture overrode 15m IV drift",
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
                f"{strike} {opt_type}: 1m IV flipped {d1_iv:+.2f} while ATM avg IV "
                f"fell {d1_avg_iv:+.2f} in falling regime"
            )
        else:
            code = "SUSTAINED_15M_BLEED"
            summary = (
                f"{strike} {opt_type}: sustained IV bleed (tr15={tr15_iv:+.2f}, "
                f"vega_bleed={vega_bleed_15m if vega_bleed_15m is not None else 0.0:+.2f}, "
                f"d1={d1_iv:+.2f})"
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
            summary=f"{strike} {opt_type}: sudden IV rebound (d1={d1_iv}, d3={d3_iv}) confirmed",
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
