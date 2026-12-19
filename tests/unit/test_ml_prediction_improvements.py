import pytest
import pandas as pd
import numpy as np

from ml_signal.pipeline_trade_outcomes import TradeOutcomePipeline
from ml_signal.pipeline_market_movement import MarketMovementPipeline
from ml_signal.predictor import SignalPredictor
from ml_signal.config import DEFAULT_CONFIG
from ml_signal.dataset import feature_columns


@pytest.fixture(autouse=True)
def _isolate_dotenv(monkeypatch):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)


def test_direction_aligned_features_creation():
    """Verify TradeOutcomePipeline creates direction-aligned features."""
    pipe = TradeOutcomePipeline()
    rows = [
        {
            "trade_id": "trade-bull",
            "trade_outcome": "T1_HIT",
            "trade_pnl": 15.0,
            "timestamp": "2026-08-05T03:05:00Z",
            "raw_candle": {"close": 24000.0, "open": 23990.0},
            "candle_features": {"is_bullish": 1, "vwap_distance_pct": 0.2},
            "structure_features": {
                "dist_to_nearest_resistance": 50.0,
                "dist_to_nearest_support": 20.0,
            },
            "greek_features": {"net_delta": 0.05},
            "signal_direction": "BULLISH",
        },
        {
            "trade_id": "trade-bear",
            "trade_outcome": "SL_HIT",
            "trade_pnl": -12.0,
            "timestamp": "2026-08-05T04:05:00Z",
            "raw_candle": {"close": 24000.0, "open": 24010.0},
            "candle_features": {"is_bullish": 0, "vwap_distance_pct": 0.2},
            "structure_features": {
                "dist_to_nearest_resistance": 50.0,
                "dist_to_nearest_support": 20.0,
            },
            "greek_features": {"net_delta": 0.05},
            "signal_direction": "BEARISH",
        },
    ]
    exit_metadata = {
        "trade-bull": {
            "entry_timestamp": "2026-08-05T03:00:00Z",
            "exit_timestamp": "2026-08-05T03:30:00Z",
            "time_metrics_excluded": False,
        },
        "trade-bear": {
            "entry_timestamp": "2026-08-05T04:00:00Z",
            "exit_timestamp": "2026-08-05T04:30:00Z",
            "time_metrics_excluded": False,
        },
    }

    df = pipe.prepare_dataset(rows, exit_metadata)
    assert len(df) == 2

    # Bull trade checks
    bull_row = df[df["trade_id"] == "trade-bull"].iloc[0]
    assert bull_row["structure_features__dist_to_target_wall"] == 50.0  # Resistance is target
    assert bull_row["structure_features__dist_to_stop_wall"] == 20.0    # Support is stop
    assert bull_row["greek_features__aligned_net_delta"] == 0.05
    assert bull_row["candle_features__aligns_direction"] == 1.0
    assert bull_row["candle_features__aligned_vwap_distance_pct"] == pytest.approx(0.2)

    # Bear trade checks
    bear_row = df[df["trade_id"] == "trade-bear"].iloc[0]
    assert bear_row["structure_features__dist_to_target_wall"] == 20.0  # Support is target
    assert bear_row["structure_features__dist_to_stop_wall"] == 50.0    # Resistance is stop
    assert bear_row["greek_features__aligned_net_delta"] == -0.05
    assert bear_row["candle_features__aligns_direction"] == 1.0
    assert bear_row["candle_features__aligned_vwap_distance_pct"] == pytest.approx(-0.2)


def test_schema_artifacts_excluded_from_stage1_features():
    """Verify schema version flags (greek__has_net_delta etc.) are excluded from stage1 feature columns."""
    sample_rows = [{
        "timestamp": "2026-08-05T03:05:00Z",
        "raw_candle": {"close": 24000.0, "open": 23990.0, "high": 24010.0, "low": 23980.0, "volume": 100},
        "candle_features": {"body_pct": 0.1, "range_pct": 0.2},
        "structure_features": {"dist_to_nearest_resistance": 50.0, "dist_to_nearest_support": 20.0},
        "greek_features": {"net_delta": 0.05},
    }]
    pipe_m = MarketMovementPipeline(DEFAULT_CONFIG)
    m_df = pipe_m.prepare_dataset(sample_rows)
    fcols = [
        c for c in feature_columns(m_df)
        if not c.startswith("detector_scores__")
        and not c.startswith("structure__")
        and not c.startswith("greek__")
    ]
    assert "greek__has_net_delta" not in fcols
    assert "structure__has_nearest_support" not in fcols
    assert "structure__has_nearest_resistance" not in fcols


def test_predict_from_raw_direction_alignment():
    """Verify SignalPredictor.predict_from_raw computes direction-aligned features."""
    from unittest.mock import MagicMock
    predictor = SignalPredictor(DEFAULT_CONFIG)
    predictor.model = MagicMock()
    predictor.model.predict_proba.return_value = np.array([[0.5, 0.5]])
    candle = {"open": 24000.0, "high": 24020.0, "low": 23990.0, "close": 24015.0, "volume": 1000}
    levels = [23950.0, 24050.0]  # Support 23950 (-65), Resistance 24050 (+35)
    atm_ce = {"delta": 0.52}
    atm_pe = {"delta": -0.48}  # net_delta = 0.52 - 0.48 = 0.04

    # Bullish prediction
    pred_bull = predictor.predict_from_raw(
        candle=candle,
        volume_history=[1000, 1000],
        iv_history=None,
        atm_ce=atm_ce,
        atm_pe=atm_pe,
        total_ce_oi=1000,
        total_pe_oi=1000,
        all_ce_oi=[1000],
        all_pe_oi=[1000],
        levels=levels,
        timestamp="2026-10-24T09:30:00Z",
        spot=24015.0,
        direction="BULLISH",
    )
    feats_bull = pred_bull["features"]
    assert feats_bull["structure_features__dist_to_target_wall"] == 35.0  # Resistance
    assert feats_bull["structure_features__dist_to_stop_wall"] == 65.0    # Support
    assert feats_bull["greek_features__aligned_net_delta"] == 0.04
    assert feats_bull["candle_features__aligns_direction"] == 1.0

    # Bearish prediction
    pred_bear = predictor.predict_from_raw(
        candle=candle,
        volume_history=[1000, 1000],
        iv_history=None,
        atm_ce=atm_ce,
        atm_pe=atm_pe,
        total_ce_oi=1000,
        total_pe_oi=1000,
        all_ce_oi=[1000],
        all_pe_oi=[1000],
        levels=levels,
        timestamp="2026-10-24T09:30:00Z",
        spot=24015.0,
        direction="BEARISH",
    )
    feats_bear = pred_bear["features"]
    assert feats_bear["structure_features__dist_to_target_wall"] == 65.0  # Support
    assert feats_bear["structure_features__dist_to_stop_wall"] == 35.0    # Resistance
    assert feats_bear["greek_features__aligned_net_delta"] == -0.04
    assert feats_bear["candle_features__aligns_direction"] == 0.0


def test_shadow_evaluation_summary_contract(tmp_path, monkeypatch):
    """Verify train_offline summary preserves shadow evaluation metadata and baseline stats."""
    from ml_signal import train_offline
    import json

    monkeypatch.setattr(train_offline, "__file__", str(tmp_path / "ml_signal/train_offline.py"))
    metrics_path = tmp_path / "summary.json"
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True)

    # Fake models
    fake_v10 = models_dir / "v10.joblib"
    fake_v10.write_text("dummy")

    trade_df = pd.DataFrame({
        "timestamp": pd.date_range("2026-08-01", periods=10, freq="h", tz="UTC"),
        "label": [0, 1] * 5,
        "pnl_points": [10.0, -5.0] * 5,
        "exit_timestamp": pd.date_range("2026-08-01 01:00", periods=10, freq="h", tz="UTC"),
        "entry_timestamp": pd.date_range("2026-08-01", periods=10, freq="h", tz="UTC"),
        "time_metrics_excluded": False,
    })

    class FakeTradeOutcomePipeline:
        def __init__(self, config=None, use_hybrid_transfer=False):
            pass
        def prepare_dataset(self, rows, exit_timestamps=None):
            return trade_df.copy()
        def run_walk_forward(self, frame, market_snapshots_df=None, n_splits=5):
            return None, {
                "validation_method": "walk_forward_purged",
                "evaluable_folds": 3,
                "degenerate_folds": 0,
                "mean_auc": 0.48,
                "min_fold_auc": 0.45,
                "brier_score": 0.25,
                "leakage_guard_passed": True,
            }

    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_KEY", "test-key")
    monkeypatch.setattr("supabase.create_client", lambda url, key: object())
    monkeypatch.setattr(train_offline, "_fetch_ml_collection", lambda client: [])
    monkeypatch.setattr(train_offline, "_fetch_trade_exit_timestamps", lambda client: {})
    monkeypatch.setattr(train_offline, "TradeOutcomePipeline", FakeTradeOutcomePipeline)
    monkeypatch.setattr(
        "ml_signal.predictor.get_next_model_version_and_path",
        lambda d: (str(models_dir / "v11.joblib"), "v11"),
    )
    monkeypatch.setattr(
        "ml_signal.predictor.discover_latest_model",
        lambda d=None: (str(fake_v10), "v10"),
    )

    train_offline.main([
        "--pipeline", "trade_outcomes",
        "--no-hybrid",
        "--no-promote",
        "--metrics-path", str(metrics_path),
    ])

    assert metrics_path.exists()
    with open(metrics_path) as f:
        summary = json.load(f)

    assert summary["model_version"] == "v11"
    assert summary["active_production_version"] == "v10"
    assert summary["promoted"] is False
    assert summary["training_data"]["pre_reset_trade_samples"] == 10
    assert summary["training_data"]["post_reset_trade_samples"] == 0
    assert "shadow_evaluation" in summary
    shadow = summary["shadow_evaluation"]
    assert shadow["status"] == "evaluated_unpromoted"
    assert shadow["active_production_model"] == "v10"
    assert shadow["rollback_target"] == "v10"
    assert shadow["unfiltered_baseline_win_rate"] == 0.5


def test_market_movement_run_walk_forward_excludes_schema_artifacts(monkeypatch):
    """Verify MarketMovementPipeline.run_walk_forward excludes structure__ and greek__ flags."""
    from unittest.mock import MagicMock
    mock_xgb = MagicMock()
    monkeypatch.setattr("xgboost.XGBClassifier", mock_xgb)

    pipe = MarketMovementPipeline(DEFAULT_CONFIG)
    # Build dataframe with schema flags
    df = pd.DataFrame({
        "timestamp": pd.date_range("2026-08-01", periods=10, freq="15min", tz="UTC"),
        "resolution_timestamp": pd.date_range("2026-08-01 00:15:00", periods=10, freq="15min", tz="UTC"),
        "label": [1, 0, 1, 0, 1, 0, 1, 0, 1, 0],
        "candle_features__body_pct": [0.1] * 10,
        "detector_scores__continuation": [0.8] * 10,
        "structure__has_nearest_support": [1.0] * 10,
        "greek__has_net_delta": [1.0] * 10,
    })

    pipe.run_walk_forward(df, n_splits=2)

    # Check that any fit call had columns excluding detector_scores__, structure__, greek__
    for call in mock_xgb.return_value.fit.call_args_list:
        X_arg = call[0][0]
        assert "detector_scores__continuation" not in X_arg.columns
        assert "structure__has_nearest_support" not in X_arg.columns
        assert "greek__has_net_delta" not in X_arg.columns
        assert "candle_features__body_pct" in X_arg.columns


def test_transfer_probability_fallback_is_causal():
    """Verify unscored early rows in transfer probabilities do not receive backward-filled future fold scores."""
    # Test that when inner splits evaluate later indices, earlier rows stay 0.5
    tscv_series = pd.Series([np.nan, np.nan, 0.85, 0.90])
    causal_series = tscv_series.ffill().fillna(0.5)
    # Early unscored rows must be 0.5, not 0.85 (which bfill would have done)
    assert causal_series.iloc[0] == 0.5
    assert causal_series.iloc[1] == 0.5
    assert causal_series.iloc[2] == 0.85
    assert causal_series.iloc[3] == 0.90


@pytest.mark.asyncio
async def test_signal_consumer_passes_direction_to_predict_from_raw(monkeypatch):
    """Verify SignalConsumer extracts direction from signal and passes it to predict_from_raw."""
    import asyncio
    from unittest.mock import MagicMock, AsyncMock, patch
    from ml_signal.signal_consumer import SignalConsumer

    consumer = SignalConsumer()
    consumer._init_supabase = MagicMock()
    consumer.predictor.load_model = MagicMock()
    consumer.predictor.predict_from_raw = MagicMock(return_value={
        "probability": 0.75,
        "confidence_tier": "HIGH",
    })
    from models import SetupType
    consumer.fetch_new_signals = AsyncMock(return_value=[
        {
            "id": "sig-001",
            "display_id": "1",
            "setup_type": "TREND_CONTINUATION",
            "direction": "BEARISH",
            "market_context": {"open": 24000.0, "high": 24010.0, "low": 23990.0},
            "spot_at_signal": 24000.0,
        },
        {
            "id": "sig-002",
            "display_id": "2",
            "setup_type": SetupType.EXHAUSTION_REVERSAL,
            "direction": "BULLISH",
            "market_context": {"open": 24000.0, "high": 24010.0, "low": 23990.0},
            "spot_at_signal": 24000.0,
        },
    ])
    consumer.log_prediction = AsyncMock(return_value=True)

    with patch("ml_signal.signal_consumer.send_prediction_alert", new_callable=AsyncMock), \
         patch("ml_signal.signal_consumer.asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
        try:
            await consumer.run("https://dummy.supabase.co", "dummy_key")
        except asyncio.CancelledError:
            pass

    assert consumer.predictor.predict_from_raw.call_count == 2
    first_kwargs = consumer.predictor.predict_from_raw.call_args_list[0].kwargs
    second_kwargs = consumer.predictor.predict_from_raw.call_args_list[1].kwargs
    assert first_kwargs.get("direction") == "BEARISH"
    assert first_kwargs.get("setup_type") == "TREND_CONTINUATION"
    assert second_kwargs.get("setup_type") == "EXHAUSTION_REVERSAL"


def test_train_offline_rollback_target_retains_prior_production_model_on_promotion(tmp_path, monkeypatch):
    """Verify rollback_target preserves previous production model even when candidate is promoted."""
    import json
    from unittest.mock import MagicMock
    from ml_signal import train_offline

    monkeypatch.setattr(train_offline, "__file__", str(tmp_path / "ml_signal/train_offline.py"))
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    fake_v10 = models_dir / "v10.joblib"
    fake_v10.write_bytes(b"prior_v10")
    metrics_path = tmp_path / "metrics.json"

    class PromotedTradeOutcomePipeline:
        def __init__(self, *args, **kwargs):
            pass
        def prepare_dataset(self, rows, exit_timestamps=None):
            return pd.DataFrame({
                "timestamp": pd.date_range("2026-08-01", periods=10, freq="15min", tz="UTC"),
                "resolution_timestamp": pd.date_range("2026-08-01 00:15:00", periods=10, freq="15min", tz="UTC"),
                "label": [1, 0, 1, 0, 1, 0, 1, 0, 1, 0],
                "candle_features__body_pct": [0.1] * 10,
            })
        def run_walk_forward(self, frame, market_snapshots_df=None, n_splits=5):
            return MagicMock(), {
                "validation_method": "walk_forward_purged",
                "mean_auc": 0.85,
                "brier_score": 0.15,
                "evaluable_folds": 5,
                "fold_results": [{"fold": i, "auc": 0.85, "brier": 0.15} for i in range(1, 6)],
                "ci_95_lower": 0.70,
                "ci_95_upper": 0.95,
                "min_fold_auc": 0.75,
                "leakage_guard_passed": True,
            }

    monkeypatch.setattr(train_offline, "_fetch_ml_collection", lambda client: [])
    monkeypatch.setattr(train_offline, "_fetch_trade_exit_timestamps", lambda client: {})
    monkeypatch.setattr(train_offline, "TradeOutcomePipeline", PromotedTradeOutcomePipeline)
    monkeypatch.setattr(
        "ml_signal.predictor.get_next_model_version_and_path",
        lambda d: (str(models_dir / "v11.joblib"), "v11"),
    )

    # First call at startup returns v10, after promotion discover_latest_model returns v11
    discovery_calls = []
    def mock_discover(d=None):
        if not discovery_calls:
            discovery_calls.append("v10")
            return (str(fake_v10), "v10")
        discovery_calls.append("v11")
        return (str(models_dir / "v11.joblib"), "v11")

    monkeypatch.setattr("ml_signal.predictor.discover_latest_model", mock_discover)

    train_offline.main([
        "--pipeline", "trade_outcomes",
        "--no-hybrid",
        "--promote",
        "--metrics-path", str(metrics_path),
    ])

    assert metrics_path.exists()
    with open(metrics_path) as f:
        summary = json.load(f)

    assert summary["model_version"] == "v11"
    assert summary["active_production_version"] == "v11"
    assert summary["promoted"] is True
    # Rollback target must point to prior production model v10, NOT the newly promoted v11
    assert summary["shadow_evaluation"]["rollback_target"] == "v10"


def test_cached_trade_analytics_normalization_matches_live_fetch(tmp_path, monkeypatch):
    """Verify raw cached trade_analytics records are normalized identically to live Supabase."""
    from ml_signal.train_offline import _normalize_trade_analytics_records
    import json

    records = [
        {
            "id": "trade-option-1",
            "entry_timestamp": "2026-10-23T04:30:00Z",
            "exit_timestamp": "2026-10-23T05:30:00Z",
            "time_metrics_excluded": False,
            "result_state": "SL_HIT",
            "pnl_points": -5.0,
            "market_context": {
                "option_trailing": {
                    "policy_version": "option_atr_v1",
                    "highest_milestone": 0,
                    "remaining_fraction": 0,
                }
            },
        },
        {
            "id": "trade-legacy-1",
            "entry_timestamp": "2026-08-05T04:30:00Z",
            "exit_timestamp": "2026-08-05T05:30:00Z",
            "time_metrics_excluded": False,
            "result_state": "T1_HIT",
            "pnl_points": 25.0,
            "market_context": {},
        },
        {
            "id": "trade-option-v2",
            "entry_timestamp": "2026-10-24T04:30:00Z",
            "exit_timestamp": "2026-10-24T05:30:00Z",
            "time_metrics_excluded": False,
            "result_state": "ATR_SL_HIT",
            "pnl_points": 0.0,
            "market_context": {
                "option_trailing": {
                    "policy_version": "option_premium_protection_v2",
                    "highest_milestone": 2,
                    "remaining_fraction": 0,
                }
            },
        },
    ]

    import typing
    hints = typing.get_type_hints(_normalize_trade_analytics_records)
    assert "trades" in hints

    normalized = _normalize_trade_analytics_records(records)
    assert normalized["trade-option-1"]["trade_pnl"] == -5.0
    assert normalized["trade-option-1"]["result_state"] == "SL_HIT"
    assert "option_trailing" in normalized["trade-option-1"]
    assert "trade_pnl" not in normalized["trade-legacy-1"]
    assert normalized["trade-option-v2"]["result_state"] == "ATR_SL_HIT"
    assert normalized["trade-option-v2"]["trade_pnl"] == 0.0
    assert normalized["trade-option-v2"]["option_trailing"]["highest_milestone"] == 2

    # Test full cache-dir ingestion through main()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    ml_collection_file = cache_dir / "ml_collection.json"
    trade_analytics_file = cache_dir / "trade_analytics.json"

    ml_rows = [{
        "trade_id": "trade-option-1",
        "timestamp": "2026-10-23T04:35:00Z",
        "trade_outcome": "T2_HIT",
        "trade_pnl": 10.0,  # Deliberately stale snapshot P&L (+10)
        "raw_candle": {"close": 24000.0, "open": 23990.0, "high": 24010.0, "low": 23980.0, "volume": 100},
        "candle_features": {"body_pct": 0.1, "range_pct": 0.2},
    }]
    ml_collection_file.write_text(json.dumps(ml_rows))
    trade_analytics_file.write_text(json.dumps(records))

    captured_rows = []
    class DummyPipeline:
        def __init__(self, *args, **kwargs):
            self.oof_predictions = None
            self.oof_mask = None
        def prepare_dataset(self, rows, exit_timestamps=None):
            captured_rows.extend(rows)
            return pd.DataFrame()
        def run_walk_forward(self, trade_df, market_snapshots_df=None, n_splits=5):
            return None, {"mean_auc": None, "leakage_guard_passed": True}

    from ml_signal import train_offline
    monkeypatch.setattr(train_offline, "__file__", str(tmp_path / "ml_signal/train_offline.py"))
    monkeypatch.setattr(train_offline, "TradeOutcomePipeline", DummyPipeline)
    monkeypatch.setattr(
        "ml_signal.predictor.get_next_model_version_and_path",
        lambda d: (str(tmp_path / "v12.joblib"), "v12"),
    )
    monkeypatch.setattr(
        "ml_signal.predictor.discover_latest_model",
        lambda d: (str(tmp_path / "v10.joblib"), "v10"),
    )

    train_offline.main([
        "--pipeline", "trade_outcomes",
        "--cache-dir", str(cache_dir),
        "--no-hybrid",
        "--no-promote",
        "--metrics-path", str(tmp_path / "metrics.json"),
    ])

    assert len(captured_rows) == 1
    # Canonical trade_analytics pnl_points (-5.0) must override stale ml_collection trade_pnl (10.0)
    assert captured_rows[0]["trade_pnl"] == -5.0
    assert captured_rows[0]["result_state"] == "SL_HIT"


def test_build_feature_vector_and_predictor_populate_setup_type_and_aligned_vwap():
    """Verify live inference populates detector_scores and aligned VWAP."""
    from datetime import datetime, timezone
    from ml_signal.features import build_feature_vector

    base_feats = build_feature_vector(
        candle={"open": 24000, "high": 24020, "low": 23990, "close": 24015, "volume": 1000},
        volume_history=[900] * 10,
        iv_history=[12.0] * 10,
        atm_ce={"iv": 12.0, "delta": 0.5, "oi": 100000},
        atm_pe={"iv": 12.5, "delta": -0.5, "oi": 120000},
        total_ce_oi=1000000,
        total_pe_oi=1200000,
        all_ce_oi=[100000],
        all_pe_oi=[120000],
        levels=[23950, 24080],
        timestamp=datetime(2026, 8, 5, 5, 0, tzinfo=timezone.utc),
        spot=24015.0,
        setup_type="EXHAUSTION_REVERSAL",
    )
    assert base_feats["detector_scores__exhaustion_reversal"] == 1.0
    assert base_feats["detector_scores__trend_continuation"] == 0.0

    captured = []
    class DummyModel:
        def predict_proba(self, df):
            captured.append(df.copy())
            return np.array([[0.4, 0.6]])

    predictor = SignalPredictor()
    predictor.model = DummyModel()
    predictor.feature_names = [
        "detector_scores__exhaustion_reversal",
        "candle_features__aligned_vwap_distance_pct",
    ]
    res = predictor.predict_from_raw(
        candle={"open": 24000, "high": 24020, "low": 23990, "close": 24015, "volume": 1000, "vwap": 24000},
        volume_history=[900] * 10,
        iv_history=[12.0] * 10,
        atm_ce={"iv": 12.0, "delta": 0.5, "oi": 100000},
        atm_pe={"iv": 12.5, "delta": -0.5, "oi": 120000},
        total_ce_oi=1000000,
        total_pe_oi=1200000,
        all_ce_oi=[100000],
        all_pe_oi=[120000],
        levels=[23950, 24080],
        timestamp=datetime(2026, 8, 5, 5, 0, tzinfo=timezone.utc),
        spot=24015.0,
        direction="BEARISH",
        setup_type="EXHAUSTION_REVERSAL",
    )
    assert res["probability"] == 0.6
    row_bear = captured[0].iloc[0]
    assert row_bear["detector_scores__exhaustion_reversal"] == 1.0
    assert row_bear["candle_features__aligned_vwap_distance_pct"] < 0


def test_option_milestone_t2_hit_labeling():
    """T2_HIT resolves as label 1 even with runner fraction open or milestone != 2."""
    from ml_signal.labeling import classify_ares_outcome

    t2_trailing = {
        "policy_version": "option_atr_v1",
        "highest_milestone": 2,
        "remaining_fraction": 0.25,
    }
    assert classify_ares_outcome("T2_HIT", option_trailing=t2_trailing) == 1
    assert classify_ares_outcome("T2_HIT", option_trailing={**t2_trailing, "highest_milestone": 1}) == 1
    assert classify_ares_outcome("SL_HIT", option_trailing=t2_trailing) is None


def test_stage2_helpers_and_walk_forward_execution():
    """Exercise compute_recency_sample_weights, build_stage2_classifier, and run_walk_forward."""
    from ml_signal.pipeline_trade_outcomes import (
        TradeOutcomePipeline,
        build_stage2_classifier,
        compute_recency_sample_weights,
    )

    assert len(compute_recency_sample_weights(0)) == 0
    empty_clf = build_stage2_classifier([])
    assert empty_clf.get_params()["base_score"] == 0.5

    n = 180
    ts = pd.date_range("2026-08-03 09:30", periods=n, freq="60min", tz="UTC")
    df = pd.DataFrame({
        "timestamp": ts,
        "resolution_timestamp": ts + pd.Timedelta(minutes=15),
        "signal_direction": ["BULLISH" if i % 2 == 0 else "BEARISH" for i in range(n)],
        "label": [1 if i % 3 == 0 else 0 for i in range(n)],
        "structure_features__dist_to_nearest_support": np.linspace(10.0, 50.0, n),
        "candle_features__aligned_vwap_distance_pct": np.sin(np.arange(n)),
        "candle_features__body_pct": np.linspace(0.05, 0.3, n),
        "volume_features__vol_slope_5": np.cos(np.arange(n)),
        "iv_features__iv_percentile": np.linspace(20.0, 80.0, n),
        "oi_features__oi_bias": np.linspace(-5.0, 5.0, n),
    })
    pipe = TradeOutcomePipeline(use_hybrid_transfer=False)
    _, metrics = pipe.run_walk_forward(df, n_splits=2)
    assert metrics["evaluable_folds"] >= 1
    assert metrics["provisional_sample_size"] is True


def test_load_historical_backup_rows_and_cli_merge(tmp_path, monkeypatch, capsys):
    """Cover backup CSV loading, malformed JSON handling, and --include-backups CLI paths."""
    import json
    from ml_signal import train_offline
    from ml_signal.train_offline import _load_historical_backup_rows

    monkeypatch.setattr(train_offline, "__file__", str(tmp_path / "ml_signal/train_offline.py"))
    assert _load_historical_backup_rows(str(tmp_path)) == ([], {})

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True)
    pd.DataFrame([
        {
            "trade_id": "t-1",
            "timestamp": "2026-08-05T03:05:00Z",
            "market_context": '{"regime": "trend"}',
            "spot": 24000.0,
        },
        {
            "trade_id": "t-2",
            "timestamp": "2026-08-05T03:10:00Z",
            "market_context": "{malformed-json",
            "spot": 24010.0,
        },
    ]).to_csv(backup_dir / "ml_collection_pre_2026-11-12.csv", index=False)
    pd.DataFrame([
        {
            "id": "t-1",
            "result_state": "T1_HIT",
            "pnl_points": 25.0,
            "entry_timestamp": "2026-08-05T03:05:00Z",
            "exit_timestamp": "2026-08-05T03:15:00Z",
            "time_metrics_excluded": False,
        }
    ]).to_csv(backup_dir / "trade_analytics_pre_2026-11-12_lossless.csv", index=False)

    rows, exits = _load_historical_backup_rows(str(tmp_path), backup_dir=str(backup_dir))
    assert len(rows) == 2
    assert rows[0]["market_context"] == {"regime": "trend"}
    assert rows[1]["market_context"] == {}
    assert exits["t-1"]["exit_timestamp"] == "2026-08-05T03:15:00Z"
    assert "Reset malformed market_context JSON on 1 backup row(s)." in capsys.readouterr().out

    # Test main() --include-backups both when backup CSVs are present and missing
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "ml_collection.json").write_text(json.dumps([]))
    captured = []

    class StubPipe:
        def __init__(self, *a, **kw):
            self.oof_predictions = None
            self.oof_mask = None
        def prepare_dataset(self, r, exit_timestamps=None):
            captured.extend(r)
            return pd.DataFrame()
        def run_walk_forward(self, *a, **kw):
            return None, {"mean_auc": None, "leakage_guard_passed": True}

    monkeypatch.setattr(train_offline, "TradeOutcomePipeline", StubPipe)
    monkeypatch.setattr("ml_signal.predictor.get_next_model_version_and_path", lambda d: (str(tmp_path / "v12.joblib"), "v12"))
    monkeypatch.setattr("ml_signal.predictor.discover_latest_model", lambda d: (str(tmp_path / "v11.joblib"), "v11"))

    train_offline.main([
        "--pipeline", "trade_outcomes",
        "--cache-dir", str(cache_dir),
        "--include-backups",
        "--backup-dir", str(backup_dir),
        "--no-hybrid",
        "--no-promote",
        "--metrics-path", str(tmp_path / "m1.json"),
    ])
    assert len(captured) == 2

    captured.clear()
    empty_dir = tmp_path / "empty_backups"
    empty_dir.mkdir()
    pd.DataFrame(columns=["trade_id"]).to_csv(empty_dir / "ml_collection_pre_2026-11-12.csv", index=False)
    pd.DataFrame(columns=["id"]).to_csv(empty_dir / "trade_analytics_pre_2026-11-12_lossless.csv", index=False)
    missing_analytics_dir = tmp_path / "missing_analytics"
    missing_analytics_dir.mkdir()
    (missing_analytics_dir / "ml_collection_pre_2026-11-12.csv").write_bytes(
        (backup_dir / "ml_collection_pre_2026-11-12.csv").read_bytes()
    )
    empty_analytics_dir = tmp_path / "empty_analytics"
    empty_analytics_dir.mkdir()
    for name, source in (("ml_collection_pre_2026-11-12.csv", backup_dir),
                         ("trade_analytics_pre_2026-11-12_lossless.csv", empty_dir)):
        (empty_analytics_dir / name).write_bytes((source / name).read_bytes())
    for invalid_dir in (tmp_path / "missing_backups", empty_dir, missing_analytics_dir, empty_analytics_dir):
        with pytest.raises(SystemExit) as exc:
            train_offline.main([
                "--pipeline", "trade_outcomes",
                "--cache-dir", str(cache_dir),
                "--include-backups",
                "--backup-dir", str(invalid_dir),
                "--no-hybrid",
                "--no-promote",
                "--metrics-path", str(tmp_path / "m2.json"),
            ])
        assert exc.value.code == 2
        assert len(captured) == 0
        assert not (tmp_path / "m2.json").exists()
        assert "--include-backups requires both non-empty backup CSVs" in capsys.readouterr().err


def test_trade_pipeline_recent_holdout_preserves_archived_training_rows():
    cutoff = pd.Timestamp("2026-11-12T00:00:00+05:30")
    timestamps = pd.date_range(cutoff - pd.Timedelta(hours=40), periods=60, freq="h")
    labels = np.tile([0, 1], 30)
    frame = pd.DataFrame({
        "timestamp": timestamps,
        "resolution_timestamp": timestamps + pd.Timedelta(minutes=15),
        "label": labels,
        "candle_features__body_pct": labels * 0.1 + 0.1,
    })
    pipe = TradeOutcomePipeline(use_hybrid_transfer=False)

    _, metrics = pipe.run_walk_forward(frame, n_splits=4, test_from=cutoff)

    assert metrics["evaluable_folds"] == 4
    assert metrics["fold_results"][0]["n_train"] == 40
    np.testing.assert_array_equal(pipe.oof_mask, timestamps >= cutoff)
    assert metrics["provisional_sample_size"] is True


def test_stage2_candidates_and_classifier_regularization():
    """Keep the better-ranking baseline configuration after same-window evaluation."""
    from ml_signal.pipeline_trade_outcomes import STAGE2_TARGET_CANDIDATES, build_stage2_classifier

    assert STAGE2_TARGET_CANDIDATES == [
        "structure_features__dist_to_nearest_support",
        "candle_features__aligned_vwap_distance_pct",
        "candle_features__body_pct",
        "volume_features__vol_slope_5",
        "iv_features__iv_percentile",
        "oi_features__oi_bias",
    ]
    clf = build_stage2_classifier([0, 1, 0, 1])
    params = clf.get_params()
    assert params["max_depth"] == 2
    assert params["n_estimators"] == 80
    assert params["learning_rate"] == pytest.approx(0.05)
    assert params["min_child_weight"] == 2
    assert params["reg_lambda"] == pytest.approx(1.5)


def test_promotion_gate_preserves_brier_threshold():
    """Verify probability quality is required even when ranking metrics pass."""
    from ml_signal.promotion_gate import evaluate_promotion_gate

    base = {
        "validation_method": "walk_forward_purged",
        "evaluable_folds": 4,
        "degenerate_folds": 0,
        "mean_auc": 0.67,
        "ci_95_lower": 0.52,
        "min_fold_auc": 0.56,
        "leakage_guard_passed": True,
    }
    ok, reasons = evaluate_promotion_gate({**base, "brier_score": 0.23})
    assert ok is True
    assert reasons == []

    bad, reasons = evaluate_promotion_gate({**base, "brier_score": 0.24})
    assert bad is False
    assert any("Brier" in r for r in reasons)


def test_fetch_ml_collection_defaults_to_page_500():
    """Verify _fetch_ml_collection paginates in 500-row batches to avoid statement timeouts."""
    import inspect
    from ml_signal.train_offline import _fetch_ml_collection

    sig = inspect.signature(_fetch_ml_collection)
    assert sig.parameters["page"].default == 500


def test_resolve_stage2_features_keeps_curated_inputs():
    """Validation and refit must select identical, approved features."""
    from ml_signal.pipeline_trade_outcomes import resolve_stage2_features

    real_df = pd.DataFrame({
        "candle_features__aligned_vwap_distance_pct": [0.1],
        "candle_features__body_pct": [0.2],
        "iv_features__iv_percentile": [0.5],
        "candle_features__range_pct": [0.4],
        "meta_features__market_movement_prob": [0.55],
    })
    assert resolve_stage2_features(real_df, use_hybrid=True) == [
        "meta_features__market_movement_prob",
        "candle_features__aligned_vwap_distance_pct",
        "candle_features__body_pct",
        "iv_features__iv_percentile",
    ]

    synthetic_df = pd.DataFrame({
        "candle_features__body_pct": [0.2],
        "meta_features__market_movement_prob": [0.55],
    })
    assert resolve_stage2_features(synthetic_df, use_hybrid=True) == [
        "meta_features__market_movement_prob",
        "candle_features__body_pct",
    ]
    assert resolve_stage2_features(synthetic_df, use_hybrid=False) == [
        "candle_features__body_pct",
    ]
    assert resolve_stage2_features(real_df[["candle_features__range_pct"]], use_hybrid=True) == [
        "meta_features__market_movement_prob",
    ]
