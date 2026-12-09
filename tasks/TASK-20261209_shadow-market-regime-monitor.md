# TASK-20261209 Implementation Tasks: Decoupled Shadow Market Regime Monitor

**Directive:** [`directives/TASK-20261209_shadow-market-regime-monitor.md`](../directives/TASK-20261209_shadow-market-regime-monitor.md)  
**ADR:** [`directives/adr/TASK-20261209_shadow-market-regime-monitor.md`](../directives/adr/TASK-20261209_shadow-market-regime-monitor.md)  
**Status:** Planned — Awaiting Human Approval of Directive & ADR (No Code Written Yet)

---

## Phase 1: Decoupled Shadow Observation (Current Scope)

### Issue 1 (`T1`): Standalone 5-Minute Regime Package (`market_regime/`) [AFK]
- **Scope:** Create pure, standalone module `market_regime/`:
  - `market_regime/config.py`: `RegimeMonitorConfig` frozen dataclass with validated bounds (`adx_period=14`, `adx_enter=20.0`, `adx_exit=16.0`, `session_er_enter=0.50`, `session_er_exit=0.35`, `session_er_pause_shield=0.60`, `rolling_er_bars=6`, `rolling_er_enter=0.40`, `rolling_er_exit=0.25`, `min_session_range_pts=80.0`, `or_minutes=15`, `enter_confirm_bars=1`, `exit_confirm_bars=3`, `exit_min_dwell_bars=2`, `shadow_only=True`).
  - `market_regime/aggregator.py`: `FiveMinuteCandleAggregator` — deterministically resamples completed 1-minute NIFTY index `OHLCVCandle`s into IST-aligned 5-minute bars (`09:15`, `09:20`, ...), deduplicating by bar start timestamp and resetting daily state cleanly on date rollover while preserving multi-day 5m history for `ADX(14)`.
  - `market_regime/classifier.py`: `MarketRegimeClassifier` & immutable `RegimeAssessment` dataclass — computes Wilder `ADX(14)` on 5m bars, `session_er`, `er_30m`, `session_range_pts`, `outside_pdhl`, `outside_or15`, and runs the asymmetric hysteresis state machine (`FLAT` ↔ `TRENDING`, or `WARMING_UP` if `< 28` 5m bars).
- **Verification Gate:** Unit tests (`tests/unit/test_market_regime_classifier.py`) verifying:
  - 1m-to-5m resampling accuracy, duplicate/out-of-order candle idempotency, and session date boundaries.
  - Wilder `ADX(14)` numerical correctness and cold-start `WARMING_UP` guard.
  - Hysteresis state transitions: `FLAT -> TRENDING` requires all 4 entry gates; `TRENDING -> FLAT` requires 3 consecutive 5m exit bars; `session_er >= 0.60` shields mid-trend pauses; flip-rate parity against `Nov 12–Dec 09` sample fixtures (`Dec 07` stays `FLAT`, `Dec 08 AM` goes `TRENDING` and `PM` goes `FLAT`, `Dec 09` stays `FLAT`).

### Issue 2 (`T2`): Non-Intrusive Startup Warmup & Cycle Feed in `main.py` [AFK]
- **Scope:** Wire `MarketRegimeClassifier` inside `main.py` strictly as a passive observer:
  - At startup (after `fetch_previous_day_context()`), seed `MarketRegimeClassifier` using `PriceFetcher.fetch_spot_range(now - 5 days, now)` in a non-blocking `try/except` wrapper (fallback: warms up from live session bars if unavailable).
  - On each completed 1m candle in the main loop (after `engine.tick()`), feed `regime_monitor.observe(candle, pdh=pdh, pdl=pdl)`.
  - When `signal` is emitted, capture `signal.regime_assessment = regime_monitor.current_assessment().to_dict()` and store under `signal.market_context["regime_assessment"]` (never modifying `execution_eligible`, `confidence`, `stop_loss`, or `reasons` gating).
  - Add `"regime_assessment": Optional[Dict[str, Any]] = None` field to `AresSignal` (`models.py`) defaulting to `None`.
- **Verification Gate:** Integration tests (`tests/unit/test_market_regime_runtime.py`) proving:
  - Identical `AresEngine` signal stream and `SignalDispatcher` / `PositionManager` trade registration with `regime_monitor` active vs. absent, even when `regime == "FLAT"`.
  - Exception inside `regime_monitor.observe()` or `fetch_spot_range()` never blocks signal logging, option sizing, or trade lifecycle.

### Issue 3 (`T3`): Alert Formatting (3rd Observational Indicator) & Persistence [AFK]
- **Scope:** Render `regime_assessment` alongside `ML Prediction` (and Jev follow-up) in:
  - `alerts.py`: `_send_discord_signal_raw()` field (`🧭 Regime Monitor` — e.g. `**FLAT** (Shadow — ADX 14.9 | sER 0.13 | ER30 0.11 | Inside PDHL & OR15)`), `format_signal()` text block, and `format_signal_console()` (`main.py`).
  - `telegram_alerts.py`: `format_telegram_signal()` compact HTML line (`🧭 <b>Regime (Shadow):</b> <b>FLAT</b> ...`).
  - `alerts.py`: Startup banner (`_send_startup_discord_raw`) status line `[+] Regime Monitor : SHADOW (5m ADX/ER)`.
  - Verify `storage.py` (`AnalyticsLogger.log_entry`) automatically persists `market_context["regime_assessment"]` into Supabase `trade_analytics` with zero schema changes.
- **Verification Gate:** Alert parity tests in `tests/unit/test_market_regime_alerts.py` verifying Discord embed, Discord text, Telegram HTML (escaping + tag balance), console output, and graceful omission when `regime_assessment is None`.

### Issue 4 (`T4`): Post-Observation Evaluation Scorecard Script [AFK]
- **Scope:** Create read-only `scripts/audit_shadow_regime.py` that reads `trade_analytics` rows containing `market_context.regime_assessment` over any date range and prints:
  - `TRENDING` vs. `FLAT` vs. `WARMING_UP` trade count, `SL_HIT %`, `STOPPED_OUT_AT_BE %`, `T2/ATR %`, net Spot PnL, net Executed Option PnL, net 1-Lot Reference Option PnL.
  - Setup-type breakdown within each regime (`OI_WALL_REJECTION`, `TREND_CONTINUATION`, secondary setups).
- **Verification Gate:** Unit test with fixture `trade_analytics` rows (`tests/unit/test_audit_shadow_regime.py`).

---

## Phase 2: Post-Observation Enforcement & Companion Guardrails (HOLD — Separate Future ADR)

> [!CAUTION]
> **Do NOT implement Phase 2 until Phase 1 shadow logs are reviewed by the human trader after live observation.**

1. **Optional Enforcement Toggle**: Promote `shadow_only=False` (choose Hard-Block vs. Alert-Only `execution_eligible=False` for `FLAT` regime).
2. **SL Cooldown Reset Review (`main.py:1070-1071, 1149-1150`)**: Evaluate removing `engine.clear_cooldown()` on `SL_HIT` (`80%` SL rate on `<= 10m` re-entries).
3. **Secondary Setup Gate (`config_profiles.py`)**: Evaluate gating/disabling setups with `0/10` (`100%` SL) track record during flat/transitional regimes (`FAILED_BREAKOUT`, `EXHAUSTION_REVERSAL`, `IV_GATED_BREAKOUT`, `TREND_EXPANSION_*`).
