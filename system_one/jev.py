"""system_one.jev — TypeSafe Jev inference client.

Batches seven independent questions over one compact state to the Jev model.
Maps typed responses into probability outputs, regime classification,
setup quality, and trap assessment.

This module must NOT import from main.py, ml_signal, SignalPredictor,
storage.py, or alerts.py.
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from typesafe_sdk import (
    Choice,
    Noul,
    RetryPolicy,
    Score,
    TypeSafeClient,
)

from . import PINNED_JEV_MODEL, QUESTION_VERSION

logger = logging.getLogger("system_one.jev")

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------
# Per TASK-20261218 (updating ADR-258): typesafe-sdk remains pinned at >=0.7.5,<0.8.0
# for Python 3.10 runtime compatibility, while DEFAULT_MODEL advances from jev-1.13.0
# to jev-1.16.0 (TypeSafe's LTSafe model released 2026-12-16). Can still be overridden
# dynamically via TYPESAFE_MODEL without code edits.
DEFAULT_MODEL = os.environ.get("TYPESAFE_MODEL", PINNED_JEV_MODEL)
DEFAULT_TIMEOUT = float(os.environ.get("TYPESAFE_TIMEOUT", "5.0"))


# ---------------------------------------------------------------------------
# Question definitions — versioned with QUESTION_VERSION
# ---------------------------------------------------------------------------
def build_questions() -> Dict[str, Any]:
    """Build the seven Jev questions for a signal evaluation.

    All questions evaluate the same state in parallel and cannot see
    each other's outputs. Question IDs are for code consumption only
    and are not sent to the model.
    """
    return {
        "first_barrier": Choice(
            instructions=(
                "Using only observation-time evidence for this intraday NIFTY spot signal "
                "(`signal.direction`), which price barrier is touched first before session close? "
                "Compare `signal.t1_distance_pts` and `signal.sl_distance_pts`, "
                "`signal.reward_to_risk`, `directional_alignment`, `meta.session_window`, and "
                "`structure.path_to_t1_clear`. Consider `signal.tentative_confidence` as a "
                "rule-based detector tier. Validation-driven suppression of `signal.confidence` "
                "does not supply additional market evidence. Weigh whether candle range (`candle.range_pct`), "
                "VWAP distance (`candle.vwap_distance_pct`), IV change (`iv.iv_change_5`), "
                "and nearby structure support continued movement or exhaustion in context. "
                "Treat missing observations as unknown."
            ),
            criteria={
                "t1_first": (
                    "Target 1 (`signal.target_1`) touches before the original "
                    "stop loss (`signal.original_stop_loss`)."
                ),
                "sl_first": (
                    "The original stop loss (`signal.original_stop_loss`) "
                    "touches before Target 1 (`signal.target_1`)."
                ),
                "neither_by_close": (
                    "Neither Target 1 nor the original stop loss touches before session close."
                ),
            },
        ),
        "t2_given_t1": Choice(
            instructions=(
                "Assuming Target 1 touched before the original stop loss, "
                "ARES then moves the stop to `signal.post_t1_stop_price` (the entry price). "
                "Does Target 2 (`signal.target_2`) touch before this post-T1 breakeven stop or session close? "
                "Intraday NIFTY momentum frequently stalls or pulls back to entry after T1 unless "
                "`directional_alignment` and `structure` runway remain clear."
            ),
            criteria={
                "t2_hits": "Sustained momentum and clear structural runway carry price to Target 2.",
                "t2_fails": "Momentum stalls or mean-reverts, hitting breakeven stop or closing before T2.",
                "insufficient_evidence": "The supplied snapshot lacks the necessary volume, OI, or structural data to make a reliable conditional prediction."
            }
        ),
        "market_regime": Choice(
            instructions="Classify the observed signal-time market regime.",
            criteria={
                "trending": (
                    "Sustained directional movement with confirming "
                    "participation."
                ),
                "range_choppy": (
                    "Range-bound or reversing movement with weak "
                    "follow-through."
                ),
                "volatile_event": (
                    "Event volatility dominates the observed structure."
                ),
                "insufficient_evidence": (
                    "The supplied snapshot does not support a classification."
                ),
            },
        ),
        "price_action_strength": Score(
            instructions=(
                "Rate how cleanly candlestick price action (`wick_profile`, `candle.range_pct`) and "
                "`directional_alignment.vwap_alignment` support the signal's direction. "
                "Consider VWAP distance (`candle.vwap_distance_pct`) and IV change "
                "(`iv.iv_change_5`) as context for follow-through or exhaustion."
            ),
            criteria=[
                "Contradictory or actively hostile price action.",
                "Weak, over-extended, or ambiguous candle shapes.",
                "Acceptable price action but lacking standout conviction.",
                "Strong directional conviction aligned with trade thesis.",
                "Exceptional, textbook price action with room to run."
            ]
        ),
        "structural_clarity": Score(
            instructions=(
                "Rate how favorable the structural path (`structure.path_to_t1_clear`, "
                "`structure.price_vs_prior_day_range`, walls) is for reaching Target 1."
            ),
            criteria=[
                "Blocked by immediate, heavy structure.",
                "Significant structural friction.",
                "Moderate runway or unknown beyond prior-day range.",
                "Clear structural runway to targets.",
                "Wide open structural vacuum to targets."
            ]
        ),
        "confluence_rating": Score(
            instructions=(
                "Rate secondary-factor alignment (`directional_alignment`, volume, IV, options OI) "
                "with `signal.direction`. Account correctly for sign in BEARISH vs BULLISH trades."
            ),
            criteria=[
                "Secondary factors strongly contradict the trade.",
                "Secondary factors lean against the trade or are missing entirely.",
                "Mixed secondary factors (some supportive, some missing/neutral).",
                "Good alignment of volume and options data.",
                "Perfect confluence across all secondary metrics."
            ]
        ),
        "is_trap": Noul(
            instructions=(
                "Does the supplied evidence indicate a false break or "
                "stop sweep that would invalidate the trade thesis?"
            ),
        ),
    }


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass
class JevResult:
    """Structured result from a Jev inference call."""

    # Probabilities (0-1)
    t1_hit_prob: float
    t2_hit_prob: float  # P(T1 first) × P(T2 | T1)
    sl_hit_prob: float

    # Regime
    regime: str
    regime_distribution: Dict[str, float]
    regime_confidence: float

    # Quality (0-10 scale)
    setup_quality: float
    setup_quality_confidence: float

    # Trap
    is_trap_prob: float

    # Model metadata
    engine_name: str
    question_version: str

    # Raw response for archival
    raw_response: Dict[str, Any] = field(default_factory=dict)

    # Timing
    latency_ms: float = 0.0


# ---------------------------------------------------------------------------
# Inference
# ---------------------------------------------------------------------------
def invoke_jev(
    state: Dict[str, Any],
    model: Optional[str] = None,
    timeout: Optional[float] = None,
    dispatch_deadline: Optional[float] = None,
) -> JevResult:
    """Call TypeSafe Jev with the prepared signal context.

    Sends one request with seven batched questions. No automatic retries
    (max_retries=0). The caller must already own an acknowledged INVOKING
    job before calling this function.

    Args:
        state: Exact context dict from context.build_context().
        model: Jev model identifier. Defaults to TYPESAFE_MODEL env.
        timeout: Request timeout in seconds. Defaults to TYPESAFE_TIMEOUT env.
        dispatch_deadline: Conservative monotonic freshness deadline from the database gate.

    Returns:
        JevResult with all probability outputs and metadata.

    Raises:
        TypeSafeError: On API key or validation errors.
        TypeSafeAPIError: On API response errors.
        TypeSafeAPITimeoutError: On request timeout.
    """
    model = model or DEFAULT_MODEL
    timeout = timeout or DEFAULT_TIMEOUT
    questions = build_questions()

    start = time.monotonic()

    with TypeSafeClient(
        model=model,
        retry=RetryPolicy(max_retries=0),
        timeout=timeout,
    ) as client:
        if dispatch_deadline is not None:
            remaining = dispatch_deadline - time.monotonic()
            if not math.isfinite(remaining) or remaining <= 0:
                raise ValueError("invocation dispatch window elapsed during SDK setup")
            timeout = min(timeout, remaining)
        response = client.system_one(state=state, questions=questions, timeout=timeout)

    elapsed_ms = (time.monotonic() - start) * 1000

    # Extract first_barrier Choice distribution
    barrier = response.choices["first_barrier"]
    p_t1 = barrier.probabilities.get("t1_first", 0.0)
    p_sl = barrier.probabilities.get("sl_first", 0.0)

    # T2 conditional probability from Choice
    t2_choice = response.choices["t2_given_t1"]
    p_t2_given_t1 = t2_choice.probabilities.get("t2_hits", 0.0)
    p_t2 = p_t1 * p_t2_given_t1  # Joint: P(T1 first) × P(T2 | T1)

    # Regime
    regime_answer = response.choices["market_regime"]

    # Composite setup quality:
    def _scale_score(ans: Any) -> float:
        return ans.score * (10.0 / (len(ans.legend) - 1))

    pa_ans = response.scores["price_action_strength"]
    struct_ans = response.scores["structural_clarity"]
    conf_ans = response.scores["confluence_rating"]

    pa_score = _scale_score(pa_ans)
    struct_score = _scale_score(struct_ans)
    conf_score = _scale_score(conf_ans)

    # Composite: 40% PA, 40% Structure, 20% Confluence
    quality_scaled = (0.4 * pa_score) + (0.4 * struct_score) + (0.2 * conf_score)

    # Trap probability
    trap_prob = response.nouls["is_trap"].noul

    # Build serializable raw response for archival
    raw = {
        "first_barrier": {
            "choice": barrier.choice,
            "confidence": barrier.confidence,
            "probabilities": dict(barrier.probabilities),
        },
        "t2_given_t1": {
            "choice": t2_choice.choice,
            "confidence": t2_choice.confidence,
            "probabilities": dict(t2_choice.probabilities),
        },
        "market_regime": {
            "choice": regime_answer.choice,
            "confidence": regime_answer.confidence,
            "probabilities": dict(regime_answer.probabilities),
        },
        "price_action_strength": {
            "score": pa_ans.score,
            "probabilities": {str(k): v for k, v in pa_ans.probabilities.items()},
        },
        "structural_clarity": {
            "score": struct_ans.score,
            "probabilities": {str(k): v for k, v in struct_ans.probabilities.items()},
        },
        "confluence_rating": {
            "score": conf_ans.score,
            "probabilities": {str(k): v for k, v in conf_ans.probabilities.items()},
        },
        "is_trap": {
            "noul": trap_prob,
        },
        "model": response.model,
        "request_id": response.request_id,
        "usage": {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
        },
    }

    # Minimum confidence among the scored components as a proxy
    composite_conf = min(pa_ans.confidence, struct_ans.confidence, conf_ans.confidence)

    return JevResult(
        t1_hit_prob=round(p_t1, 6),
        t2_hit_prob=round(p_t2, 6),
        sl_hit_prob=round(p_sl, 6),
        regime=regime_answer.choice,
        regime_distribution=dict(regime_answer.probabilities),
        regime_confidence=regime_answer.confidence,
        setup_quality=round(quality_scaled, 2),
        setup_quality_confidence=composite_conf,
        is_trap_prob=round(trap_prob, 6),
        engine_name=response.model,
        question_version=QUESTION_VERSION,
        raw_response=raw,
        latency_ms=round(elapsed_ms, 1),
    )
