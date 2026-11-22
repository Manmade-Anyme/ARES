# TASK-20261122: ML v11 Promotion & Jev (`system_one`) Context Fixes

## Diagnosis Summary
1. **Stalled ML Version (`v10`)**: After the 2026-11-12 Supabase reset, live tables held only 25 resolved trades (`1,124` `ml_collection` rows vs `23,691` pre-reset rows and `399` `trade_analytics` rows archived in `reports/backups/2026-11-12/`). Running `WalkForwardPurgedCV` on only 25 live trades yielded insufficient evaluable folds, blocking promotion.
2. **Stage 2 Calibration & Feature Alignment**: `TradeOutcomePipeline` / `train_offline` lacked direction-aligned VWAP distance (`candle_features__aligned_vwap_distance_pct`) and included noisy/unaligned features (`reg_lambda=5.0, lr=0.03`) that failed `Brier <= 0.23` and `ci_95_lower > 0.50` across walk-forward folds.
3. **Train/Live Feature Parity & Labeling**:
   - `build_feature_vector` / `predict_from_raw` did not accept `setup_type`, causing all `detector_scores__*` columns to be absent (`NaN`) in 27/27 live `ml_predictions` rows, and did not compute `candle_features__aligned_vwap_distance_pct` or `oi_features__aligned_oi_bias`.
   - `classify_ares_outcome` returned `None` for explicit `T2_HIT` exits if `option_trailing.remaining_fraction != 0`.
4. **Jev (`system_one`) Context & Anchoring**:
   - `consumer.py` injected `v10` `xgboost_comparison` into every Jev call unconditionally.
   - `context.py` lacked explicit `price_vs_prior_day_range` (`above_pdh` / `below_pdl` / `inside_prior_day_range`), lacked `directional_alignment` labels for `BEARISH` vs `BULLISH` sign interpretation, and risked confusion between `candle.body_pct` (% of price) and `wick_profile.body_pct` (fraction of candle range).

## Implemented Fixes
- **`ml_signal/labeling.py`**: Resolve `result_state == "T2_HIT"` as `1` under `OPTION_MILESTONE_POLICIES` while keeping open-runner guards for `SL_HIT` / other exits intact.
- **`ml_signal/features.py`, `predictor.py`, `main.py`, `signal_consumer.py`**: Thread `setup_type` through live inference to populate `detector_scores__*` and compute `candle_features__aligned_vwap_distance_pct` and `oi_features__aligned_oi_bias` (`-oi_bias` on `BULLISH`, `+oi_bias` on `BEARISH`) consistently with `TradeOutcomePipeline`.
- **`ml_signal/pipeline_trade_outcomes.py`, `train_offline.py`, `.github/workflows/ml_training.yml`**:
  - Added shared `STAGE2_TARGET_CANDIDATES`, exponential recency weighting (`decay=0.995`), and `build_stage2_classifier(...)` (`n_estimators=80, learning_rate=0.05, max_depth=2, min_child_weight=2, reg_lambda=1.5, reg_alpha=0.0, colsample_bytree=0.8, subsample=0.8`).
  - Added `--include-backups` and `--backup-dir` (`ML_BACKUP_DIR`, defaulting to `reports/backups/2026-11-12`) to merge pre-reset CSV archives gracefully when present, logging warnings if malformed `market_context` JSON is reset.
  - Promoted `ml_signal/models/v11.joblib` (`AUC=0.6600`, `min_fold_auc=0.5436`, `ci_95_lower=0.5201`, `brier_score=0.2283`, `evaluable_folds=4`, `degenerate_folds=0`, `leakage_guard_passed=True`, SHAP computed).
- **`system_one/` (`__init__.py`, `context.py`, `consumer.py`, `jev.py`)**:
  - Bumped `CONTEXT_VERSION = "v1.3"` and `QUESTION_VERSION = "v1.2"`.
  - Added `price_vs_prior_day_range`, improved `runway_assessment`, sign-accurate `directional_alignment`, and clarified `feature_definitions`.
  - Gated `_fetch_xgboost_row` behind `JEV_INCLUDE_XGBOOST_COMPARISON=1` (documented in `.env.example`).
  - Refined `build_questions()` instructions for intraday NIFTY mean-reversion and directional alignment.
