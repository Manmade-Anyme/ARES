# Backlog

## High Priority
- **TASK-20261209**: Decoupled Shadow Market Regime Monitor (`FLAT` vs. `TRENDING` 3rd observational alert indicator).
  - [x] Empirical 3-week + 4-week Supabase & market regime audit (`docs/ARES_Market_Regime_Audit_2026-12-09.md`)
  - [x] Create PM directive (`directives/TASK-20261209_shadow-market-regime-monitor.md`) and task breakdown (`tasks/TASK-20261209_shadow-market-regime-monitor.md`)
  - [x] Draft Architect ADR (`directives/adr/TASK-20261209_shadow-market-regime-monitor.md`) and index in `directives/adr/INDEX.md`
  - [ ] Human review & approval of Directive + ADR before Phase 1 implementation
  - [ ] Implement standalone `market_regime/` package (`T1`)
  - [ ] Wire non-blocking shadow observer & startup 5m warmup in `main.py` (`T2`)
  - [ ] Add 3rd Regime field to Discord / Telegram / console signal alerts + `market_context` persistence (`T3`)
  - [ ] Add shadow evaluation scorecard `scripts/audit_shadow_regime.py` & verify full `pytest` + `system_one` coverage (`T4`)
  - [ ] Observe live alerts across trading sessions before deciding Phase 2 trade-blocking rules

- **MANM-258**: Update Jev (`typesafe-sdk`) to latest version (0.7.5).
  - [x] Create intent document / directive for MANM-258 (PM) - directives/TASK-258_update-jev-to-latest-version.md
  - [x] Draft ADR-258 for Jev SDK bump and model compatibility assessment (Architect) - directives/adr/TASK-258_update-jev-to-latest-version.md
  - [x] Upgrade typesafe-sdk in requirements.txt & verify client code (Code Generator)
  - [ ] QA verification and regression suite run (QA)

- **MANM-155**: Refactor ML training: separate self-labeled vs realized outcomes and implement walk-forward validation.
  - [x] Create intent document for MANM-155 (PM) - directives/TASK-155_ml-training-refactor.md
  - [x] Draft ADR-155 for decoupled ML pipelines & walk-forward CV (Architect) - directives/adr/TASK-155_ml-training-refactor.md
  - [ ] Implement decoupled pipelines in ml_signal/train_offline.py (Code Generator)
  - [ ] Implement walk-forward validation and data leakage guards (Code Generator)
  - [ ] Implement production promotion gate (Code Generator)
  - [ ] QA test verification and coverage validation (QA)

- **MANM-154**: Audit and resolve feature-versioning and missing-data inconsistency in `ml_collection`.
  - [x] Create intent document for MANM-154 (PM)
  - [x] Investigate `ml_collection` missing data (Architect)
  - [x] Write ADR on handling schema versioning and missing data (Architect) - Proposed in directives/adr/MANM-154_feature-versioning-missing-data.md
  - [x] Implement `feature_version` metadata and enforce `NULL`/`NaN` in storage (Code Generator)
  - [x] Produce missingness audit report (Code Generator / Architect)
  - [x] Review implementation and ensure tests pass (QA & PR Reviewer)

- **MANM-150**: Fix broken signal-to-trade joins between `ares_signals`, `active_trades`, and analytics.
  - [x] Create ADR (Architect) - Proposed in directives/adr/MANM-150_fix-signal-joins.md
  - [x] Implement data model and insertion path changes (Code Generator)
  - [x] Safe read-only validation query and backfill plan

## Medium / Low Priority
- Monitor live signal accuracy during the next NSE session.
- Observe how the new dynamic confidence levels impact trade suggestion filters.

## Completed
### TASK-153: Implement prediction persistence in ml_predictions table for model auditing
**Priority:** High
**Status:** Completed
**Acceptance Criteria:**
- [x] Prediction persistence happens on every inference event.
- [x] Logging is entirely non-blocking/asynchronous and failure to log never crashes the core trading loop.
- [x] All required fields are correctly populated (timestamp, probability, confidence_tier, model_version, signal_id, trade_id, spot price, source, feature_snapshot).
- [x] Tests prove both persistence success and graceful error handling.
- [x] Documentation is present for data retention.
