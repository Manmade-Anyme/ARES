"""Public behavior tests for ADR-157 calibration metrics."""

import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from scipy.stats import fisher_exact

from ml_signal.calibration import (
    compute_brier_decomposition,
    compute_calibration_curve,
    test_tier_significance as compute_tier_significance,
)
from ml_signal.calibrator import ProbabilityCalibrator
from ml_signal.calibration_policy import ConfidenceCalibrationPolicy
from ml_signal.dataset import feature_columns, flatten_features
from ml_signal.config import MLConfig
from ml_signal.train_offline import _write_walk_forward_calibration_artifacts
from ml_signal.predictor import SignalPredictor


def test_brier_decomposition_preserves_murphy_identity():
    y_true = np.array([0, 0, 1, 1])
    y_prob = np.array([0.1, 0.1, 0.9, 0.9])

    result = compute_brier_decomposition(y_true, y_prob, n_bins=2)

    assert result.brier_score == pytest.approx(0.01)
    assert result.reliability == pytest.approx(0.01)
    assert result.resolution == pytest.approx(0.25)
    assert result.uncertainty == pytest.approx(0.25)
    assert result.base_rate == pytest.approx(0.5)
    assert result.brier_score == pytest.approx(
        result.reliability - result.resolution + result.uncertainty
    )


def test_brier_decomposition_includes_within_bin_covariance():
    result = compute_brier_decomposition([0, 1], [0.1, 0.9], n_bins=1)

    assert result.within_bin_variance == pytest.approx(0.16)
    assert result.within_bin_covariance == pytest.approx(0.2)
    assert result.brier_score == pytest.approx(0.01)
    assert result.brier_score == pytest.approx(
        result.reliability - result.resolution + result.uncertainty
    )


def test_calibration_curve_ece_mce_and_coordinates():
    y_true = np.array([0, 0, 1, 1])
    y_prob = np.array([0.1, 0.2, 0.8, 0.9])

    result = compute_calibration_curve(y_true, y_prob, n_bins=2)

    # Coordinates use mean forecast confidence among observations in each bin.
    assert result.bin_centers == pytest.approx([0.15, 0.85])
    assert result.bin_accuracies == pytest.approx([0.0, 1.0])
    assert result.bin_confidences == pytest.approx([0.15, 0.85])
    assert result.bin_counts == [2, 2]
    assert result.ece == pytest.approx(0.15)
    assert result.mce == pytest.approx(0.15)


def _audit_frame():
    """Reproduce the requested 233-trade audit aggregates deterministically."""
    high_count, medium_count = 38, 195
    rows = []

    # Preserve the audited win totals while spreading PnL around each group's
    # audited expectancy; this avoids inventing a rank-perfect PnL distribution.
    for tier, count, wins, pnl_total in (
        ("HIGH", high_count, 12, 50.0),
        ("MEDIUM", medium_count, 63, 220.85),
    ):
        mean_pnl = pnl_total / count
        offsets = np.resize(np.array([-4.0, -2.0, 0.0, 2.0, 4.0]), count)
        offsets -= offsets.mean()
        pnls = mean_pnl + offsets
        pnls[-1] += pnl_total - pnls.sum()
        for i in range(count):
            rows.append({
                "tier": tier,
                "won": int(i < wins),
                "pnl": float(pnls[i]),
            })
    return pd.DataFrame(rows)


def test_tier_significance_reports_233_trade_audit_without_superiority():
    result = compute_tier_significance(
        _audit_frame(),
        tier_col="tier",
        outcome_col="won",
        pnl_col="pnl",
        alpha=0.05,
        min_samples=30,
    )

    assert result.high_count == 38
    assert result.medium_count == 195
    assert result.high_win_rate == pytest.approx(12 / 38)
    assert result.medium_win_rate == pytest.approx(63 / 195)
    assert result.high_expectancy == pytest.approx(50 / 38)
    assert result.medium_expectancy == pytest.approx(220.85 / 195)
    assert result.is_statistically_superior is False
    assert result.verdict == "INVERTED"
    assert result.fisher_p_value == pytest.approx(0.6037, abs=0.0001)
    assert fisher_exact([[12, 26], [63, 132]], alternative="two-sided").pvalue == 1.0
    assert 0 <= result.mann_whitney_p_value <= 1


def test_tier_significance_requires_minimum_samples():
    df = pd.DataFrame({
        "tier": ["HIGH"] * 5 + ["MEDIUM"] * 5,
        "won": [1, 1, 1, 1, 1, 0, 0, 0, 0, 0],
        "pnl": [5.0] * 5 + [-1.0] * 5,
    })

    result = compute_tier_significance(
        df, "tier", "won", "pnl", min_samples=30
    )

    assert result.is_statistically_superior is False
    assert result.verdict == "INSIGNIFICANT"


def test_isotonic_calibrator_is_monotonic_and_only_keeps_brier_improvement():
    y_true = np.array([0, 0, 0, 1, 1, 1])
    y_prob = np.array([0.1, 0.2, 0.4, 0.6, 0.8, 0.9])
    calibrator = ProbabilityCalibrator("isotonic").fit(y_true, y_prob)

    assert calibrator.is_calibrated
    calibrated = calibrator.transform(np.linspace(0, 1, 101))
    assert np.all(np.diff(calibrated) >= -1e-10)
    assert calibrator.brier_after < calibrator.brier_before


def test_platt_calibrator_rejects_inverted_probability_mapping():
    y_true = np.array([0, 0, 0, 1, 1, 1])
    y_prob = np.array([0.9, 0.8, 0.7, 0.3, 0.2, 0.1])
    calibrator = ProbabilityCalibrator("platt")

    with pytest.raises(ValueError, match="not monotonically increasing"):
        calibrator.fit(y_true, y_prob)

    assert calibrator.is_calibrated is False
    assert calibrator.rejection_reason == "non_monotonic_fit"


@pytest.mark.parametrize("cross_validated", [False, True])
def test_failed_refit_discards_previous_calibration(cross_validated):
    labels = np.array([0, 0, 0, 1, 1, 1])
    probabilities = np.array([0.1, 0.2, 0.4, 0.6, 0.8, 0.9])
    calibrator = ProbabilityCalibrator("isotonic").fit(labels, probabilities)
    assert calibrator.is_calibrated

    with pytest.raises(ValueError):
        if cross_validated:
            calibrator.fit_cross_validated(None, np.arange(6).reshape(-1, 1), np.ones(6))
        else:
            calibrator.fit(np.ones(6), probabilities)

    assert calibrator.is_calibrated is False
    assert calibrator.model is None
    assert calibrator.brier_before is None
    assert calibrator.brier_after is None
    np.testing.assert_array_equal(calibrator.transform(probabilities), probabilities)


def test_flattened_outcomes_preserve_signal_tiers_outside_model_features():
    row = {
        "timestamp": "2026-09-01T09:30:00+05:30",
        "raw_candle": {"close": 100.0},
        "signal_setup_type": "FAILED_BREAKOUT",
        "signal_direction": "BULLISH",
        "signal_confidence": "MEDIUM",
        "meta_features": {"signal_tentative_confidence": "HIGH"},
    }
    frame = flatten_features([row])

    assert frame.loc[0, "signal_setup_type"] == "FAILED_BREAKOUT"
    assert frame.loc[0, "signal_direction"] == "BULLISH"
    assert frame.loc[0, "signal_confidence"] == "MEDIUM"
    assert frame.loc[0, "signal_tentative_confidence"] == "HIGH"
    assert not {
        "signal_setup_type", "signal_direction", "signal_confidence",
        "signal_tentative_confidence",
    } & set(feature_columns(frame))


def test_walk_forward_artifacts_write_runtime_record_and_reports(tmp_path):
    n = 80
    labels = np.tile(np.array([0, 1]), n // 2)
    probability = np.linspace(0.05, 0.95, n)
    frame = pd.DataFrame({
        "label": labels,
        "pnl_points": np.where(labels == 1, 2.0, -1.0),
        "signal_confidence": "MEDIUM",
        "signal_tentative_confidence": np.where(np.arange(n) % 2, "HIGH", "MEDIUM"),
        "signal_setup_type": np.where(np.arange(n) % 2, "FAILED_BREAKOUT", "OI_WALL_REJECTION"),
        "signal_direction": np.where(np.arange(n) % 2, "BULLISH", "BEARISH"),
        "iv_features__iv_level": np.linspace(8, 30, n),
        "timestamp": pd.date_range("2026-09-01 09:15", periods=n, freq="min", tz="Asia/Kolkata"),
    })

    calibrator, metrics = _write_walk_forward_calibration_artifacts(
        frame, probability, np.ones(n, dtype=bool), str(tmp_path), "v_test", 0.6, 0.05,
        MLConfig(),
    )

    record_path = tmp_path / "calibration_validation_record.json"
    stratified_path = tmp_path / "confidence_calibration_stratified_report.json"
    assert record_path.exists()
    assert stratified_path.exists()
    record = json.loads(record_path.read_text())
    assert record["model_version"] == "v_test"
    assert "ml_tier_significance" in record
    assert "tier_significance" in record
    assert record["tier_significance"]["high_count"] == 12
    assert record["tier_significance"]["medium_count"] == 12
    assert metrics["calibration_fit_samples"] == 56
    assert metrics["calibration_samples"] == 24
    assert metrics["prediction_distribution"] == {
        "samples": n,
        "min": pytest.approx(0.05),
        "median": pytest.approx(0.5),
        "max": pytest.approx(0.95),
        "high_count": int(np.sum(probability >= 0.7)),
        "medium_count": int(np.sum((probability >= 0.55) & (probability < 0.7))),
        "low_count": int(np.sum(probability < 0.55)),
    }
    assert record["probability_calibrated"] is (calibrator is not None)


def test_walk_forward_rejects_fit_that_worsens_heldout_brier(tmp_path):
    n = 80
    labels = np.tile([0, 1], n // 2)
    probability = np.where(labels == 1, 0.8, 0.2).astype(float)
    labels[56:] = 1 - labels[56:]
    frame = pd.DataFrame({
        "label": labels,
        "pnl_points": np.where(labels == 1, 1.0, -1.0),
        "signal_tentative_confidence": np.where(probability >= 0.7, "HIGH", "MEDIUM"),
        "signal_confidence": "MEDIUM",
        "timestamp": pd.date_range("2026-09-01 09:15", periods=n, freq="min", tz="Asia/Kolkata"),
    })

    calibrator, metrics = _write_walk_forward_calibration_artifacts(
        frame, probability, np.ones(n, dtype=bool), str(tmp_path), "v_rejected",
        0.6, 0.05, MLConfig(),
    )

    record = json.loads((tmp_path / "calibration_validation_record.json").read_text())
    assert calibrator is None
    assert record["probability_calibrated"] is False
    assert metrics["calibration_status"] == "no_heldout_brier_improvement"
    assert metrics["calibration_brier_decomposition"]["brier_score"] == pytest.approx(0.64)


def test_walk_forward_calibration_purges_unresolved_fit_rows(tmp_path, monkeypatch):
    n = 10
    timestamps = pd.date_range("2026-12-01", periods=n, freq="h", tz="UTC")
    labels = np.tile([0, 1], n // 2)
    probabilities = np.linspace(0.1, 0.9, n)
    frame = pd.DataFrame({
        "timestamp": timestamps,
        "resolution_timestamp": timestamps + pd.Timedelta(minutes=30),
        "label": labels,
        "pnl_points": np.where(labels == 1, 2.0, -1.0),
    })
    frame.loc[1, "resolution_timestamp"] = timestamps[7]
    frame.loc[4, "resolution_timestamp"] = timestamps[8]
    frame.loc[5, "resolution_timestamp"] = pd.NaT
    fitted = []
    original_fit = ProbabilityCalibrator.fit

    def capture_fit(self, y_true, y_prob, **kwargs):
        fitted.append((np.asarray(y_true), np.asarray(y_prob)))
        return original_fit(self, y_true, y_prob, **kwargs)

    monkeypatch.setattr(ProbabilityCalibrator, "fit", capture_fit)
    _, metrics = _write_walk_forward_calibration_artifacts(
        frame, probabilities, np.ones(n, dtype=bool), str(tmp_path), "v12", 0.6, 0.05,
        MLConfig(),
    )

    assert metrics["calibration_fit_samples"] == 4
    assert metrics["calibration_samples"] == 3
    assert len(fitted) == 1
    np.testing.assert_array_equal(fitted[0][0], labels[[0, 2, 3, 6]])
    np.testing.assert_array_equal(fitted[0][1], probabilities[[0, 2, 3, 6]])


@pytest.mark.parametrize("promotion_status", ["promoted", "rejected", "research_only"])
def test_training_only_publishes_active_calibration_records_on_promotion(
    tmp_path, monkeypatch, promotion_status,
):
    from ml_signal import train_offline

    report_dir = tmp_path / "reports" / "ml"
    report_dir.mkdir(parents=True)
    models_dir = tmp_path / "ml_signal" / "models"
    models_dir.mkdir(parents=True)
    (models_dir / "v11.joblib").write_bytes(b"active model")
    active_validation = report_dir / "calibration_validation_record.json"
    active_stratified = report_dir / "confidence_calibration_stratified_report.json"
    active_validation.write_text('{"model_version": "v11"}')
    active_stratified.write_text('{"active": true}')
    before = (active_validation.read_bytes(), active_stratified.read_bytes())
    active_detector = report_dir / "detector_confidence_validation.json"
    active_detector.write_text('{}')
    detector_before = active_detector.read_bytes()

    timestamps = pd.date_range("2026-12-01", periods=80, freq="h", tz="UTC")
    outcomes = np.tile([0, 1], 40)
    frame = pd.DataFrame({
        "timestamp": timestamps,
        "resolution_timestamp": timestamps + pd.Timedelta(minutes=30),
        "label": outcomes,
        "pnl_points": np.where(outcomes == 1, 2.0, -1.0),
        "trade_id": [f"trade-{i}" for i in range(80)],
        "snapshot_uuid": [f"snapshot-{i}" for i in range(80)],
        "signal_tentative_confidence": np.where(outcomes == 1, "HIGH", "MEDIUM"),
        "signal_setup_type": "FAILED_BREAKOUT",
        "signal_direction": "BULLISH",
        "candle_features__aligned_vwap_distance_pct": np.linspace(-0.2, 0.2, 80),
    })
    snapshots = [
        {"snapshot_uuid": row.snapshot_uuid,
         "meta_features": {"signal_tentative_confidence": row.signal_tentative_confidence}}
        for row in frame.itertuples()
    ]

    class FakeTradeOutcomePipeline:
        def __init__(self, config, use_hybrid_transfer):
            self.oof_predictions = np.where(outcomes == 1, 0.8, 0.2)
            self.oof_mask = np.ones(len(outcomes), dtype=bool)

        def prepare_dataset(self, rows):
            return frame.copy()

        def run_walk_forward(self, frame, market_snapshots_df, n_splits):
            return None, {
                "validation_method": "walk_forward_purged",
                "mean_auc": 0.45 if promotion_status == "rejected" else 0.8,
                "brier_score": 0.12,
                "evaluable_folds": 5,
                "degenerate_folds": 0,
                "ci_95_lower": 0.65,
                "ci_95_upper": 0.95,
                "min_fold_auc": 0.7,
                "leakage_guard_passed": True,
            }

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(train_offline, "__file__", str(tmp_path / "ml_signal" / "train_offline.py"))
    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setenv("SUPABASE_KEY", "test-key")
    monkeypatch.setattr("supabase.create_client", lambda url, key: object())
    monkeypatch.setattr(train_offline, "_fetch_ml_collection", lambda client: snapshots)
    monkeypatch.setattr(train_offline, "_fetch_trade_exit_timestamps", lambda client: {})
    monkeypatch.setattr(train_offline, "TradeOutcomePipeline", FakeTradeOutcomePipeline)
    monkeypatch.setattr(train_offline, "_save_reliability_plot", lambda *args, **kwargs: None)
    monkeypatch.setattr(train_offline, "_generate_shap_report", lambda *args, **kwargs: {})

    metrics_path = tmp_path / "metrics.json"
    train_offline.main([
        "--pipeline", "trade_outcomes", "--no-hybrid",
        "--no-promote" if promotion_status == "research_only" else "--promote",
        "--metrics-path", str(metrics_path),
    ])

    summary = json.loads(metrics_path.read_text())
    assert summary["training_data"]["trade_samples"] == 80
    assert summary["training_data"]["trade_wins"] == 40
    assert summary["prediction_distribution"]["high_count"] == 40
    candidate_validation = report_dir / "v12_calibration_validation_record.json"
    candidate_stratified = report_dir / "v12_confidence_calibration_stratified_report.json"
    assert json.loads(candidate_validation.read_text())["model_version"] == "v12"
    assert candidate_stratified.is_file()
    if promotion_status == "research_only":
        assert active_detector.read_bytes() == detector_before
        detector_record = report_dir / "v12_detector_confidence_validation.json"
    else:
        detector_record = active_detector
        policy = ConfidenceCalibrationPolicy(str(active_validation))
        assert policy.check_validation_status("FAILED_BREAKOUT", "BULLISH")
    detector_report = json.loads(detector_record.read_text())
    detector_significance = detector_report["overall"]["significance"]
    assert detector_significance["is_statistically_superior"] is True
    assert detector_significance["high_count"] == detector_significance["medium_count"] == 40
    assert detector_report["overall_brier"] is None
    assert summary["detector_validation_record_path"] == f"reports/ml/{detector_record.name}"
    if promotion_status == "promoted":
        assert summary["promoted"] is True
        assert summary["validation_record_path"] == "reports/ml/calibration_validation_record.json"
        assert summary["stratified_report_path"] == "reports/ml/confidence_calibration_stratified_report.json"
        assert (models_dir / "v12.joblib").is_file()
        assert active_validation.read_bytes() == candidate_validation.read_bytes()
        assert active_stratified.read_bytes() == candidate_stratified.read_bytes()
    else:
        assert summary["promoted"] is False
        assert summary["validation_record_path"] == str(candidate_validation)
        assert summary["stratified_report_path"] == str(candidate_stratified)
        assert not (models_dir / "v12.joblib").exists()
        assert (active_validation.read_bytes(), active_stratified.read_bytes()) == before
        if promotion_status == "rejected":
            assert not policy.is_calibrator_validated("v12")


def test_detector_report_only_counts_unique_resolved_trades_with_recorded_tiers(tmp_path):
    from ml_signal.train_offline import _write_detector_validation_artifact

    cutoff = pd.Timestamp("2026-11-12T00:00:00+05:30")
    timestamps = [cutoff - pd.Timedelta(minutes=1)] + [cutoff] * 6
    frame = pd.DataFrame({
        "timestamp": timestamps,
        "resolution_timestamp": [cutoff + pd.Timedelta(hours=1)] * 6 + [cutoff],
        "label": [1, 1, 1, 0, 0, 0, 1],
        "pnl_points": [1, 2, 2, -1, -1, np.inf, 1],
        "trade_id": ["archived", "first", "first", "second", "missing-tier", "infinite-pnl", "unresolved"],
        "snapshot_uuid": [str(i) for i in range(7)],
        # Emitted/fallback tiers must not be used if raw pre-gate evidence is absent.
        "signal_tentative_confidence": "HIGH",
        "signal_setup_type": "FAILED_BREAKOUT",
        "signal_direction": "BULLISH",
    })
    snapshots = [
        {"snapshot_uuid": str(i), "meta_features": json.dumps({"signal_tentative_confidence": tier})}
        for i, tier in enumerate(["HIGH", "HIGH", "HIGH", "MEDIUM", None, "HIGH", "HIGH"])
    ]
    path = tmp_path / "detector_confidence_validation.json"
    _write_detector_validation_artifact(frame, snapshots, path, alpha=0.05)
    report = json.loads(path.read_text())
    assert report["overall"]["sample_size"] == 2
    assert report["overall"]["significance"]["high_count"] == 1
    assert report["overall"]["significance"]["medium_count"] == 1
    assert report["overall"]["significance"]["is_statistically_superior"] is False

    _write_detector_validation_artifact(pd.DataFrame(), [], path, alpha=0.05)
    report = json.loads(path.read_text())
    assert report["overall"]["significance"]["is_statistically_superior"] is False
    assert report["overall"]["sample_size"] == 0


@pytest.mark.parametrize("sidecar_exists,record_approved,expected_probability,expected_tier", [
    (False, True, 0.8, "MEDIUM"),
    (True, False, 0.8, "MEDIUM"),
    (True, True, 0.6, "MEDIUM"),
])
def test_live_calibrator_requires_sidecar_and_heldout_approval(
    tmp_path, monkeypatch, sidecar_exists, record_approved, expected_probability, expected_tier,
):
    validation_path = tmp_path / "validation.json"
    validation_path.write_text(json.dumps({
        "model_version": "v1",
        "probability_calibrated": record_approved,
        "ml_tier_significance": {
            "high_count": 40, "medium_count": 40,
            "is_statistically_superior": True,
            "fisher_p_value": 0.001, "mann_whitney_p_value": 0.001,
            "win_rate_diff": 0.2, "expectancy_diff": 1.0,
        },
    }))
    predictor = SignalPredictor(MLConfig(calibration_record_path=str(validation_path)))
    model_path = tmp_path / "v1.joblib"
    model_path.touch()
    model = SimpleNamespace(predict_proba=lambda _: np.array([[0.2, 0.8]]))
    sidecar = SimpleNamespace(is_calibrated=True, transform=lambda _: np.array([0.6]))
    monkeypatch.setattr("ml_signal.predictor.os.path.isfile", lambda _: sidecar_exists)
    monkeypatch.setattr(
        "ml_signal.predictor.joblib.load",
        lambda path: sidecar if str(path).endswith(".calibrator.joblib") else model,
    )
    monkeypatch.setattr("ml_signal.predictor.build_feature_vector", lambda **_: {"f": 1.0})
    predictor.load_model(str(model_path))

    result = predictor.predict_from_raw(
        candle={}, volume_history=[], iv_history=None, atm_ce=None, atm_pe=None,
        total_ce_oi=None, total_pe_oi=None, all_ce_oi=None, all_pe_oi=None,
        levels=[], timestamp="2026-09-01T09:30:00+05:30", spot=100.0,
    )

    assert result["probability"] == expected_probability
    assert result["confidence_tier"] == expected_tier
    assert result["probability_calibrated"] is (sidecar_exists and record_approved)
    assert result["market_context"]["tentative_confidence"] == (
        "HIGH" if expected_probability >= predictor.config.high_threshold else "MEDIUM"
    )
    assert result["market_context"].get("uncalibrated_high_suppressed", False) is (
        expected_probability >= predictor.config.high_threshold
    )
    if not sidecar_exists:
        assert "runtime calibrator unavailable" in result["reasons"][0]
    elif not record_approved:
        assert "no held-out approval" in result["reasons"][0]


def test_event_signal_persists_ml_suppression_audit_without_replacing_detector_tier():
    from main import _attach_ml_prediction_to_signal

    signal = SimpleNamespace(
        confidence="HIGH",
        reasons=["detector validated"],
        market_context={"tentative_confidence": "HIGH"},
    )
    prediction = {
        "confidence_tier": "MEDIUM",
        "model_version": "v9",
        "reasons": ["[CONFIDENCE GATE] HIGH tier suppressed to MEDIUM: no held-out approval"],
        "market_context": {
            "tentative_confidence": "HIGH",
            "uncalibrated_high_suppressed": True,
            "calibrator_applied": False,
        },
    }

    _attach_ml_prediction_to_signal(signal, prediction)

    assert signal.ml_prediction is prediction
    assert signal.confidence == "HIGH"
    assert signal.market_context["tentative_confidence"] == "HIGH"
    assert signal.market_context["uncalibrated_high_suppressed"] is True
    assert signal.market_context["ml_confidence_gate"] == {
        "tentative_confidence": "HIGH",
        "emitted_confidence": "MEDIUM",
        "model_version": "v9",
        "calibrator_applied": False,
        "uncalibrated_high_suppressed": True,
    }
    assert any("[ML PREDICTION] [CONFIDENCE GATE]" in reason for reason in signal.reasons)


def test_event_signal_keeps_approved_ml_prediction_without_audit_mutation():
    from main import _attach_ml_prediction_to_signal

    signal = SimpleNamespace(
        confidence="MEDIUM", reasons=["detector reason"], market_context={}
    )
    prediction = {"confidence_tier": "HIGH", "market_context": {}, "reasons": []}

    _attach_ml_prediction_to_signal(signal, prediction)

    assert signal.ml_prediction is prediction
    assert signal.reasons == ["detector reason"]
    assert signal.market_context == {}
