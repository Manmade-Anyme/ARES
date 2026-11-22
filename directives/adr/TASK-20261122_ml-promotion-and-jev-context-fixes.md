# ADR TASK-20261122: ML v11 Promotion & Jev Context Decoupling

**Status:** Implemented (PR #180)
**Date:** 2026-11-22

## Context
1. Post-reset live Supabase tables (`25` resolved trades) were too small for `WalkForwardPurgedCV`, while unregularized Stage 2 training failed `brier_score <= 0.23` and `ci_95_lower > 0.50` even with archived pre-reset backups (`358` merged trades).
2. Live ML inference dropped `detector_scores__*` and lacked `candle_features__aligned_vwap_distance_pct`, while `T2_HIT` option-trailing exits with non-zero runner fraction were skipped (`None`).
3. `system_one` unconditionally included `v10` `xgboost_comparison` and lacked explicit `price_vs_prior_day_range` and signed `directional_alignment` fields.

## Decisions
1. **Shared Regularized Stage 2 Estimator & Focused Feature Set**: Consolidated `STAGE2_TARGET_CANDIDATES`, exponential recency weights (`decay=0.995`), and `build_stage2_classifier` (`n_estimators=80, learning_rate=0.05, max_depth=2, min_child_weight=2, reg_lambda=1.5`) in `ml_signal/pipeline_trade_outcomes.py`, reused by `ml_signal/train_offline.py`.
2. **Opt-In Historical Backup Merge (`--include-backups` / `--backup-dir`)**: Kept unit tests and default isolated runs deterministic while enabling full historical + live retraining via `--include-backups` and `--backup-dir` (`ML_BACKUP_DIR`), promoting `v11.joblib`.
3. **Jev (`system_one` `CONTEXT_VERSION = "v1.3"`, `QUESTION_VERSION = "v1.2"`)**: Gated `_fetch_xgboost_row` behind `JEV_INCLUDE_XGBOOST_COMPARISON=1` (preserving worker isolation via env var, documented in `.env.example`), added `price_vs_prior_day_range`, sign-accurate `directional_alignment` (`positive_is_bullish=False` for `oi_bias`), and clarified `feature_definitions`.

## Consequences
- `v11.joblib` passes all 5 promotion gates on merged history (`mean_auc = 0.6600`, `brier_score = 0.2283`, `ci_95_lower = 0.5201`, `evaluable_folds = 4`).
- `system_one` maintains 100% line & branch coverage without `v10` anchoring by default.
