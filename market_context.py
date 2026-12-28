"""Read-only NIFTY market-context observer (TASK-100).

Reuses the already-fetched option chain and ATM snapshot from ARES's main loop
to persist a single-row NIFTY market context (intraday ATM IV behavior plus
holistic, non-cancelling CE/PE OI walls and deterministic bias evidence).

Never invokes Dhan APIs, never mutates input chain/ATM objects, and never
modifies existing ARES detectors, watch cancellation, signals, or Discord alerts.
"""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import date, datetime, time, timedelta
import logging
from math import ceil
from typing import Any, Optional, Sequence

from postgrest.types import ReturnMethod

from config import settings
from iv_option_gate import (
    ATM_AVG_IV_MAXLEN,
    DEEP_SESSION_1M_DROP,
    DEEP_SESSION_DROP_PCT,
    REBOUND_1M_OVERRIDE,
    REBOUND_3M_OVERRIDE,
    SUSTAINED_15M_DROP,
    _closest_prior,
    _combine_ce_pe_iv,
    _extract_atm_ivs,
    _safe_float,
    _safe_pos_float,
    _smoothed_window_diff,
)
from oi_watch_context import normalize_ist_timestamp, parse_ist_time

logger = logging.getLogger(__name__)

SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)
IV_SERIES_MAXLEN = 385
WALL_SIDE_LIMIT = 5
MAX_WALLS_PER_SIDE = 8
SAMPLE_TOLERANCE_SECONDS = 90

_REGIME_LABELS = {
    "RISING": "IV rising",
    "STABLE": "IV stable",
    "SOFTENING": "IV softening",
    "CRUSHING": "IV crushing",
    "REBOUNDING": "IV rebounding",
    "INSUFFICIENT_HISTORY": "Building IV history",
}

_STRUCTURE_LABELS = {
    "RANGE_BOUND": "Range-bound walls",
    "CALL_WALL_PRESSURE": "Call wall pressure",
    "PUT_WALL_SUPPORT": "Put wall support",
    "WALL_UNWINDING_UP": "Call wall unwinding",
    "WALL_UNWINDING_DOWN": "Put wall unwinding",
    "BALANCED": "Balanced OI structure",
}


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return round(value, digits) if value is not None else None


def _fmt_lakhs(oi: Optional[int]) -> str:
    if oi is None:
        return "—"
    return f"{oi / 100_000.0:.1f}L"


def _fmt_signed_pct(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.1f}%"


def _minute_iso(ts: datetime) -> str:
    return normalize_ist_timestamp(ts).replace(second=0, microsecond=0).isoformat(timespec="minutes")


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return normalize_ist_timestamp(datetime.fromisoformat(text))
    except ValueError:
        return None


def _normalize_expiry(expiry_date: Any) -> Optional[str]:
    if expiry_date is None:
        return None
    if isinstance(expiry_date, datetime):
        return expiry_date.date().isoformat()
    if isinstance(expiry_date, date):
        return expiry_date.isoformat()
    text = str(expiry_date).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def _extract_nearest_expiry_rows(
    full_chain: Sequence[dict[str, Any]],
    expiry_date: Any,
) -> tuple[Optional[str], list[dict[str, Any]]]:
    expiry = _normalize_expiry(expiry_date)
    if expiry is None:
        dates = sorted(
            {
                d
                for row in full_chain
                if isinstance(row, dict)
                for d in [_normalize_expiry(row.get("expiry_date"))]
                if d is not None
            }
        )
        expiry = dates[0] if dates else None

    rows: list[dict[str, Any]] = []
    for row in full_chain:
        if not isinstance(row, dict):
            continue
        row_exp = _normalize_expiry(row.get("expiry_date"))
        if expiry is not None and row_exp is not None and row_exp != expiry:
            continue
        strike = _safe_pos_float(row.get("strike"))
        if strike is None or int(strike) != strike:
            continue
        rows.append(row)
    return expiry, rows


def _resolve_atm_ivs(
    atm: Any,
    rows: Sequence[dict[str, Any]],
    spot: float,
) -> tuple[Optional[float], Optional[float], Optional[float]]:
    ce_iv, pe_iv = _extract_atm_ivs(atm)
    avg_iv = _combine_ce_pe_iv(ce_iv, pe_iv)
    if avg_iv is None and rows:
        candidates = [
            (
                abs(float(row["strike"]) - spot),
                _safe_pos_float(row.get("ce_iv")),
                _safe_pos_float(row.get("pe_iv")),
            )
            for row in rows
        ]
        valid = [c for c in candidates if c[1] is not None or c[2] is not None]
        if valid:
            _, best_ce, best_pe = min(valid, key=lambda item: item[0])
            ce_iv = ce_iv if ce_iv is not None else best_ce
            pe_iv = pe_iv if pe_iv is not None else best_pe
            avg_iv = _combine_ce_pe_iv(ce_iv, pe_iv)
    return avg_iv, ce_iv, pe_iv


def _classify_iv_regime(
    *,
    d1_iv: Optional[float],
    d3_iv: Optional[float],
    d5_iv: Optional[float],
    tr15_iv: Optional[float],
    session_drop_pct: Optional[float],
) -> str:
    if all(v is None for v in (d1_iv, d3_iv, d5_iv, tr15_iv)):
        return "INSUFFICIENT_HISTORY"

    rebound_signal = (
        (d1_iv is not None and d1_iv >= REBOUND_1M_OVERRIDE)
        or (
            d3_iv is not None
            and d3_iv >= REBOUND_3M_OVERRIDE
            and (d1_iv is None or d1_iv >= -0.10)
        )
    )
    falling_background = (
        (session_drop_pct is not None and session_drop_pct <= -10.0)
        or (tr15_iv is not None and tr15_iv <= -0.25)
    )
    if rebound_signal and falling_background:
        return "REBOUNDING"

    sustained_bleed = (
        tr15_iv is not None
        and tr15_iv <= SUSTAINED_15M_DROP
        and (d1_iv is None or d1_iv < 0.0)
    )
    deep_crush = (
        session_drop_pct is not None
        and session_drop_pct <= DEEP_SESSION_DROP_PCT
        and d1_iv is not None
        and d1_iv <= DEEP_SESSION_1M_DROP
    )
    acute_crush = (
        (d1_iv is not None and d1_iv <= -0.45)
        or (
            d3_iv is not None
            and d3_iv <= -0.30
            and d1_iv is not None
            and d1_iv <= -0.15
        )
    )
    if sustained_bleed or deep_crush or acute_crush:
        return "CRUSHING"

    rising = (
        (tr15_iv is not None and tr15_iv >= 0.25 and (d1_iv is None or d1_iv >= -0.10))
        or (d3_iv is not None and d3_iv >= 0.20 and d1_iv is not None and d1_iv > 0.0)
        or (d1_iv is not None and d1_iv >= REBOUND_1M_OVERRIDE)
    )
    if rising:
        return "RISING"

    softening = (
        (tr15_iv is not None and tr15_iv <= -0.20 and (d1_iv is None or d1_iv <= 0.05))
        or (d3_iv is not None and d3_iv <= -0.15 and (d1_iv is None or d1_iv < 0.0))
        or (
            session_drop_pct is not None
            and session_drop_pct <= -10.0
            and (d1_iv is None or d1_iv <= 0.0)
        )
    )
    if softening:
        return "SOFTENING"

    return "STABLE"


def _percentile_nearest_rank(values: Sequence[int], q: float = 0.85) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, ceil(q * len(ordered)))
    return ordered[min(len(ordered) - 1, rank - 1)]


def _wall_status(
    *,
    side: str,
    strike: int,
    spot: float,
    oi: int,
    peak_oi: int,
    oi_change_pct: Optional[float],
    arm_min_change: float,
) -> str:
    breached = (spot > strike) if side == "CE" else (spot < strike)
    if breached:
        return "BREACHED"
    if (oi_change_pct is not None and oi_change_pct <= -1.0) or (
        peak_oi > 0 and oi < peak_oi * 0.90
    ):
        return "UNWINDING"
    if (
        oi_change_pct is not None
        and oi_change_pct >= arm_min_change
        and oi >= peak_oi * 0.99
    ):
        return "BUILDING"
    if (oi_change_pct is None or oi_change_pct >= 0.0) and (
        peak_oi <= 0 or oi >= peak_oi * 0.97
    ):
        return "HOLDING"
    return "COOLING"


def _relative_percentile(oi: int, pool: Sequence[int]) -> Optional[float]:
    if not pool:
        return None
    return round((sum(1 for v in pool if v <= oi) / len(pool)) * 100.0, 1)


def _select_side_walls(
    tracked: dict[tuple[str, int], dict[str, Any]],
    side: str,
    spot: float,
) -> list[dict[str, Any]]:
    side_entries = [w for (s, _), w in tracked.items() if s == side]
    if not side_entries:
        return []

    def is_active_side(wall: dict[str, Any]) -> bool:
        return wall["status"] != "BREACHED" and (
            wall["strike"] >= spot if side == "CE" else wall["strike"] <= spot
        )

    active = sorted(
        (w for w in side_entries if is_active_side(w)),
        key=lambda w: (-w["oi"], abs(w["distance_pts"])),
    )[:WALL_SIDE_LIMIT]
    chosen_strikes = {w["strike"] for w in active}

    retained = sorted(
        (
            w
            for w in side_entries
            if w["strike"] not in chosen_strikes
            and w["status"] in ("BREACHED", "UNWINDING", "COOLING")
        ),
        key=lambda w: (-w["peak_oi"], abs(w["distance_pts"])),
    )
    selected = list(active)
    for wall in retained:
        if len(selected) >= MAX_WALLS_PER_SIDE:
            break
        selected.append(wall)

    return sorted(selected, key=lambda w: w["strike"], reverse=(side == "PE"))


def _build_summary(
    *,
    spot: float,
    iv_state: dict[str, Any],
    oi_walls: dict[str, Any],
) -> dict[str, Any]:
    ce_walls = oi_walls.get("ce_walls") or []
    pe_walls = oi_walls.get("pe_walls") or []
    pcr_oi = oi_walls.get("pcr_oi")
    pcr_delta = oi_walls.get("pcr_delta")

    active_ce = [w for w in ce_walls if w["status"] != "BREACHED"]
    active_pe = [w for w in pe_walls if w["status"] != "BREACHED"]
    nearest_ce = min(active_ce, key=lambda w: abs(w["distance_pts"])) if active_ce else None
    nearest_pe = min(active_pe, key=lambda w: abs(w["distance_pts"])) if active_pe else None
    breached_ce = [w for w in ce_walls if w["status"] == "BREACHED"]
    breached_pe = [w for w in pe_walls if w["status"] == "BREACHED"]

    bull = 0
    bear = 0
    evidence: list[str] = []

    if nearest_pe and nearest_ce:
        pe_oi = nearest_pe["oi"]
        ce_oi = nearest_ce["oi"]
        pe_chg = nearest_pe.get("oi_change_pct")
        ce_chg = nearest_ce.get("oi_change_pct")
        if pe_oi > ce_oi * 1.15:
            bull += 1
        elif ce_oi > pe_oi * 1.15:
            bear += 1

        if pe_chg is not None and ce_chg is not None:
            if pe_chg - ce_chg >= 2.0:
                bull += 1
            elif ce_chg - pe_chg >= 2.0:
                bear += 1

        evidence.append(
            f"Nearest PE {nearest_pe['strike']} ({_fmt_lakhs(pe_oi)}, {_fmt_signed_pct(pe_chg)}) "
            f"vs CE {nearest_ce['strike']} ({_fmt_lakhs(ce_oi)}, {_fmt_signed_pct(ce_chg)})"
        )
    elif nearest_pe:
        bull += 1
        evidence.append(
            f"Support PE {nearest_pe['strike']} holds {_fmt_lakhs(nearest_pe['oi'])} "
            f"({_fmt_signed_pct(nearest_pe.get('oi_change_pct'))}); no active CE wall overhead"
        )
    elif nearest_ce:
        bear += 1
        evidence.append(
            f"Resistance CE {nearest_ce['strike']} holds {_fmt_lakhs(nearest_ce['oi'])} "
            f"({_fmt_signed_pct(nearest_ce.get('oi_change_pct'))}); no active PE wall below"
        )

    if breached_ce:
        top_b = max(breached_ce, key=lambda w: (w["strike"], w["peak_oi"]))
        bull += 1
        evidence.append(
            f"Spot {spot:.0f} breached above CE {top_b['strike']} wall "
            f"(peak {_fmt_lakhs(top_b['peak_oi'])}, now {_fmt_lakhs(top_b['oi'])})"
        )
    if breached_pe:
        top_b = min(breached_pe, key=lambda w: (w["strike"], -w["peak_oi"]))
        bear += 1
        evidence.append(
            f"Spot {spot:.0f} breached below PE {top_b['strike']} wall "
            f"(peak {_fmt_lakhs(top_b['peak_oi'])}, now {_fmt_lakhs(top_b['oi'])})"
        )

    if nearest_ce and nearest_ce["status"] == "UNWINDING":
        bull += 1
    if nearest_pe and nearest_pe["status"] == "UNWINDING":
        bear += 1

    if pcr_oi is not None:
        if pcr_oi >= 1.15:
            bull += 1
        elif pcr_oi <= 0.85:
            bear += 1
        delta_note = (
            f" ({pcr_delta:+.2f} vs open)" if pcr_delta is not None else ""
        )
        bias_hint = (
            "support tilt" if pcr_oi >= 1.15 else "call-heavy tilt" if pcr_oi <= 0.85 else "balanced"
        )
        evidence.append(f"PCR {pcr_oi:.2f}{delta_note} ({bias_hint})")

    if nearest_pe and nearest_ce:
        pe_dist = abs(spot - nearest_pe["strike"])
        ce_dist = abs(nearest_ce["strike"] - spot)
        if pe_dist <= 35.0 and nearest_pe["status"] in ("BUILDING", "HOLDING"):
            evidence.append(f"Spot {spot:.0f} is {pe_dist:.0f} pts above PE {nearest_pe['strike']} support")
        elif ce_dist <= 35.0 and nearest_ce["status"] in ("BUILDING", "HOLDING"):
            evidence.append(f"Spot {spot:.0f} is {ce_dist:.0f} pts below CE {nearest_ce['strike']} resistance")

    net = bull - bear
    if net >= 2:
        bias, strength = "BULLISH", "HIGH" if net >= 3 else "MODERATE"
    elif net == 1:
        bias, strength = "BULLISH", "LOW"
    elif net <= -2:
        bias, strength = "BEARISH", "HIGH" if net <= -3 else "MODERATE"
    elif net == -1:
        bias, strength = "BEARISH", "LOW"
    else:
        bias, strength = "NEUTRAL", "LOW"

    if breached_ce or (nearest_ce and nearest_ce["status"] == "UNWINDING" and net > 0):
        structure = "WALL_UNWINDING_UP"
    elif breached_pe or (nearest_pe and nearest_pe["status"] == "UNWINDING" and net < 0):
        structure = "WALL_UNWINDING_DOWN"
    elif bias == "BULLISH" and nearest_pe:
        structure = "PUT_WALL_SUPPORT"
    elif bias == "BEARISH" and nearest_ce:
        structure = "CALL_WALL_PRESSURE"
    elif nearest_pe and nearest_ce:
        structure = "RANGE_BOUND"
    else:
        structure = "BALANCED"

    regime_label = iv_state.get("regime_label") or "Building IV history"
    drop_pct = iv_state.get("session_drop_pct")
    iv_avg = iv_state.get("atm_avg_iv")
    high_label = "09:30 high" if iv_state.get("session_high_anchored", True) else "session high"
    iv_detail = (
        f"{regime_label}: ATM avg {iv_avg:.2f}"
        + (f" ({drop_pct:+.1f}% vs {high_label})" if drop_pct is not None else "")
        + " — volatility context only"
        if iv_avg is not None
        else f"{regime_label} — volatility context only"
    )
    evidence.append(iv_detail)

    structure_label = _STRUCTURE_LABELS[structure]
    if structure == "RANGE_BOUND" and nearest_pe and nearest_ce:
        note = f"Spot sits between PE {nearest_pe['strike']} support and CE {nearest_ce['strike']} resistance; {bias.lower()} tilt ({strength.lower()})."
    elif structure == "PUT_WALL_SUPPORT" and nearest_pe:
        note = f"Put writing around {nearest_pe['strike']} cushions spot with {bias.lower()} evidence ({strength.lower()})."
    elif structure == "CALL_WALL_PRESSURE" and nearest_ce:
        note = f"Call writing around {nearest_ce['strike']} caps spot with {bias.lower()} evidence ({strength.lower()})."
    elif structure == "WALL_UNWINDING_UP":
        note = "Overhead call wall is unwinding or breached, shifting intraday structure upward."
    elif structure == "WALL_UNWINDING_DOWN":
        note = "Underlying put wall is unwinding or breached, shifting intraday structure downward."
    else:
        note = f"OI positioning is balanced across tracked strikes ({regime_label.lower()})."

    return {
        "structure": structure,
        "structure_label": structure_label,
        "bias": bias,
        "strength": strength,
        "note": note,
        "evidence": evidence[:5],
    }


class MarketContextPublisher:
    """In-memory session observer that upserts a single NIFTY row once per minute."""

    def __init__(self) -> None:
        self._session_date: Optional[date] = None
        self._hydrated: bool = False
        self._published_bucket: Optional[datetime] = None
        self._pending: Optional[asyncio.Task[None]] = None
        self._iv_samples: deque[tuple[datetime, float]] = deque(maxlen=ATM_AVG_IV_MAXLEN)
        self._iv_series: list[dict[str, Any]] = []
        self._session_open_iv: Optional[float] = None
        self._session_low_iv: Optional[float] = None
        self._session_high_iv: Optional[float] = None
        self._pcr_open: Optional[float] = None
        self._tracked_walls: dict[tuple[str, int], dict[str, Any]] = {}

    def reset_session(self, session_date: date) -> None:
        self._session_date = session_date
        self._hydrated = False
        self._published_bucket = None
        self._iv_samples.clear()
        self._iv_series.clear()
        self._session_open_iv = None
        self._session_low_iv = None
        self._session_high_iv = None
        self._pcr_open = None
        self._tracked_walls.clear()

    def build_snapshot(
        self,
        at: datetime,
        spot: Any,
        expiry_date: Any,
        full_chain: Optional[Sequence[dict[str, Any]]],
        atm: Any = None,
    ) -> Optional[dict[str, Any]]:
        """Update session buffers from read-only inputs and return the row payload."""
        if not isinstance(at, datetime) or not full_chain:
            return None
        ts = normalize_ist_timestamp(at)
        if not (SESSION_OPEN <= ts.time() < SESSION_CLOSE):
            return None
        spot_val = _safe_pos_float(spot)
        if spot_val is None:
            return None

        if self._session_date != ts.date():
            self.reset_session(ts.date())

        expiry, rows = _extract_nearest_expiry_rows(full_chain, expiry_date)
        if not rows:
            return None

        iv_state = self._update_iv(ts, spot_val, rows, atm)
        oi_walls = self._update_walls(ts, spot_val, rows)
        summary = _build_summary(spot=spot_val, iv_state=iv_state, oi_walls=oi_walls)

        return {
            "id": "NIFTY",
            "symbol": "NIFTY",
            "session_date": ts.date().isoformat(),
            "expiry_date": expiry,
            "spot": round(spot_val, 2),
            "iv_state": iv_state,
            "iv_series": list(self._iv_series),
            "oi_walls": oi_walls,
            "summary": summary,
            "updated_at": ts.isoformat(),
        }

    def _update_iv(
        self,
        ts: datetime,
        spot_val: float,
        rows: Sequence[dict[str, Any]],
        atm: Any,
    ) -> dict[str, Any]:
        avg_iv, ce_iv, pe_iv = _resolve_atm_ivs(atm, rows, spot_val)
        anchor_ist = str(getattr(settings, "iv_gate_session_high_anchor_ist", "09:30"))
        anchor_time = parse_ist_time(anchor_ist) or time(9, 30)

        if avg_iv is not None:
            if not self._iv_samples or ts > self._iv_samples[-1][0]:
                self._iv_samples.append((ts, avg_iv))
            if self._session_open_iv is None:
                self._session_open_iv = avg_iv
            if self._session_low_iv is None or avg_iv < self._session_low_iv:
                self._session_low_iv = avg_iv
            if self._session_high_iv is None or avg_iv > self._session_high_iv:
                self._session_high_iv = avg_iv

            bucket_iso = _minute_iso(ts)
            point = {
                "t": bucket_iso,
                "iv": round(avg_iv, 2),
                "ce": _round(ce_iv, 2),
                "pe": _round(pe_iv, 2),
                "spot": round(spot_val, 2),
            }
            if self._iv_series and self._iv_series[-1]["t"] == bucket_iso:
                self._iv_series[-1] = point
            elif not self._iv_series or bucket_iso > self._iv_series[-1]["t"]:
                self._iv_series.append(point)
                if len(self._iv_series) > IV_SERIES_MAXLEN:
                    self._iv_series = self._iv_series[-IV_SERIES_MAXLEN:]

        post_anchor = [
            iv_val
            for sample_ts, iv_val in self._iv_samples
            if sample_ts.time() >= anchor_time and sample_ts <= ts
        ]
        session_high_anchored = bool(post_anchor)
        ref_high = max(post_anchor) if session_high_anchored else self._session_high_iv
        session_drop_pct = (
            ((avg_iv - ref_high) / ref_high) * 100.0
            if (avg_iv is not None and ref_high is not None and ref_high > 0.0)
            else None
        )
        session_change_pct = (
            ((avg_iv - self._session_open_iv) / self._session_open_iv) * 100.0
            if (
                avg_iv is not None
                and self._session_open_iv is not None
                and self._session_open_iv > 0.0
            )
            else None
        )

        def delta_for(minutes: int) -> Optional[float]:
            if avg_iv is None:
                return None
            hit = _closest_prior(
                self._iv_samples,
                ts,
                minutes,
                SAMPLE_TOLERANCE_SECONDS,
                lambda item: item[0],
            )
            if hit is None:
                return None
            elapsed = (ts - hit[0]).total_seconds()
            if elapsed <= 0.0:
                return None
            return (avg_iv - hit[1]) / (elapsed / (minutes * 60.0))

        d1_iv = delta_for(1)
        d3_iv = delta_for(3)
        d5_iv = delta_for(5)
        cutoff_15m = ts - timedelta(minutes=15)
        tr15_vals = [
            iv_val
            for sample_ts, iv_val in self._iv_samples
            if cutoff_15m <= sample_ts <= ts
        ]
        tr15_iv = _smoothed_window_diff(tr15_vals)

        regime = _classify_iv_regime(
            d1_iv=d1_iv,
            d3_iv=d3_iv,
            d5_iv=d5_iv,
            tr15_iv=tr15_iv,
            session_drop_pct=session_drop_pct,
        )

        return {
            "atm_avg_iv": _round(avg_iv, 2),
            "ce_iv": _round(ce_iv, 2),
            "pe_iv": _round(pe_iv, 2),
            "iv_skew": _round(ce_iv - pe_iv, 2) if (ce_iv is not None and pe_iv is not None) else None,
            "session_open_iv": _round(self._session_open_iv, 2),
            "session_high_iv": _round(ref_high, 2),
            "session_high_anchored": session_high_anchored,
            "session_low_iv": _round(self._session_low_iv, 2),
            "session_drop_pct": _round(session_drop_pct, 2),
            "session_change_pct": _round(session_change_pct, 2),
            "d1_iv": _round(d1_iv, 3),
            "d3_iv": _round(d3_iv, 3),
            "d5_iv": _round(d5_iv, 3),
            "tr15_iv": _round(tr15_iv, 3),
            "regime": regime,
            "regime_label": _REGIME_LABELS[regime],
        }

    def _update_walls(
        self,
        ts: datetime,
        spot_val: float,
        rows: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        ares_floor = int(getattr(settings, "oi_wall_min_oi", 4_000_000) or 4_000_000)
        arm_val = getattr(settings, "oi_wall_arm_min_oi_change_pct", None)
        arm_min_change = float(arm_val) if isinstance(arm_val, (int, float)) else 1.0
        ts_iso = ts.isoformat()

        by_strike: dict[int, dict[str, Any]] = {}
        ce_pool: list[int] = []
        pe_pool: list[int] = []
        total_ce_oi = 0
        total_pe_oi = 0
        max_ce_strike: Optional[int] = None
        max_ce_oi = 0
        max_pe_strike: Optional[int] = None
        max_pe_oi = 0

        for row in rows:
            strike = int(float(row["strike"]))
            by_strike[strike] = row
            ce_oi_raw = _safe_float(row.get("ce_oi"))
            pe_oi_raw = _safe_float(row.get("pe_oi"))
            ce_oi = int(ce_oi_raw) if (ce_oi_raw is not None and ce_oi_raw > 0) else 0
            pe_oi = int(pe_oi_raw) if (pe_oi_raw is not None and pe_oi_raw > 0) else 0
            if ce_oi > 0:
                ce_pool.append(ce_oi)
                total_ce_oi += ce_oi
                if ce_oi > max_ce_oi:
                    max_ce_oi = ce_oi
                    max_ce_strike = strike
            if pe_oi > 0:
                pe_pool.append(pe_oi)
                total_pe_oi += pe_oi
                if pe_oi > max_pe_oi:
                    max_pe_oi = pe_oi
                    max_pe_strike = strike

        pcr_oi = round(total_pe_oi / total_ce_oi, 3) if total_ce_oi > 0 else None
        if pcr_oi is not None and self._pcr_open is None:
            self._pcr_open = pcr_oi
        pcr_delta = (
            round(pcr_oi - self._pcr_open, 3)
            if (pcr_oi is not None and self._pcr_open is not None)
            else None
        )

        # Promote current top 5 strikes on each side into the non-cancelling tracker.
        top_ce = sorted(
            (
                (int(float(r["strike"])), int(_safe_float(r.get("ce_oi")) or 0))
                for r in rows
                if float(r["strike"]) >= spot_val and (_safe_float(r.get("ce_oi")) or 0) > 0
            ),
            key=lambda item: -item[1],
        )[:WALL_SIDE_LIMIT]
        top_pe = sorted(
            (
                (int(float(r["strike"])), int(_safe_float(r.get("pe_oi")) or 0))
                for r in rows
                if float(r["strike"]) <= spot_val and (_safe_float(r.get("pe_oi")) or 0) > 0
            ),
            key=lambda item: -item[1],
        )[:WALL_SIDE_LIMIT]

        candidate_keys = {("CE", k) for k, _ in top_ce} | {("PE", k) for k, _ in top_pe}
        all_keys = candidate_keys | set(self._tracked_walls.keys())

        for side, strike in all_keys:
            row = by_strike.get(strike)
            existing = self._tracked_walls.get((side, strike))
            oi_key = "ce_oi" if side == "CE" else "pe_oi"
            chg_key = "ce_oi_change_pct" if side == "CE" else "pe_oi_change_pct"
            pool = ce_pool if side == "CE" else pe_pool

            if row is not None:
                raw_oi = _safe_float(row.get(oi_key))
                oi = int(raw_oi) if (raw_oi is not None and raw_oi >= 0) else (existing["oi"] if existing else 0)
                oi_change_pct = _round(_safe_float(row.get(chg_key)), 2)
                last_seen = ts_iso
            elif existing is not None:
                oi = existing["oi"]
                oi_change_pct = existing.get("oi_change_pct")
                last_seen = existing["last_seen"]
            else:
                continue

            peak_oi = max(oi, existing["peak_oi"] if existing else 0)
            first_seen = existing["first_seen"] if existing else ts_iso
            status = _wall_status(
                side=side,
                strike=strike,
                spot=spot_val,
                oi=oi,
                peak_oi=peak_oi,
                oi_change_pct=oi_change_pct,
                arm_min_change=arm_min_change,
            )
            self._tracked_walls[(side, strike)] = {
                "strike": strike,
                "side": side,
                "oi": oi,
                "peak_oi": peak_oi,
                "oi_change_pct": oi_change_pct,
                "relative_percentile": _relative_percentile(oi, pool) if oi > 0 else None,
                "distance_pts": round(strike - spot_val, 2),
                "above_ares_floor": oi >= ares_floor,
                "status": status,
                "first_seen": first_seen,
                "last_seen": last_seen,
            }

        ce_walls = _select_side_walls(self._tracked_walls, "CE", spot_val)
        pe_walls = _select_side_walls(self._tracked_walls, "PE", spot_val)

        active_ce = [w for w in ce_walls if w["status"] != "BREACHED" and w["strike"] >= spot_val]
        active_pe = [w for w in pe_walls if w["status"] != "BREACHED" and w["strike"] <= spot_val]
        range_high = min(active_ce, key=lambda w: w["strike"])["strike"] if active_ce else None
        range_low = max(active_pe, key=lambda w: w["strike"])["strike"] if active_pe else None

        return {
            "ares_floor": ares_floor,
            "pcr_oi": pcr_oi,
            "pcr_open": self._pcr_open,
            "pcr_delta": pcr_delta,
            "total_ce_oi": total_ce_oi,
            "total_pe_oi": total_pe_oi,
            "max_ce_strike": max_ce_strike,
            "max_pe_strike": max_pe_strike,
            "p85_ce_oi": _percentile_nearest_rank(ce_pool, 0.85),
            "p85_pe_oi": _percentile_nearest_rank(pe_pool, 0.85),
            "range_low": range_low,
            "range_high": range_high,
            "ce_walls": ce_walls,
            "pe_walls": pe_walls,
        }

    def _hydrate_from_row(self, row: dict[str, Any], session_date: date) -> None:
        if row.get("session_date") != session_date.isoformat():
            return
        series = row.get("iv_series")
        if isinstance(series, list):
            existing_by_t = {p["t"]: p for p in self._iv_series if isinstance(p, dict) and "t" in p}
            for point in series:
                if not isinstance(point, dict):
                    continue
                t_val = point.get("t")
                iv_val = _safe_pos_float(point.get("iv"))
                if not isinstance(t_val, str) or iv_val is None:
                    continue
                existing_by_t.setdefault(t_val, point)
                parsed_ts = _parse_iso(t_val)
                if parsed_ts is not None and parsed_ts.date() == session_date:
                    self._iv_samples.append((parsed_ts, iv_val))
                    if self._session_low_iv is None or iv_val < self._session_low_iv:
                        self._session_low_iv = iv_val
                    if self._session_high_iv is None or iv_val > self._session_high_iv:
                        self._session_high_iv = iv_val
            self._iv_samples = deque(
                sorted(set(self._iv_samples), key=lambda item: item[0])[-ATM_AVG_IV_MAXLEN:],
                maxlen=ATM_AVG_IV_MAXLEN,
            )
            self._iv_series = [existing_by_t[k] for k in sorted(existing_by_t)][-IV_SERIES_MAXLEN:]
            # Always anchor session_open_iv to the earliest hydrated intraday sample.
            if self._iv_series:
                first_iv = _safe_pos_float(self._iv_series[0].get("iv"))
                if first_iv is not None:
                    self._session_open_iv = first_iv

        walls = row.get("oi_walls")
        if isinstance(walls, dict):
            pcr_open = _safe_float(walls.get("pcr_open"))
            if pcr_open is not None:
                self._pcr_open = pcr_open
            for side in ("ce_walls", "pe_walls"):
                for wall in walls.get(side) or ():
                    if not isinstance(wall, dict):
                        continue
                    strike = _safe_pos_float(wall.get("strike"))
                    w_side = wall.get("side")
                    if strike is None or w_side not in ("CE", "PE"):
                        continue
                    key = (w_side, int(strike))
                    if key in self._tracked_walls:
                        cur = self._tracked_walls[key]
                        cur["peak_oi"] = max(cur["peak_oi"], int(_safe_float(wall.get("peak_oi")) or 0))
                        prior_first = wall.get("first_seen")
                        if isinstance(prior_first, str) and prior_first < cur["first_seen"]:
                            cur["first_seen"] = prior_first
                    else:
                        self._tracked_walls[key] = dict(wall)

    def _hydrate_sync(self, db: Any) -> Optional[dict[str, Any]]:
        resp = (
            db.table("nifty_market_context")
            .select("session_date,iv_series,oi_walls")
            .eq("id", "NIFTY")
            .limit(1)
            .execute()
        )
        data = getattr(resp, "data", None) or []
        return data[0] if (data and isinstance(data[0], dict)) else None

    def _write_sync(self, db: Any, payload: dict[str, Any]) -> None:
        db.table("nifty_market_context").upsert(
            payload, returning=ReturnMethod.minimal
        ).execute()

    async def _publish(
        self,
        db: Any,
        ts: datetime,
        spot: Any,
        expiry_date: Any,
        full_chain: Sequence[dict[str, Any]],
        atm: Any,
        bucket: datetime,
    ) -> None:
        try:
            if not self._hydrated:
                try:
                    row = await asyncio.to_thread(self._hydrate_sync, db)
                    if row is not None:
                        self._hydrate_from_row(row, ts.date())
                    self._hydrated = True
                except Exception as exc:
                    logger.warning("Market context hydrate failed; deferring write (%s)", type(exc).__name__)
                    return
            # Build after hydrating so session_open_iv, pcr_open, iv_state, and walls reflect the full day.
            payload = self.build_snapshot(ts, spot, expiry_date, full_chain, atm)
            if payload is None:
                return
            await asyncio.to_thread(self._write_sync, db, payload)
            self._published_bucket = bucket
        except Exception as exc:
            logger.warning("Market context publish failed (%s)", type(exc).__name__)

    def observe(
        self,
        at: datetime,
        spot: Any,
        expiry_date: Any,
        full_chain: Optional[Sequence[dict[str, Any]]],
        atm: Any,
        db: Any,
    ) -> None:
        """Observe already-fetched market data and publish once per 1-minute bucket."""
        if not isinstance(at, datetime) or not full_chain or db is None:
            return
        ts = normalize_ist_timestamp(at)
        if not (SESSION_OPEN <= ts.time() < SESSION_CLOSE):
            return
        if _safe_pos_float(spot) is None:
            return
        if self._session_date != ts.date():
            self.reset_session(ts.date())
        bucket = ts.replace(second=0, microsecond=0)
        if bucket == self._published_bucket:
            return
        if self._pending is not None and not self._pending.done():
            return
        self._pending = asyncio.create_task(
            self._publish(db, ts, spot, expiry_date, full_chain, atm, bucket)
        )
