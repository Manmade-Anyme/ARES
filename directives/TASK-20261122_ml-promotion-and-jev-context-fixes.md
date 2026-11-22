# TASK-20261122: ML v11 Promotion & Jev (`system_one`) Context Fixes

## Objective
Unblock offline ML model promotion (stalled at `v10` after the 2026-11-12 database reset), eliminate train/live feature and outcome labeling mismatches, and improve Jev (`system_one`) directional/structural grounding.

## Scope & Acceptance Criteria
1. **Option Milestone `T2_HIT` Labeling (`ml_signal/labeling.py`)**: Explicit `result_state == "T2_HIT"` resolves as label `1` under `OPTION_MILESTONE_POLICIES` even if trailing telemetry retains non-zero `remaining_fraction` or incomplete `highest_milestone`.
2. **Train/Live Feature Parity (`ml_signal/features.py`, `predictor.py`, `main.py`, `signal_consumer.py`)**:
   - Accept `setup_type` in `build_feature_vector` / `predict_from_raw` to populate `detector_scores__*`.
   - Compute `candle_features__aligned_vwap_distance_pct` (`+` aligned, `-` against) and `oi_features__aligned_oi_bias` (`-oi_bias` on `BULLISH`, `+oi_bias` on `BEARISH` because `oi_bias = ce_oi_change_pct - pe_oi_change_pct`).
3. **Stage 2 Regularization & Backup Merge (`ml_signal/pipeline_trade_outcomes.py`, `train_offline.py`, `.github/workflows/ml_training.yml`)**:
   - Consolidate Stage 2 feature candidates, recency sample weighting (`decay=0.995`), and regularized `build_stage2_classifier` across CV and final refit.
   - Add `--include-backups` / `--backup-dir` (`ML_BACKUP_DIR`) to merge pre-reset archived CSVs gracefully when present, passing all 5 promotion gates on merged history (`358` trades -> `v11.joblib`).
4. **Jev Context & Question Upgrades (`system_one/__init__.py`, `context.py`, `consumer.py`, `jev.py`)**:
   - Bump `CONTEXT_VERSION = "v1.3"`, `QUESTION_VERSION = "v1.2"`.
   - Add `price_vs_prior_day_range`, improved `runway_assessment`, sign-accurate `directional_alignment`, and disambiguated `feature_definitions`.
   - Gate `_fetch_xgboost_row` behind `JEV_INCLUDE_XGBOOST_COMPARISON=1`.
5. **Testing & Documentation**: 100% branch coverage on modified `system_one/` and new `ml_signal/` code paths, `.env.example` entry, repo docs, and single PR gate.
