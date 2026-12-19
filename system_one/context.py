import math
import json
from typing import Any, Dict, Optional


def _safe_float(val: Any) -> Optional[float]:
    """Convert to float; return None for missing/invalid values. Never returns 0.0 for None."""
    if val is None:
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any) -> Optional[int]:
    """Convert to int; return None for missing/invalid values."""
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _parse_jsonb(val: Any) -> Optional[Dict[str, Any]]:
    """Parse a JSONB column value. Handles str, dict, or None."""
    if val is None:
        return None
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except (json.JSONDecodeError, TypeError):
            return None
    return None


class BarrierValidationError(ValueError):
    """Raised when signal barrier geometry is invalid."""
    pass


def _prior_day_position(
    dist_pdh: Optional[float],
    dist_pdl: Optional[float],
) -> str:
    """Classify snapshot spot price relative to prior day high/low."""
    if dist_pdh is not None and dist_pdh < 0:
        return "above_pdh"
    if dist_pdl is not None and dist_pdl < 0:
        return "below_pdl"
    if dist_pdh is not None or dist_pdl is not None:
        return "inside_prior_day_range"
    return "unknown"


def _directional_alignment_label(
    value: Optional[float],
    is_bull: bool,
    aligned_label: str,
    opposed_label: str,
    positive_is_bullish: bool = True,
) -> str:
    """Describe whether a signed market metric aligns with trade direction."""
    if value is None or value == 0:
        return "neutral_or_missing"
    favors = (value > 0) if (is_bull == positive_is_bullish) else (value < 0)
    return aligned_label if favors else opposed_label


def validate_barrier_geometry(
    direction: str,
    entry_price: float,
    target_1: float,
    target_2: float,
    stop_loss: float,
) -> None:
    """Validate that barriers are direction-consistent, finite, and properly ordered.
    
    For BULLISH: entry < T1 < T2 and SL < entry
    For BEARISH: entry > T1 > T2 and SL > entry
    All values must be finite and positive.
    
    Raises BarrierValidationError on any violation.
    """
    for name, val in [("entry_price", entry_price), ("target_1", target_1),
                       ("target_2", target_2), ("stop_loss", stop_loss)]:
        if not math.isfinite(val) or val <= 0:
            raise BarrierValidationError(f"{name} must be finite and positive, got {val}")

    if direction == "BULLISH":
        if not (stop_loss < entry_price < target_1 <= target_2):
            raise BarrierValidationError(
                f"BULLISH barrier order violated: SL={stop_loss} < entry={entry_price} < T1={target_1} <= T2={target_2}"
            )
    elif direction == "BEARISH":
        if not (stop_loss > entry_price > target_1 >= target_2):
            raise BarrierValidationError(
                f"BEARISH barrier order violated: SL={stop_loss} > entry={entry_price} > T1={target_1} >= T2={target_2}"
            )
    else:
        raise BarrierValidationError(f"Unknown direction: {direction}")


def build_context(
    signal_row: Dict[str, Any],
    snapshot_row: Dict[str, Any],
    xgboost_row: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build the exact Jev state from persisted signal and ML snapshot rows.
    
    Args:
        signal_row: Row from ares_signals table.
        snapshot_row: Row from ml_collection table (signal-bound).
        xgboost_row: Optional row from ml_predictions for comparison.
        
    Returns:
        Dict suitable for TypeSafe system_one state parameter.
        
    Raises:
        BarrierValidationError: If barrier geometry is invalid.
        ValueError: If required fields are missing.
    """
    # Extract and validate signal fields
    direction = signal_row.get("direction")
    if direction not in ("BULLISH", "BEARISH"):
        raise ValueError(f"Invalid direction: {direction}")

    entry_price = _safe_float(signal_row.get("spot_at_signal"))
    if entry_price is None:
        raise ValueError("Missing spot_at_signal in signal row")

    trigger_price = _safe_float(signal_row.get("trigger_price"))
    target_1 = _safe_float(signal_row.get("target_1"))
    target_2 = _safe_float(signal_row.get("target_2"))
    stop_loss = _safe_float(signal_row.get("stop_loss"))

    if target_1 is None or target_2 is None or stop_loss is None:
        raise ValueError("Missing required barrier prices (target_1, target_2, stop_loss)")

    validate_barrier_geometry(direction, entry_price, target_1, target_2, stop_loss)

    # Compute distances and ratios
    sl_distance = abs(entry_price - stop_loss)
    t1_distance = abs(target_1 - entry_price)
    t2_distance = abs(target_2 - entry_price)
    reward_to_risk = t1_distance / sl_distance  # Geometry validation guarantees positive risk.

    # Parse feature groups from snapshot
    candle_features = _parse_jsonb(snapshot_row.get("candle_features"))
    volume_features = _parse_jsonb(snapshot_row.get("volume_features"))
    iv_features = _parse_jsonb(snapshot_row.get("iv_features"))
    oi_features = _parse_jsonb(snapshot_row.get("oi_features"))
    greek_features = _parse_jsonb(snapshot_row.get("greek_features"))
    structure_features = _parse_jsonb(snapshot_row.get("structure_features"))
    meta_features = _parse_jsonb(snapshot_row.get("meta_features"))
    raw_candle = _parse_jsonb(snapshot_row.get("raw_candle"))
    raw_atm_oi = _parse_jsonb(snapshot_row.get("raw_atm_oi"))
    oi_wall_ctx = _parse_jsonb(snapshot_row.get("oi_wall_context"))

    # Semantic assessments to help Jev reason without guessing domain rules
    if reward_to_risk < 1.0:
        rr_assessment = "Poor R:R, risk exceeds reward to T1."
    elif reward_to_risk < 1.5:
        rr_assessment = "Standard acceptable R:R to T1."
    else:
        rr_assessment = "Highly favorable asymmetric R:R to T1."

    signal_ctx = {
        "setup_type": signal_row.get("setup_type"),
        "direction": direction,
        "entry_price": entry_price,
        "trigger_price": trigger_price,
        "target_1": target_1,
        "target_2": target_2,
        "original_stop_loss": stop_loss,
        "post_t1_stop_price": entry_price,  # Breakeven after T1
        "t1_distance_pts": round(t1_distance, 2),
        "t2_distance_pts": round(t2_distance, 2),
        "sl_distance_pts": round(sl_distance, 2),
        "reward_to_risk": round(reward_to_risk, 4),
        "reward_risk_assessment": rr_assessment,
        "confidence": signal_row.get("confidence"),
        "display_id": signal_row.get("display_id"),
        "reasons": signal_row.get("reasons"),
    }

    # Build market snapshot context — absent evidence stays None
    def _clean_dict(features_dict: Optional[Dict]) -> Optional[Dict[str, Any]]:
        if not features_dict:
            return None
        cleaned = {}
        for k, v in features_dict.items():
            if v is None:
                continue
            if isinstance(v, bool):
                cleaned[k] = v
            else:
                f = _safe_float(v)
                if f is not None:
                    cleaned[k] = f
                elif isinstance(v, str):
                    cleaned[k] = v  # Preserve categorical strings
        return cleaned

    candle_ctx = _clean_dict(candle_features)
    volume_ctx = _clean_dict(volume_features)
    iv_ctx = _clean_dict(iv_features)
    oi_ctx = _clean_dict(oi_features)
    structure_ctx = _clean_dict(structure_features)
    greek_ctx = _clean_dict(greek_features)
    meta_ctx = _clean_dict(meta_features)
    if meta_ctx is not None:
        # Prefer the collector's recorded phase, using its inclusive boundaries
        # for older observations that contain only elapsed minutes.
        phase = _safe_float(meta_ctx.get("session_phase"))
        window = {0.0: "opening_hour", 1.0: "midday", 2.0: "late_session"}.get(phase)
        if window is None:
            minutes_open = _safe_float(meta_ctx.get("minutes_since_open"))
            if minutes_open is not None and minutes_open >= 0:
                if minutes_open <= 60.0:
                    window = "opening_hour"
                elif minutes_open <= 285.0:
                    window = "midday"
                else:
                    window = "late_session"
        if window is not None:
            meta_ctx["session_window"] = window

    signal_ctx["tentative_confidence"] = (
        signal_row.get("tentative_confidence")
        or (meta_ctx or {}).get("signal_tentative_confidence")
    )

    # Collector distances are measured from snapshot spot, not signal entry.
    # Reconstruct only saved levels, then find the nearest in the trade's path.
    if structure_ctx is not None:
        snapshot_spot = _safe_float(snapshot_row.get("spot"))
        candidates = []
        if snapshot_spot is not None and snapshot_spot > 0:
            for field, sign in (("dist_to_nearest_resistance", 1),
                                ("dist_to_nearest_support", -1),
                                ("dist_to_pdh", 1), ("dist_to_pdl", -1)):
                distance = _safe_float(structure_features.get(field))
                if distance is None:
                    continue
                level = snapshot_spot + sign * distance
                ahead = level - entry_price if direction == "BULLISH" else entry_price - level
                if math.isfinite(level) and level > 0 and ahead >= 0:
                    candidates.append((ahead, field))
        nearest, source = min(candidates) if candidates else (None, None)
        margin = nearest - t1_distance if nearest is not None else None
        clear = margin > 0 if margin is not None else None
        dist_pdh = _safe_float(structure_features.get("dist_to_pdh"))
        dist_pdl = _safe_float(structure_features.get("dist_to_pdl"))
        pd_position = _prior_day_position(dist_pdh, dist_pdl)
        if clear:
            runway_text = "No saved opposing level at or before T1; nearest saved level is beyond T1."
        elif clear is False:
            runway_text = "Saved opposing structure is at or before T1."
        elif pd_position in ("above_pdh", "below_pdl"):
            runway_text = (
                "No saved opposing level ahead of entry "
                "(already breaking outside prior day range)."
            )
        else:
            runway_text = "Unknown; no usable saved level ahead of entry."
        structure_ctx.update({
            "nearest_opposing_level_distance_pts": nearest,
            "nearest_opposing_level_source": source,
            "runway_margin_beyond_t1_pts": margin,
            "path_to_t1_clear": clear,
            "price_vs_prior_day_range": pd_position,
            "runway_assessment": runway_text,
        })

    # OI Wall position relative to entry
    wall_ctx = None
    if oi_wall_ctx and oi_wall_ctx.get("wall_strike") is not None:
        wall_strike = _safe_float(oi_wall_ctx.get("wall_strike"))
        if wall_strike is not None and entry_price:
            wall_distance = wall_strike - entry_price  # positive = above entry
            wall_ctx = {
                "wall_strike": wall_strike,
                "wall_option_type": oi_wall_ctx.get("wall_option_type"),
                "wall_oi": _safe_int(oi_wall_ctx.get("wall_oi")),
                "wall_oi_change_pct": _safe_float(oi_wall_ctx.get("wall_oi_change_pct")),
                "wall_distance_from_entry": round(wall_distance, 2),
                "wall_persistence_snapshots": _safe_int(oi_wall_ctx.get("persistence_snapshots")),
            }

    # Raw candle wick profile
    wick_profile = None
    if raw_candle:
        o = _safe_float(raw_candle.get("open"))
        h = _safe_float(raw_candle.get("high"))
        l = _safe_float(raw_candle.get("low"))
        c = _safe_float(raw_candle.get("close"))
        if all(v is not None for v in [o, h, l, c]):
            full_range = h - l
            if full_range > 0:
                body = abs(c - o)
                upper = h - max(o, c)
                lower = min(o, c) - l
                wick_profile = {
                    "body_pct": round(body / full_range, 4),
                    "upper_wick_pct": round(upper / full_range, 4),
                    "lower_wick_pct": round(lower / full_range, 4),
                    "is_green": c >= o,
                }

    # ATM Greeks for IV behavior
    atm_ctx = None
    if raw_atm_oi:
        ce = raw_atm_oi.get("ce", {})
        pe = raw_atm_oi.get("pe", {})
        atm_ctx = {
            "ce_iv": _safe_float(ce.get("iv")),
            "pe_iv": _safe_float(pe.get("iv")),
            "ce_delta": _safe_float(ce.get("delta")),
            "pe_delta": _safe_float(pe.get("delta")),
            "ce_oi": _safe_int(ce.get("oi")),
            "pe_oi": _safe_int(pe.get("oi")),
        }

    is_bull = direction == "BULLISH"
    directional_alignment = {
        "vwap_alignment": _directional_alignment_label(
            _safe_float((candle_ctx or {}).get("vwap_distance_pct")),
            is_bull,
            "favorable_side_of_vwap",
            "extended_against_vwap",
        ),
        "net_delta_alignment": _directional_alignment_label(
            _safe_float((greek_ctx or {}).get("net_delta")),
            is_bull,
            "dealer_delta_supports_direction",
            "dealer_delta_opposes_direction",
        ),
        "oi_bias_alignment": _directional_alignment_label(
            _safe_float((oi_ctx or {}).get("oi_bias")),
            is_bull,
            "oi_bias_supports_direction",
            "oi_bias_opposes_direction",
            positive_is_bullish=False,
        ),
    }

    # Explicit Data Dictionary to prevent LLM hallucination on custom metrics
    feature_definitions = {
        "vol_slope_5": "Linear regression slope of volume over the last 5 bars. Positive means volume is expanding.",
        "vol_ratio_20bar": "Current volume divided by the 20-bar moving average volume.",
        "pcr_oi": "Put-Call Ratio based on Open Interest. Values > 1.0 indicate more put OI than call OI.",
        "open_close_spread": "Distance between the open and close of the candle, normalized.",
        "dist_nearest_level_pct": "Distance to the nearest structural support/resistance level in percentage terms.",
        "avg_wall_distance_pct": "Average distance to massive OI walls in percentage terms.",
        "is_green": "True if candle close >= open (Bullish candle).",
        "candle.body_pct": "Candle body size as a percentage of closing price (e.g. 0.12 means 0.12% move).",
        "wick_profile.body_pct": "Candle body divided by high-low candle range (0.0 to 1.0 fraction of bar range).",
        "dist_to_pdh": "Signed points from spot to Prior Day High (negative means spot is already above PDH).",
        "dist_to_pdl": "Signed points from Prior Day Low to spot (negative means spot is already below PDL).",
        "price_vs_prior_day_range": "Whether spot is above_pdh, below_pdl, inside_prior_day_range, or unknown.",
        "signal.tentative_confidence": "Pre-gate rule-based detector tier before confidence suppression (HIGH or MEDIUM).",
        "signal.confidence": "Emitted detector tier after validation; suppression can occur without new market evidence.",
        "meta.session_window": "Intraday session phase: opening_hour (0–60m inclusive), midday (>60–285m inclusive), or late_session (>285m).",
        "candle.range_pct": "Trigger candle high-low range as a percentage of closing price.",
        "iv.iv_change_5": "Current ATM call implied volatility minus the fifth prior recorded IV observation. Positive indicates an increase.",
    }

    # Assemble full context
    context: Dict[str, Any] = {
        "feature_definitions": feature_definitions,
        "signal": signal_ctx,
        "directional_alignment": directional_alignment,
        "candle": candle_ctx,
        "volume": volume_ctx,
        "iv": iv_ctx,
        "oi": oi_ctx,
        "greeks": greek_ctx,
        "meta": meta_ctx,
        "structure": structure_ctx,
        "wick_profile": wick_profile,
        "oi_wall": wall_ctx,
        "atm_greeks": atm_ctx,
        "spot": _safe_float(snapshot_row.get("spot")),
        "snapshot_timestamp": snapshot_row.get("timestamp"),
    }

    # Optional XGBoost comparison
    if xgboost_row:
        context["xgboost_comparison"] = {
            "probability": _safe_float(xgboost_row.get("probability")),
            "confidence_tier": xgboost_row.get("confidence_tier"),
            "model_version": xgboost_row.get("model_version"),
        }

    return context
