# TASK-20261209: Decoupled Shadow Market Regime Monitor (Flat vs. Trending)

**Date:** 2026-12-09  
**Status:** Proposed — Pending Human Approval (Design-First Documentation Only)  
**Priority:** P1 (Signal Intelligence & Drawdown Diagnostics)  
**Target Branch:** `feature/TASK-20261209-shadow-regime-monitor` → `staging` → `main`  
**Assigned:** PM / Software Architect / Code Generator / QA / PR Reviewer  
**Audit Evidence:** [`docs/ARES_Market_Regime_Audit_2026-12-09.md`](../docs/ARES_Market_Regime_Audit_2026-12-09.md)

---

## 1. Problem Statement

Empirical audit of Supabase (`trade_analytics`, `ares_signals`, `ml_collection`, `ml_predictions`, `llm_predictions`) across **2026-11-12 to 2026-12-09** (`75` live trades) and the **last 3 weeks (`2026-11-18` to `2026-12-09`, `67` live trades)** shows:

1. **System Bleed in Flat / Choppy / Slow-Grind Markets:** Over the last 3 weeks, ARES recorded `42` `SL_HIT`s (`63%`), `21` `STOPPED_OUT_AT_BE`, and only `4` big winners (`ATR_SL_HIT`/`T2_HIT`), losing **`-77.10` spot pts**, **`-107.26` executed option pts**, and **`-239.75` 1-lot option-reference pts**. Flat/chop and slow-grind sessions produced **`0` big winners** across `25` trades (`-99.1` spot / `-94.9` option pts).
2. **Existing Signals Do Not Separate Flat vs. Trending:**
   - Live XGBoost (`ml_predictions`) has zero separation (`SL_HIT` median `0.329` vs. `BigWin` median `0.319`).
   - TypeSafe Jev (`llm_predictions`) evaluates single-bar context without multi-bar path structure (`trending` calls lost `-114.3` option pts).
   - Existing `speed_filter` (`engine.py:424-435`, `< 15 pts` over `15` candles) triggered on only `1/75` trades (`0.1%` of cycles).
   - Raw `iv_level` (`AUC 0.508`) and 1-minute `vol_ratio` (`AUC 0.523`) do not distinguish flat chop from trending days (`2026-11-20` had lowest IV `10.36` and surged `+463` pts; `2026-12-07` had high IV `16.62` and bled `-50.6` option pts inside a 107-pt box).
   - Prior **Kairos** monitor (`Kairos Scoring Architecture.md`) flickered heavily (`7.0–29.2` flips/day) because short 5m/15m thresholds lacked asymmetric hysteresis and dwell confirmation.

Before enforcing any trade-blocking rule, the operator wants to **observe a standalone, zero-interference Regime Monitor in production for several days** alongside existing **ML Prediction** and **Jev** alerts.

---

## 2. Goal

Introduce a **completely decoupled, shadow-only Market Regime Monitor** that classifies live market conditions as **`FLAT`** or **`TRENDING`** (using smoothed 5-minute structural trend metrics computed strictly from DhanAPI data) and displays that regime as a **third observational indicator in ARES signal alerts** alongside XGBoost ML Prediction and Jev — **without modifying detector logic, blocking signals, or controlling trade execution**.

---

## 3. Strict Non-Interference Boundaries (Phase 1 — Shadow Observation)

### In-Scope (Phase 1)
1. **Standalone Package (`market_regime/`)**:
   - Independent module with zero imports from `engine.py`, `detectors/*`, `position_manager.py`, or `execution/*`.
   - Consumes completed 1-minute NIFTY index candles (`PriceFetcher`), resamples them to completed 5-minute OHLC bars, and computes a smoothed hysteresis state (`TRENDING` vs. `FLAT` vs. `WARMING_UP`).
2. **Non-Controlling Alert Annotation (`alerts.py`, `telegram_alerts.py`, `main.py`)**:
   - Attach `signal.regime_assessment` non-blockingly at signal dispatch time (parallel to `signal.ml_prediction`).
   - Display **Regime Monitor** (`TRENDING` / `FLAT` + key metrics: `ADX`, `sER`, `ER30`, `Range`, breakout status, and explicit `"Shadow only — does not block trades"` note) in Discord signal embeds, `format_signal` text, console output, and Telegram signal alerts.
3. **Zero-Migration Audit Persistence (`trade_analytics.market_context`)**:
   - Store the frozen `regime_assessment` snapshot in `signal.market_context["regime_assessment"]` so `AnalyticsLogger.log_entry` persists it alongside trade outcomes (`SL_HIT`, `STOPPED_OUT_AT_BE`, `ATR_SL_HIT`, `T2_HIT`, `option_pnl_points`) for post-observation verification.
4. **Offline Validation Scorecard Script (`scripts/`)**:
   - Read-only script to compare `regime_assessment.regime` (`TRENDING` vs. `FLAT`) against actual trade outcomes after live observation days accumulate.

### Explicitly Out-of-Scope (Deferred Until Post-Observation Approval — Phase 2)
- **Zero Trade Blocking**: `AresEngine.tick()`, `execution_eligible`, `SignalDispatcher.dispatch()`, `PositionManager.add_trade()`, and all detectors must emit and execute **100% of signals identically** whether `regime == "FLAT"` or `regime == "TRENDING"`.
- **No Cooldown / Setup Changes in Phase 1**: Removing `engine.clear_cooldown()` on `SL_HIT` and restricting secondary setup execution (`FAILED_BREAKOUT`, `EXHAUSTION_REVERSAL`, `IV_GATED_BREAKOUT`, `TREND_EXPANSION_*`) remain parked as separate Phase 2 decisions after observation.
- **No Modifications to Jev / `system_one`**: Jev remains independently prompted so operator can compare XGBoost, Jev, and deterministic `market_regime` independently without cross-contamination.
- **No Database Schema Migrations**: No changes to `ares_signals`, `active_trades`, `trade_analytics`, or `ml_collection` DDL in Phase 1.

---

## 4. Acceptance Criteria

1. **Zero Execution Impact**: Running ARES with `market_regime` active emits the exact same signals, SL/T1/T2 levels, `execution_eligible` flags, paper orders, and `trade_analytics` entries as baseline.
2. **Zero Coupling**: `market_regime/` has zero imports from `engine`, `detectors`, `position_manager`, `execution`, or `system_one`; `engine.py` and `detectors/*` contain zero references to `market_regime`.
3. **Fail-Safe Isolation**: Any exception, missing history, or Dhan warmup gap inside `market_regime` degrades gracefully to `"WARMING_UP"` / `"UNAVAILABLE"` and never delays or aborts signal persistence, trade tracking, or alert delivery.
4. **Alert Visibility**: Every Discord, console, and Telegram signal alert displays the third observational line/field (`Regime: TRENDING` or `FLAT` + factor summary) alongside `ML Prediction` (and Jev follow-up).
5. **Anti-Flicker Verification**: Replayed across `Nov 12 – Dec 09` live data, transitions average `<= 2.0/day` (verified `1.74/day` over `19` sessions; `1.67/day` over `15` sessions) with `0` sub-5m jitter flips.
6. **Test Coverage**: Full unit + integration test coverage (`pytest tests/ -q` 100% pass; `system_one` 100% coverage unchanged).
