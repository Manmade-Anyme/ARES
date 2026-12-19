"""Unit tests for TASK-258: TypeSafe SDK 0.7.5 Upgrade and Jev Model."""

import importlib
from pathlib import Path

import typesafe_sdk
from typesafe_sdk import Choice, Noul, RetryPolicy, Score, TypeSafeClient

import system_one.jev as jev_module
from system_one.jev import build_questions


def test_typesafe_sdk_version_boundary():
    """Verify installed typesafe-sdk is within [0.7.5, 0.8.0) window."""
    version = typesafe_sdk.__version__
    parts = [int(p) for p in version.split(".")[:3]]
    assert parts >= [0, 7, 5], f"Version {version} is below minimum 0.7.5"
    assert parts < [0, 8, 0], f"Version {version} is >= 0.8.0 (breaking)"


def test_requirements_pinning():
    """Verify requirements.txt constrains typesafe-sdk per ADR-258."""
    repo_root = Path(__file__).resolve().parents[2]
    req_file = repo_root / "requirements.txt"
    assert req_file.exists(), "requirements.txt not found"

    content = req_file.read_text()
    assert "typesafe-sdk>=0.7.5,<0.8.0" in content, (
        "requirements.txt must explicitly pin typesafe-sdk>=0.7.5,<0.8.0"
    )


def test_default_model_uses_jev_1_16_0():
    """Verify default production model is pinned to jev-1.16.0 LTSafe."""
    assert jev_module.DEFAULT_MODEL == "jev-1.16.0"


def test_default_model_env_override(monkeypatch):
    """Verify TYPESAFE_MODEL dynamically overrides DEFAULT_MODEL."""
    monkeypatch.setenv("TYPESAFE_MODEL", "jev-1.14.0")
    importlib.reload(jev_module)
    try:
        assert jev_module.DEFAULT_MODEL == "jev-1.14.0"
    finally:
        monkeypatch.delenv("TYPESAFE_MODEL", raising=False)
        importlib.reload(jev_module)
        assert jev_module.DEFAULT_MODEL == "jev-1.16.0"


def test_watch_prediction_uses_jev_1_16_0_and_supports_override(monkeypatch):
    """Verify watch Jev client defaults to jev-1.16.0 and respects TYPESAFE_MODEL."""
    from unittest.mock import patch
    from types import SimpleNamespace
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from oi_watch_context import build_watch_context
    from system_one.watch_prediction import invoke_watch_jev

    ist = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 10, 8, 9, 28, 33, tzinfo=ist)
    bars = [
        SimpleNamespace(
            timestamp=now.replace(minute=15 + i, second=0),
            open=22520 - i, high=22522 - i, low=22518 - i, close=22519 - i,
            volume=100, vwap=22519 - i, sampled_at=now, complete=True,
        )
        for i in range(13)
    ]
    bias = SimpleNamespace(
        wall_key="CE:22500", wall_strike=22500, wall_option_type="CE",
        direction="BEARISH", wall_oi=5090000, wall_oi_change_pct=9.5,
        relative_percentile=99, persistence_snapshots=3,
        persistence_duration_seconds=120, first_seen=now - timedelta(minutes=2),
        last_seen=now, favourable_excursion_pts=20,
    )
    state = build_watch_context(
        bias, 22489.75, now, candles=bars,
        full_chain=[{"strike": 22500, "ce_oi": 5090000, "pe_oi": 500000}],
        levels=[SimpleNamespace(price=22430, source="PDL", strength=3)],
        pdh=22600, pdl=22430, expiry_date="2026-10-13",
    )
    choices = {"established_trend": .7, "fragile_trend": .2, "range_bound": .05,
               "opposing_trend": .04, "insufficient_evidence": .01}

    def _score():
        return SimpleNamespace(
            score=3, confidence=.9, probabilities={0: 0, 1: 0, 2: 0, 3: 1, 4: 0},
            legend={i: str(i) for i in range(5)},
        )

    resp = SimpleNamespace(
        nouls={"directional_close": SimpleNamespace(noul=.68)},
        choices={"outlook": SimpleNamespace(choice="established_trend", probabilities=choices, confidence=.8)},
        scores={k: _score() for k in ("wall_support", "price_support", "structural_runway")},
        model="jev-1.16.0", request_id="r1", model_dump=lambda **_: {"model": "jev-1.16.0"},
    )
    monkeypatch.delenv("TYPESAFE_MODEL", raising=False)
    with patch("system_one.watch_prediction.TypeSafeClient") as sdk:
        sdk.return_value.__enter__.return_value.system_one.return_value = resp
        invoke_watch_jev(state)
        assert sdk.call_args.kwargs["model"] == "jev-1.16.0"

    monkeypatch.setenv("TYPESAFE_MODEL", "jev-custom")
    with patch("system_one.watch_prediction.TypeSafeClient") as sdk:
        sdk.return_value.__enter__.return_value.system_one.return_value = resp
        invoke_watch_jev(state)
        assert sdk.call_args.kwargs["model"] == "jev-custom"


def test_typesafe_client_contract_under_sdk_0_7_5():
    """Verify TypeSafeClient instantiation contract under SDK 0.7.5."""
    client = TypeSafeClient(
        api_key="test-key",
        timeout=5.0,
        retry=RetryPolicy(max_retries=0),
    )
    assert client is not None


def test_build_questions_primitives_compatible():
    """Verify Choice, Score, and Noul construct valid structures."""
    questions = build_questions()
    assert len(questions) == 7
    assert isinstance(questions["first_barrier"], Choice)
    assert isinstance(questions["t2_given_t1"], Choice)
    assert isinstance(questions["market_regime"], Choice)
    assert isinstance(questions["is_trap"], Noul)
    assert isinstance(questions["price_action_strength"], Score)
    assert isinstance(questions["structural_clarity"], Score)
    assert isinstance(questions["confluence_rating"], Score)
    assert "tentative_confidence" in questions["first_barrier"].instructions
    assert "session_window" in questions["first_barrier"].instructions
    assert "range_pct" in questions["price_action_strength"].instructions
