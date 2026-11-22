import os
import re
from pathlib import Path
from typing import Optional, Dict, List, Any, Tuple

import joblib
import pandas as pd

from .config import MLConfig, DEFAULT_CONFIG
from .features import build_feature_vector
from .calibrator import ProbabilityCalibrator
from .calibration_policy import ConfidenceCalibrationPolicy


def discover_latest_model(models_dir: Optional[str | Path] = None) -> Tuple[str, str]:
    """Finds the highest numbered version model file in models_dir (e.g. 'v1.joblib', 'v2.joblib').

    Returns (model_path, version_string), e.g. ('ml_signal/models/v1.joblib', 'v1').
    Falls back to ('ml_signal/models/v1.joblib', 'v1') if no model files exist.
    """
    if models_dir is None:
        target_dir = Path(__file__).parent / "models"
    else:
        target_dir = Path(models_dir)

    if not target_dir.exists():
        return str(target_dir / "v1.joblib"), "v1"

    pattern = re.compile(r"^v(\d+)\.joblib$")
    highest_ver = 0
    highest_file = None

    for file in target_dir.iterdir():
        if file.is_file():
            match = pattern.match(file.name)
            if match:
                ver = int(match.group(1))
                if ver > highest_ver:
                    highest_ver = ver
                    highest_file = file

    if highest_file is not None:
        return str(highest_file), f"v{highest_ver}"
    return str(target_dir / "v1.joblib"), "v1"


def get_next_model_version_and_path(models_dir: Optional[str | Path] = None) -> Tuple[str, str]:
    """Determines the next version string and save path for a newly trained model.

    E.g., if 'v1.joblib' exists, returns ('ml_signal/models/v2.joblib', 'v2').
    """
    if models_dir is None:
        target_dir = Path(__file__).parent / "models"
    else:
        target_dir = Path(models_dir)

    target_dir.mkdir(parents=True, exist_ok=True)
    pattern = re.compile(r"^v(\d+)\.joblib$")
    highest_ver = 0

    for file in target_dir.iterdir():
        if file.is_file():
            match = pattern.match(file.name)
            if match:
                ver = int(match.group(1))
                if ver > highest_ver:
                    highest_ver = ver

    next_ver = highest_ver + 1
    return str(target_dir / f"v{next_ver}.joblib"), f"v{next_ver}"


from dataclasses import dataclass

@dataclass
class HybridPredictorBundle:
    stage1_model: Any
    stage2_model: Any
    stage1_feature_names: List[str]
    stage2_feature_names: List[str]
    model_version: str
    created_at: str
    metrics_summary: Dict[str, Any]

class SignalPredictor:
    """Scores a fired signal with the offline-trained reliability model.

    Read-only with respect to trading: the probability is attached to the signal
    for display in the Discord alert and gates nothing.
    """

    def __init__(self, config: MLConfig = DEFAULT_CONFIG):
        """Hold config only — no model is read until load_model is called."""
        self.config = config
        self.model = None
        self.feature_names = None
        self.loaded_model_path: Optional[str] = None
        self.loaded_model_version: str = config.active_model_version
        self.calibrator: Optional[ProbabilityCalibrator] = None
        self.calibration_policy = ConfidenceCalibrationPolicy(
            config.calibration_record_path, alpha=config.calibration_alpha,
        )

    @property
    def model_filename(self) -> str:
        """Returns the base filename of the currently loaded model (e.g. 'v1.joblib')."""
        if self.loaded_model_path:
            return os.path.basename(self.loaded_model_path)
        return f"{self.loaded_model_version}.joblib"

    def load_model(self, path: Optional[str] = None) -> None:
        """Load the joblib model and remember the column order it was fit on.

        If path is None, automatically discovers and loads the highest-versioned
        model in the models directory. Raises whatever joblib/xgboost raise;
        main.py treats a failure here as "predictor unavailable" and carries on.
        """
        if path is None:
            model_path, version = discover_latest_model()
            self.loaded_model_version = version
        else:
            model_path = path
            match = re.search(r"v(\d+)\.joblib", os.path.basename(path))
            self.loaded_model_version = f"v{match.group(1)}" if match else self.config.active_model_version

        self.loaded_model_path = model_path
        self.model = joblib.load(model_path)
        calibrator_path = f"{model_path}.calibrator.joblib"
        self.calibrator = joblib.load(calibrator_path) if os.path.isfile(calibrator_path) else None
        self.calibration_policy = ConfidenceCalibrationPolicy(
            self.config.calibration_record_path, alpha=self.config.calibration_alpha,
        )

        if isinstance(self.model, HybridPredictorBundle):
            self.feature_names = None # Handled inside predict_from_raw
        elif hasattr(self.model, "feature_names_in_"):
            self.feature_names = list(self.model.feature_names_in_)
        elif hasattr(self.model, "estimator") and hasattr(self.model.estimator, "feature_names_in_"):
            self.feature_names = list(self.model.estimator.feature_names_in_)
        else:
            self.feature_names = None

    def predict_proba(self, features: Dict[str, float]) -> float:
        """Probability of the positive class for one feature dict.
        For legacy standalone models.
        """
        if self.model is None:
            raise RuntimeError("Model not loaded. Call load_model() first.")
            
        if isinstance(self.model, HybridPredictorBundle):
            raise RuntimeError("predict_proba cannot be called directly on HybridPredictorBundle. Use predict_from_raw.")

        df = pd.DataFrame([features])

        if self.feature_names is not None:
            for col in self.feature_names:
                if col not in df.columns:
                    df[col] = None
            df = df[self.feature_names]

        df = df.astype("float64")

        proba = float(self.model.predict_proba(df)[0, 1])
        return float(proba)

    def classify_confidence(self, proba: float) -> str:
        """Bucket a probability into HIGH / MEDIUM / LOW on the configured thresholds."""
        if proba >= self.config.high_threshold:
            return "HIGH"
        elif proba >= self.config.medium_threshold:
            return "MEDIUM"
        else:
            return "LOW"

    def predict_from_raw(
        self,
        candle: Dict[str, float],
        volume_history: List[int],
        iv_history: Optional[List[float]],
        atm_ce: Optional[Dict[str, Any]],
        atm_pe: Optional[Dict[str, Any]],
        total_ce_oi: Optional[int],
        total_pe_oi: Optional[int],
        all_ce_oi: Optional[List[int]],
        all_pe_oi: Optional[List[int]],
        levels: List[float],
        timestamp,
        spot: float,
        pdh: Optional[float] = None,
        pdl: Optional[float] = None,
        dte: Optional[int] = None,
        is_expiry: bool = False,
        direction: Optional[str] = None,
        setup_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build the feature vector from a raw market snapshot and score it."""
        features = build_feature_vector(
            candle=candle,
            volume_history=volume_history,
            iv_history=iv_history,
            atm_ce=atm_ce,
            atm_pe=atm_pe,
            total_ce_oi=total_ce_oi,
            total_pe_oi=total_pe_oi,
            all_ce_oi=all_ce_oi,
            all_pe_oi=all_pe_oi,
            levels=levels,
            timestamp=timestamp,
            spot=spot,
            pdh=pdh,
            pdl=pdl,
            dte=dte,
            is_expiry=is_expiry,
            config=self.config,
            setup_type=setup_type,
        )

        # Populate direction-aligned features if direction is provided
        if direction is not None:
            is_bull = str(direction).upper() == "BULLISH"
            dist_res = features.get("structure_features__dist_to_nearest_resistance")
            dist_sup = features.get("structure_features__dist_to_nearest_support")
            features["structure_features__dist_to_target_wall"] = dist_res if is_bull else dist_sup
            features["structure_features__dist_to_stop_wall"] = dist_sup if is_bull else dist_res

            net_delta = features.get("greek_features__net_delta")
            if net_delta is not None:
                features["greek_features__aligned_net_delta"] = net_delta if is_bull else -net_delta
            else:
                features["greek_features__aligned_net_delta"] = None

            is_bull_c = features.get("candle_features__is_bullish")
            if is_bull_c is not None:
                features["candle_features__aligns_direction"] = 1.0 if (is_bull == bool(is_bull_c)) else 0.0
            else:
                features["candle_features__aligns_direction"] = None

            vwap_dist = features.get("candle_features__vwap_distance_pct")
            features["candle_features__aligned_vwap_distance_pct"] = (
                (vwap_dist if is_bull else -vwap_dist) if vwap_dist is not None else None
            )

            oi_bias = features.get("oi_features__oi_bias")
            features["oi_features__aligned_oi_bias"] = (
                (-oi_bias if is_bull else oi_bias) if oi_bias is not None else None
            )

        if isinstance(self.model, HybridPredictorBundle):
            # Stage 1
            df1 = pd.DataFrame([features])
            for col in self.model.stage1_feature_names:
                if col not in df1.columns:
                    df1[col] = None
            df1 = df1[self.model.stage1_feature_names].astype("float64")
            p_market = self.model.stage1_model.predict_proba(df1)[:, 1]
            
            features["meta_features__market_movement_prob"] = float(p_market[0])
            
            # Stage 2
            df2 = pd.DataFrame([features])
            for col in self.model.stage2_feature_names:
                if col not in df2.columns:
                    df2[col] = None
            df2 = df2[self.model.stage2_feature_names].astype("float64")
            proba = float(self.model.stage2_model.predict_proba(df2)[:, 1][0])
        else:
            proba = self.predict_proba(features)

        calibrator_applied = bool(
            self.calibrator is not None
            and self.calibrator.is_calibrated
            and self.calibration_policy.is_calibrator_validated(self.loaded_model_version)
        )
        if calibrator_applied:
            proba = float(self.calibrator.transform([proba])[0])
            
        confidence = self.classify_confidence(proba)
        gate_reasons: List[str] = []
        market_context: Dict[str, Any] = {
            "model_version": self.loaded_model_version,
            "calibrator_applied": calibrator_applied,
            "tentative_confidence": confidence,
        }
        if self.config.enable_calibration_policy:  # pragma: no cover
            confidence, gate_reasons = self.calibration_policy.evaluate_signal_tier(
                setup_type="ML_PREDICTION",
                direction="UNKNOWN",
                tentative_tier=confidence,
                heuristic_score=0,
                max_score=0,
                reasons=gate_reasons,
                market_context=market_context,
            )

        return {
            "probability": round(proba, 4),
            "confidence_tier": confidence,
            "reasons": gate_reasons,
            "market_context": market_context,
            "probability_calibrated": calibrator_applied,
            "model_version": self.loaded_model_version or self.config.active_model_version,
            "spot": spot,
            "timestamp": str(timestamp),
            "features": {k: round(v, 4) if isinstance(v, float) else v for k, v in features.items()},
        }
