"""Independent, bounded 15-minute NIFTY Jev Market Outlook worker (TASK-108).

Reads immutable Dhan market snapshots offered before ARES strategy evaluation.
Disabled by default (JEV_MARKET_OUTLOOK_ENABLED=false) and starts in shadow mode
(JEV_MARKET_OUTLOOK_RELEASED=false). Never reads signals, watches, positions, or
trades, never mutates input chains, and never blocks or fails the trading loop.
"""
from __future__ import annotations

from collections import deque
from datetime import date, datetime, time, timedelta
import json
import logging
import math
import os
import threading
from typing import Any, Callable, Optional, Sequence

from postgrest.types import ReturnMethod

from oi_watch_context import IST, normalize_ist_timestamp
from system_one import PINNED_JEV_MODEL

logger = logging.getLogger(__name__)

SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)
HORIZON_MINUTES = 15
DISPLAY_LIFETIME_SECONDS = 75.0
MAX_GAP_SECONDS = 90.0
MIN_SAMPLES = 16  # 15 one-minute spot changes
MAX_SAMPLES = 20
PROB_SUM_TOLERANCE = 0.01
INFERENCE_TIMEOUT_SECONDS = 6.0
WORKER_DEADLINE_SECONDS = 12.0
TABLE_NAME = "nifty_market_outlook"

STAGES = {
    "QUIET": "Little directional expansion relative to recent volatility.",
    "EARLY": "Early shift in structure, IV, or OI before most of the move has occurred.",
    "BUILDING": "Directional pressure building with consistent supporting changes.",
    "UNDERWAY": "Most of the projected move is already underway.",
}
VALID_STAGES = frozenset(STAGES.keys())
PUBLIC_FIELDS = (
    "symbol",
    "observed_at",
    "predicted_at",
    "deadline",
    "spot",
    "distance_points",
    "down",
    "middle",
    "up",
    "stage",
    "highlight",
    "range",
    "reason",
    "released",
    "shadow",
    "inference_status",
)


def _truthy_env(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def _finite_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _pos_float(value: Any) -> Optional[float]:
    parsed = _finite_float(value)
    return parsed if parsed is not None and parsed > 0.0 else None


def _normalize_expiry(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def _in_session(ts: datetime) -> bool:
    local = normalize_ist_timestamp(ts)
    return local.weekday() < 5 and SESSION_OPEN <= local.time() < SESSION_CLOSE


def _window_in_session(observed_at: datetime) -> bool:
    local = normalize_ist_timestamp(observed_at)
    deadline = local + timedelta(minutes=HORIZON_MINUTES)
    return (
        local.weekday() < 5
        and SESSION_OPEN <= local.time() < SESSION_CLOSE
        and deadline.date() == local.date()
        and deadline.time() <= SESSION_CLOSE
    )


def _extract_contracts(full_chain: Sequence[dict[str, Any]], expiry: str, spot: float) -> Optional[dict[tuple[float, str], dict[str, Any]]]:
    """Copy minimal immutable fields per (strike, side) for the nearest expiry only.

    Rejects crossed books or missing spot-side contracts without mutating input rows.
    """
    if not full_chain:
        return None
    contracts: dict[tuple[float, str], dict[str, Any]] = {}
    for row in full_chain:
        if not isinstance(row, dict):
            continue
        row_expiry = _normalize_expiry(row.get("expiry_date"))
        if row_expiry != expiry:
            continue
        strike = _pos_float(row.get("strike"))
        if strike is None:
            continue
        # Focus on strikes within +/- 400 pts of spot to keep memory strictly bounded.
        if abs(strike - spot) > 400.0:
            continue
        for side in ("ce", "pe"):
            bid = _finite_float(row.get(f"{side}_bid"))
            ask = _finite_float(row.get(f"{side}_ask"))
            ltp = _finite_float(row.get(f"{side}_ltp"))
            if bid is not None and ask is not None and bid > 0 and ask > 0:
                if bid > ask:
                    return None  # Crossed book
                mid = (bid + ask) / 2.0
                spread = ask - bid
                source = "midpoint"
            elif ltp is not None and ltp > 0:
                mid = ltp
                spread = None
                source = "ltp"
            else:
                continue
            iv = _pos_float(row.get(f"{side}_iv"))
            oi = _finite_float(row.get(f"{side}_oi"))
            if oi is not None and oi < 0:
                oi = None
            volume = _finite_float(row.get(f"{side}_volume"))
            if volume is not None and volume < 0:
                volume = None
            delta = _finite_float(row.get(f"{side}_delta"))
            gamma = _finite_float(row.get(f"{side}_gamma"))
            theta = _finite_float(row.get(f"{side}_theta"))
            vega = _finite_float(row.get(f"{side}_vega"))
            contracts[(strike, side.upper())] = {
                "strike": strike,
                "side": side.upper(),
                "mid": mid,
                "spread": spread,
                "source": source,
                "iv": iv,
                "oi": int(oi) if oi is not None else None,
                "volume": int(volume) if volume is not None else None,
                "delta": delta,
                "gamma": gamma,
                "theta": theta,
                "vega": vega,
            }
    return contracts if contracts else None


def _make_sample(
    observed_at: datetime,
    spot_at: datetime,
    chain_received_at: datetime,
    spot: float,
    expiry: Any,
    full_chain: Sequence[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    # Anchor observed_at to the completed candle end (spot_at) so 15:15:00 candles
    # whose chain arrives at 15:15:04 keep deadline 15:30:00 and deduplicate cleanly.
    obs = normalize_ist_timestamp(spot_at)
    c_at = normalize_ist_timestamp(chain_received_at or observed_at)
    receipt_ref = normalize_ist_timestamp(observed_at)
    spot_val = _pos_float(spot)
    exp = _normalize_expiry(expiry)
    if spot_val is None or exp is None:
        return None
    if not _in_session(obs):
        return None
    # Reject misaligned spot and chain clocks (> 75s apart or future spot).
    if abs((receipt_ref - obs).total_seconds()) > DISPLAY_LIFETIME_SECONDS or obs > receipt_ref + timedelta(seconds=5):
        return None
    if abs((c_at - obs).total_seconds()) > DISPLAY_LIFETIME_SECONDS:
        return None
    contracts = _extract_contracts(full_chain, exp, spot_val)
    if not contracts:
        return None
    return {
        "observed_at": obs,
        "spot_at": obs,
        "chain_received_at": c_at,
        "spot": spot_val,
        "expiry": exp,
        "contracts": contracts,
    }


def _nearest_atm_strike(contracts: dict[tuple[float, str], dict[str, Any]], spot: float) -> Optional[float]:
    strikes = sorted({strike for strike, _ in contracts})
    if not strikes:
        return None
    return min(strikes, key=lambda k: (abs(k - spot), k))


def _same_contract_change(
    cur_contracts: dict[tuple[float, str], dict[str, Any]],
    prev_contracts: dict[tuple[float, str], dict[str, Any]],
    key: tuple[float, str],
    field: str,
) -> Optional[float]:
    cur = cur_contracts.get(key)
    prev = prev_contracts.get(key)
    if not cur or not prev:
        return None
    if field == "mid" and cur["source"] != prev["source"]:
        return None
    c_val = cur.get(field)
    p_val = prev.get(field)
    if c_val is None or p_val is None:
        return None
    return round(float(c_val) - float(p_val), 4)


def _oi_totals(contracts: dict[tuple[float, str], dict[str, Any]]) -> tuple[Optional[int], Optional[int], Optional[float], Optional[float]]:
    ce_oi = [v["oi"] for (_, side), v in contracts.items() if side == "CE" and v["oi"] is not None]
    pe_oi = [v["oi"] for (_, side), v in contracts.items() if side == "PE" and v["oi"] is not None]
    ce_total = sum(ce_oi) if ce_oi else None
    pe_total = sum(pe_oi) if pe_oi else None
    max_ce = max(
        (v for (_, side), v in contracts.items() if side == "CE" and v["oi"] is not None),
        key=lambda v: v["oi"],
        default=None,
    )
    max_pe = max(
        (v for (_, side), v in contracts.items() if side == "PE" and v["oi"] is not None),
        key=lambda v: v["oi"],
        default=None,
    )
    return ce_total, pe_total, (max_ce["strike"] if max_ce else None), (max_pe["strike"] if max_pe else None)


def build_features(samples: Sequence[dict[str, Any]], floor_points: float) -> Optional[dict[str, Any]]:
    """Build immutable 1/3/5/15m market features and freeze (S, t, D) before inference."""
    floor = _pos_float(floor_points)
    if floor is None or len(samples) < MIN_SAMPLES:
        return None
    window = list(samples)[-MIN_SAMPLES:]
    current = window[-1]
    obs: datetime = current["observed_at"]
    if not _window_in_session(obs):
        return None
    expiry = current["expiry"]
    session_date = obs.date()

    for prev, nxt in zip(window, window[1:]):
        if nxt["expiry"] != expiry or nxt["observed_at"].date() != session_date:
            return None
        gap = (nxt["observed_at"] - prev["observed_at"]).total_seconds()
        if gap <= 0 or gap > MAX_GAP_SECONDS:
            return None

    spots = [float(s["spot"]) for s in window]
    diffs = [b - a for a, b in zip(spots, spots[1:])]
    realized_vol_15m = math.sqrt(sum(d * d for d in diffs))
    distance_points = int(math.ceil(max(floor, realized_vol_15m)))
    if distance_points <= 0:
        return None

    cur_contracts = current["contracts"]
    atm = _nearest_atm_strike(cur_contracts, current["spot"])
    if atm is None:
        return None

    def _window_summary(back: int) -> dict[str, Any]:
        past = window[-1 - back]
        p_contracts = past["contracts"]
        p_ce_total, p_pe_total, p_max_ce, p_max_pe = _oi_totals(p_contracts)
        c_ce_total, c_pe_total, c_max_ce, c_max_pe = _oi_totals(cur_contracts)
        # Same-contract IV & premium comparison keyed strictly by (strike, side).
        ce_iv_chg = _same_contract_change(cur_contracts, p_contracts, (atm, "CE"), "iv")
        pe_iv_chg = _same_contract_change(cur_contracts, p_contracts, (atm, "PE"), "iv")
        ce_mid_chg = _same_contract_change(cur_contracts, p_contracts, (atm, "CE"), "mid")
        pe_mid_chg = _same_contract_change(cur_contracts, p_contracts, (atm, "PE"), "mid")
        return {
            "spot_change": round(current["spot"] - past["spot"], 2),
            "ce_iv_change_same_contract": ce_iv_chg,
            "pe_iv_change_same_contract": pe_iv_chg,
            "skew_change_same_contract": (
                round(pe_iv_chg - ce_iv_chg, 4)
                if ce_iv_chg is not None and pe_iv_chg is not None
                else None
            ),
            "ce_premium_change_same_contract": ce_mid_chg,
            "pe_premium_change_same_contract": pe_mid_chg,
            "ce_oi_change": (
                c_ce_total - p_ce_total if c_ce_total is not None and p_ce_total is not None else None
            ),
            "pe_oi_change": (
                c_pe_total - p_pe_total if c_pe_total is not None and p_pe_total is not None else None
            ),
            "max_ce_strike_shift": (
                c_max_ce - p_max_ce if c_max_ce is not None and p_max_ce is not None else None
            ),
            "max_pe_strike_shift": (
                c_max_pe - p_max_pe if c_max_pe is not None and p_max_pe is not None else None
            ),
        }

    ce_total, pe_total, max_ce, max_pe = _oi_totals(cur_contracts)
    expiry_date = date.fromisoformat(expiry)
    expiry_dt = datetime.combine(expiry_date, SESSION_CLOSE, tzinfo=IST)
    minutes_to_expiry = max(0, int((expiry_dt - obs).total_seconds() // 60))

    neighbour_strikes = sorted(
        {strike for strike, _ in cur_contracts if abs(strike - atm) <= 100.0}
    )
    neighbours = []
    for strike in neighbour_strikes:
        entry: dict[str, Any] = {"strike": strike}
        for side in ("CE", "PE"):
            c = cur_contracts.get((strike, side))
            if c is None:
                continue
            item: dict[str, Any] = {
                "mid": c["mid"],
                "spread": c["spread"],
                "source": c["source"],
                "iv": c["iv"],
                "oi": c["oi"],
                "delta": c["delta"],
                "gamma": c["gamma"],
                "theta": c["theta"],
                "vega": c["vega"],
            }
            if c["volume"] is not None:
                item["volume"] = c["volume"]
            entry[side.lower()] = item
        neighbours.append(entry)

    deadline = obs + timedelta(minutes=HORIZON_MINUTES)
    return {
        "symbol": "NIFTY",
        "observed_at": obs.isoformat(),
        "spot_at": current["spot_at"].isoformat(),
        "chain_received_at": current["chain_received_at"].isoformat(),
        "deadline": deadline.isoformat(),
        "expiry": expiry,
        "minutes_to_expiry": minutes_to_expiry,
        "spot": round(current["spot"], 2),
        "atm_strike": atm,
        "distance_points": distance_points,
        "realized_vol_15m": round(realized_vol_15m, 2),
        "floor_points": floor,
        "recent_high_15m": round(max(spots), 2),
        "recent_low_15m": round(min(spots), 2),
        "spot_speed_1m": round(diffs[-1], 2),
        "oi_summary": {
            "total_ce_oi": ce_total,
            "total_pe_oi": pe_total,
            "max_ce_strike": max_ce,
            "max_pe_strike": max_pe,
        },
        "changes": {
            "1m": _window_summary(1),
            "3m": _window_summary(3),
            "5m": _window_summary(5),
            "15m": _window_summary(15),
        },
        "neighbours": neighbours,
    }


def _questions(spot: float, distance_points: float) -> dict[str, Any]:
    from typesafe_sdk import Choice, Noul

    s2d_down = spot - 2 * distance_points
    sd_down = spot - distance_points
    sd_up = spot + distance_points
    s2d_up = spot + 2 * distance_points
    return {
        "le_s2d_down": Noul(
            instructions=(
                f"Using only this NIFTY snapshot, will spot at deadline be <= {s2d_down:.2f}?"
            )
        ),
        "le_sd_down": Noul(
            instructions=(
                f"Using only this NIFTY snapshot, will spot at deadline be <= {sd_down:.2f}?"
            )
        ),
        "le_spot": Noul(
            instructions=(
                f"Using only this NIFTY snapshot, will spot at deadline be <= {spot:.2f}?"
            )
        ),
        "lt_sd_up": Noul(
            instructions=(
                f"Using only this NIFTY snapshot, will spot at deadline be < {sd_up:.2f}?"
            )
        ),
        "lt_s2d_up": Noul(
            instructions=(
                f"Using only this NIFTY snapshot, will spot at deadline be < {s2d_up:.2f}?"
            )
        ),
        "stage": Choice(
            instructions="Classify the current state of this potential 15-minute spot move.",
            criteria=STAGES,
        ),
    }


def _validate_probability(value: Any) -> Optional[float]:
    parsed = _finite_float(value)
    if parsed is None or parsed < 0.0 or parsed > 1.0:
        return None
    return parsed


def _bounded_quantile(cuts: Sequence[tuple[float, float]], q: float) -> Optional[float]:
    """Interpolate quantile q only when strictly bracketed by cumulative cuts."""
    for (p0, c0), (p1, c1) in zip(cuts, cuts[1:]):
        if c0 <= q <= c1:
            if c1 == c0:
                return round((p0 + p1) / 2.0, 2)
            frac = (q - c0) / (c1 - c0)
            return round(p0 + frac * (p1 - p0), 2)
    return None


def _build_range(
    cuts: Sequence[tuple[float, float]],
    spot: float,
    distance_points: float,
    up: float,
    down: float,
) -> Optional[dict[str, Optional[float]]]:
    low = _bounded_quantile(cuts, 0.25)
    median = _bounded_quantile(cuts, 0.50)
    high = _bounded_quantile(cuts, 0.75)

    def _consistent(price: float, q: float) -> bool:
        upper = spot + distance_points
        lower = spot - distance_points
        if (up > 1 - q and price < upper) or (up < 1 - q and price >= upper):
            return False
        if (down > q and price > lower) or (down < q and price <= lower):
            return False
        return True

    if low is not None and high is not None:
        if low > high or not _consistent(low, 0.25) or not _consistent(high, 0.75):
            low = None
            high = None
    else:
        low = None
        high = None

    if median is not None:
        if not _consistent(median, 0.50):
            median = None
        elif low is not None and high is not None and not (low <= median <= high):
            median = None

    if low is None and median is None:
        return None
    return {"low": low, "high": high, "median": median}


def _factual_reason(features: dict[str, Any]) -> Optional[str]:
    ch5 = features.get("changes", {}).get("5m", {})
    parts = []
    spot_chg = _finite_float(ch5.get("spot_change"))
    if spot_chg is not None:
        parts.append(f"Spot {spot_chg:+.1f} pts over 5m")
    ce_oi = ch5.get("ce_oi_change")
    pe_oi = ch5.get("pe_oi_change")
    if ce_oi is not None and pe_oi is not None:
        parts.append(f"CE OI {ce_oi / 100_000:+.1f}L / PE OI {pe_oi / 100_000:+.1f}L")
    rv = _finite_float(features.get("realized_vol_15m"))
    if rv is not None:
        parts.append(f"15m RV {rv:.1f} pts")
    return " · ".join(parts) if parts else None


def forecast(
    features: dict[str, Any],
    *,
    client_factory: Optional[Callable[[], Any]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> Optional[dict[str, Any]]:
    """Run one bounded typed Jev request and return a validated public forecast dict."""
    if not isinstance(features, dict):
        return None
    spot = _pos_float(features.get("spot"))
    distance_points = _pos_float(features.get("distance_points"))
    if spot is None or distance_points is None:
        return None
    try:
        obs = normalize_ist_timestamp(datetime.fromisoformat(str(features["observed_at"])))
        deadline = normalize_ist_timestamp(datetime.fromisoformat(str(features["deadline"])))
    except (KeyError, ValueError):
        return None
    if deadline != obs + timedelta(minutes=HORIZON_MINUTES):
        return None

    json.dumps(features, allow_nan=False)

    if client_factory is None:
        from typesafe_sdk import RetryPolicy, TypeSafeClient

        model = os.getenv("TYPESAFE_MODEL") or PINNED_JEV_MODEL
        with TypeSafeClient(
            model=model,
            retry=RetryPolicy(max_retries=0),
            timeout=INFERENCE_TIMEOUT_SECONDS,
        ) as client:
            result = client.system_one(
                state=features,
                questions=_questions(spot, distance_points),
                timeout=INFERENCE_TIMEOUT_SECONDS,
            )
    else:
        with client_factory() as client:
            result = client.system_one(
                state=features,
                questions=_questions(spot, distance_points),
                timeout=INFERENCE_TIMEOUT_SECONDS,
            )

    predicted = normalize_ist_timestamp((now_fn or (lambda: datetime.now(IST)))())
    if predicted < obs or predicted >= deadline or (predicted - obs).total_seconds() >= DISPLAY_LIFETIME_SECONDS:
        return None

    try:
        nouls = result.nouls
        c_s2d_down = _validate_probability(nouls["le_s2d_down"].noul)
        c_sd_down = _validate_probability(nouls["le_sd_down"].noul)
        c_spot = _validate_probability(nouls["le_spot"].noul)
        c_sd_up = _validate_probability(nouls["lt_sd_up"].noul)
        c_s2d_up = _validate_probability(nouls["lt_s2d_up"].noul)
        stage_raw = str(result.choices["stage"].choice).strip().upper()
    except (AttributeError, KeyError, TypeError):
        return None

    cum_vals = [c_s2d_down, c_sd_down, c_spot, c_sd_up, c_s2d_up]
    if any(v is None for v in cum_vals) or stage_raw not in VALID_STAGES:
        return None
    # Cumulative distribution must be monotonically non-decreasing.
    if any(a > b for a, b in zip(cum_vals, cum_vals[1:])):
        return None

    down = round(float(c_sd_down), 4)
    middle = round(float(c_sd_up) - float(c_sd_down), 4)
    up = round(1.0 - float(c_sd_up), 4)
    total = down + middle + up
    if (
        down < 0.0
        or middle < 0.0
        or up < 0.0
        or abs(total - 1.0) > PROB_SUM_TOLERANCE + 1e-9
    ):
        return None

    cuts = [
        (spot - 2 * distance_points, float(c_s2d_down)),
        (spot - distance_points, float(c_sd_down)),
        (spot, float(c_spot)),
        (spot + distance_points, float(c_sd_up)),
        (spot + 2 * distance_points, float(c_s2d_up)),
    ]
    best_side = max(up, down)
    highlight = (
        stage_raw in ("EARLY", "BUILDING")
        and up != down
        and best_side > middle
        and best_side >= 0.50
    )
    released = _truthy_env("JEV_MARKET_OUTLOOK_RELEASED")
    return {
        "symbol": "NIFTY",
        "observed_at": obs.isoformat(),
        "predicted_at": predicted.isoformat(),
        "deadline": deadline.isoformat(),
        "spot": spot,
        "distance_points": distance_points,
        "down": down,
        "middle": middle,
        "up": up,
        "stage": stage_raw,
        "highlight": highlight,
        "range": _build_range(cuts, spot, distance_points, up, down),
        "reason": _factual_reason(features),
        "released": released,
        "shadow": not released,
        "inference_status": "READY",
    }


def classify_endpoint(spot_at_deadline: float, reference_spot: float, distance_points: float) -> str:
    """Classify realized NIFTY spot X at t + 15 minutes using exact boundaries."""
    if spot_at_deadline <= reference_spot - distance_points:
        return "DOWN"
    if spot_at_deadline >= reference_spot + distance_points:
        return "UP"
    return "MIDDLE"


class Outlook:
    """Bounded single-worker producer for independent 15-minute NIFTY outlooks."""

    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        released: Optional[bool] = None,
        floor_points: Optional[float] = None,
        model_version: Optional[str] = None,
        forecaster: Optional[Callable[[dict[str, Any]], Optional[dict[str, Any]]]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        self.enabled = _truthy_env("JEV_MARKET_OUTLOOK_ENABLED") if enabled is None else bool(enabled)
        self.released = _truthy_env("JEV_MARKET_OUTLOOK_RELEASED") if released is None else bool(released)
        raw_floor = os.getenv("JEV_MARKET_OUTLOOK_FLOOR_POINTS", "20.0") if floor_points is None else floor_points
        parsed_floor = _pos_float(raw_floor)
        self.floor_points = parsed_floor if parsed_floor is not None else 20.0
        self.model_version = (
            os.getenv("JEV_MARKET_OUTLOOK_MODEL_VERSION", "jev-market-outlook-v1").strip()
            if model_version is None
            else str(model_version).strip()
        ) or "jev-market-outlook-v1"
        self._forecaster = forecaster or forecast
        self._now_fn = now_fn or (lambda: datetime.now(IST))

        # Disabled outlook allocates no rolling history and starts no worker thread.
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._history: Optional[deque[dict[str, Any]]] = deque(maxlen=MAX_SAMPLES) if self.enabled else None
        self._last_observed_minute: Optional[datetime] = None
        self._pending: Optional[tuple[dict[str, Any], list[dict[str, Any]], Any]] = None
        self._active = False
        self._latest_public: Optional[dict[str, Any]] = None
        self._worker: Optional[threading.Thread] = None

    def _ensure_worker(self) -> None:
        if not self.enabled or self._stop.is_set():
            return
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(
                target=self._run_worker,
                name="jev-market-outlook",
                daemon=True,
            )
            self._worker.start()

    def observe(
        self,
        observed_at: datetime,
        spot_at: datetime,
        spot: float,
        expiry: Any,
        full_chain: Sequence[dict[str, Any]],
        db: Any = None,
    ) -> None:
        """Synchronous, guarded handoff. Replaces at most one pending snapshot."""
        if not self.enabled or self._stop.is_set() or self._history is None:
            return
        try:
            chain_received_at = normalize_ist_timestamp(observed_at)
            sample = _make_sample(observed_at, spot_at, chain_received_at, spot, expiry, full_chain)
            if sample is None:
                return
            minute_key = sample["observed_at"].replace(second=0, microsecond=0)
            with self._lock:
                if self._last_observed_minute is not None and minute_key <= self._last_observed_minute:
                    return
                if self._history:
                    prev = self._history[-1]
                    if (
                        prev["expiry"] != sample["expiry"]
                        or prev["observed_at"].date() != sample["observed_at"].date()
                        or (sample["observed_at"] - prev["observed_at"]).total_seconds() > MAX_GAP_SECONDS
                    ):
                        self._history.clear()
                self._last_observed_minute = minute_key
                self._history.append(sample)
                if len(self._history) < MIN_SAMPLES:
                    return
                snapshot = list(self._history)
                self._pending = (sample, snapshot, db)
                self._ensure_worker()
            self._wakeup.set()
        except Exception as exc:
            logger.warning("Market outlook observe skipped (%s)", type(exc).__name__)

    def _run_worker(self) -> None:
        while not self._stop.is_set():
            self._wakeup.wait(timeout=1.0)
            self._wakeup.clear()
            while not self._stop.is_set():
                with self._lock:
                    if self._active or self._pending is None:
                        break
                    sample, snapshot, db = self._pending
                    self._pending = None
                    self._active = True
                try:
                    self._process(sample, snapshot, db)
                except Exception as exc:
                    logger.warning("Market outlook worker failure (%s)", type(exc).__name__)
                finally:
                    with self._lock:
                        self._active = False

    def _process(self, sample: dict[str, Any], snapshot: list[dict[str, Any]], db: Any) -> None:
        obs = sample["observed_at"]
        started = self._now_fn()
        if (started - obs).total_seconds() >= DISPLAY_LIFETIME_SECONDS:
            return
        features = build_features(snapshot, self.floor_points)
        if features is None:
            return
        result = self._forecaster(features)
        if not result:
            return
        finished = self._now_fn()
        if (
            (finished - obs).total_seconds() >= DISPLAY_LIFETIME_SECONDS
            or (finished - started).total_seconds() > WORKER_DEADLINE_SECONDS
        ):
            return
        result = {
            **result,
            "released": bool(self.released),
            "shadow": not bool(self.released),
        }
        row = {
            "model_version": self.model_version,
            "symbol": "NIFTY",
            "observed_at": result["observed_at"],
            "spot_at": sample["spot_at"].isoformat(),
            "chain_received_at": sample["chain_received_at"].isoformat(),
            "predicted_at": result["predicted_at"],
            "deadline": result["deadline"],
            "spot": result["spot"],
            "distance_points": result["distance_points"],
            "down": result["down"],
            "middle": result["middle"],
            "up": result["up"],
            "stage": result["stage"],
            "highlight": result["highlight"],
            "range": result["range"],
            "reason": result["reason"],
            "released": result["released"],
            "shadow": result["shadow"],
            "inference_status": result["inference_status"],
            "features": features,
        }
        if db is not None:
            try:
                (
                    db.table(TABLE_NAME)
                    .upsert(row, on_conflict="model_version,observed_at", returning=ReturnMethod.minimal)
                    .execute()
                )
            except Exception as exc:
                logger.warning("Market outlook write skipped (%s)", type(exc).__name__)
                return
        if result["released"] and not result["shadow"]:
            public = {k: result[k] for k in PUBLIC_FIELDS if k in result}
            with self._lock:
                self._latest_public = public

    def public_outlook(self, observed_at: datetime) -> Optional[dict[str, Any]]:
        """Return only a current (<75s), released, non-shadow public outlook."""
        if not self.enabled or not self.released:
            return None
        now = normalize_ist_timestamp(observed_at)
        with self._lock:
            current = self._latest_public
        if not current or current.get("released") is not True or current.get("shadow") is not False:
            return None
        try:
            obs = normalize_ist_timestamp(datetime.fromisoformat(str(current["observed_at"])))
        except (KeyError, ValueError):
            return None
        if obs > now or (now - obs).total_seconds() >= DISPLAY_LIFETIME_SECONDS:
            return None
        return dict(current)

    def close(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wakeup.set()
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=timeout)
