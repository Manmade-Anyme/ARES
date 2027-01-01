# ADR: TASK-20270101 — Thin-Liquidity Gate Alongside IV Gate & Strict 10m Cooldown

**Status:** Accepted (2027-01-01)  
**Directive:** [`directives/TASK-20270101_clear-cooldown-and-thin-liquidity-gate.md`](../TASK-20270101_clear-cooldown-and-thin-liquidity-gate.md)

---

## 1. Context & Design Goals

- Prevent instant whipsaw re-entries (`< 10m`) caused by `AresEngine.clear_cooldown()` unconditionally clearing `self.last_signal_time = None` on any `SL_HIT` (including older trades stopping out after a newer entry).
- Block dead-liquidity sessions (e.g., New Year's Day `2027-01-01`, `0.41x–0.54x` normal volume) without hardcoding brittle absolute volume thresholds (3× monthly scale drift across Aug–Nov 2026), without extra Dhan API calls, and without any Supabase schema migration.

## 2. Decisions

1. **Strict Entry Cooldown (Delete `clear_cooldown()`):**
   - Delete `AresEngine.clear_cooldown()` from `engine.py` and remove all 9 `SL_HIT` call sites (plus the unlock print) in `main.py`.
   - `self.last_signal_time` is now set only upon signal emission and checked against `settings.signal_cooldown_minutes` (`10`) on every bar, matching existing replay/live cooldown semantics.
   - Trades that run `>= 10m` before stopping out are unaffected because the timer has already elapsed.

2. **Standalone `thin_liquidity_gate.py` Module (Mirroring `iv_option_gate.py`):**
   - `ThinLiquidityTracker` stores per-day `{minute_of_day: volume}` maps for strictly positive finite volumes (`<= 0` API glitch rows excluded; duplicate timestamps overwrite idempotently).
   - `seed_history(rows, current_date=...)` loads up to `baseline_days` (`10`) strictly prior IST dates into `_history` and seeds today's completed bars (`row_date == current_date`) into `_current_bars` so mid-session restarts preserve cumulative session average.
   - `observe(timestamp, volume)` automatically promotes `_current_bars` into `_history` on session date rollover and trims `_history` to `baseline_days`, keeping multi-day processes fresh without restarting.
   - `evaluate(timestamp, config=...)` computes:
     - `rv10 = mean(current_session_vols <= tod) / median_over_last_10_days(mean(prior_day_vols <= tod))`
     - `rv30m = mean(current_last_30_vols) / median_over_last_10_days(mean(prior_day_last_30_vols <= tod))`
   - Decision matrix (fail-open safety first):
     - `< min_session_bars` (`15`) → `allowed=True`, `WARMUP_INSUFFICIENT_BARS`
     - `< min_baseline_days` (`3`) or non-positive baseline median → `allowed=True`, `BASELINE_UNAVAILABLE`
     - `rv10 >= min_session_rel_vol` (`0.60`) → `allowed=True`, `VOLUME_HEALTHY`
     - `rv10 < 0.60`, `< min_recent_bars` (`5`) or insufficient 30m baseline → `allowed=True`, `BASELINE_UNAVAILABLE`
     - `rv10 < 0.60` and `rv30m >= min_recent_rel_vol` (`0.70`) → `allowed=True`, `RECENT_VOLUME_RECOVERY`
     - `rv10 < 0.60` and `rv30m < 0.70` → `allowed=False`, `THIN_LIQUIDITY_BLOCKED`

3. **Pipeline Placement (`engine.py` step `6a`):**
   - `self.thin_liquidity_tracker.observe(candle.timestamp, candle.volume)` runs once per `OHLCVCandle` inside `tick()` alongside `iv_option_tracker.observe(...)`.
   - Gate evaluation runs **immediately after** `evaluate_iv_option_gate()` so `latest_iv_gate_result` telemetry stays intact on every candidate.
   - On block: saves `self._latest_thin_liquidity_result`, acknowledges OI Wall via `"REJECTED_BY_THIN_LIQUIDITY"` (added to `detectors/oi_wall_entry.py` alongside `"REJECTED_BY_RR"` and `"REJECTED_BY_IV_GATE"`), releases terminal wall + detector quota via `_release_suppressed_detector_quota()`, and suppresses emission.
   - On allow: attaches `signal.market_context["thin_liquidity_gate"] = tl_res.to_dict()` (persists automatically in `trade_analytics.market_context` JSONB; zero DB migration) and appends a reason note on `RECENT_VOLUME_RECOVERY`.

4. **Startup Loading (`storage.py` + `main.py`):**
   - `Storage.fetch_recent_volume_history(baseline_days=10)` paginates `ml_collection` (`select="timestamp,candle_features"`, `.range()` pages of `1000`, `max_rows=15000`, `execute_with_retry`) over `max(25, baseline_days * 2 + 5)` IST calendar days, parsing `dict` or double-encoded JSON string `candle_features`.
   - Called once at startup via `asyncio.to_thread` in `main.py` after `ml_collector.check_table_exists()`, wrapped in `try/except` so DB blips degrade cleanly to fail-open mode.

## 3. Configuration (`config_profiles.py` — `TuningConfig`)

| Field | Default | Meaning |
| :--- | :--- | :--- |
| `thin_liquidity_gate_enabled` | `True` | Master toggle (shared across `EXPIRY_CONFIG` & `NON_EXPIRY_CONFIG`). |
| `thin_liquidity_baseline_days` | `10` | Prior trading days retained for same-TOD median baseline. |
| `thin_liquidity_min_baseline_days` | `3` | Minimum prior days required before blocking (otherwise fail open). |
| `thin_liquidity_min_session_bars` | `15` | Minimum non-zero current-session bars before evaluating (`>= 09:30 IST`). |
| `thin_liquidity_recent_window_bars` | `30` | Trailing non-zero bars window for `rv30m` wake-up check. |
| `thin_liquidity_min_recent_bars` | `5` | Minimum non-zero bars required for `rv30m` and each prior-day bucket. |
| `thin_liquidity_min_session_rel_vol` | `0.60` | Minimum `rv10` ratio (below triggers `rv30m` check). |
| `thin_liquidity_min_recent_rel_vol` | `0.70` | Minimum `rv30m` ratio required to override a dead `rv10`. |

## 4. Consequences & Rollback

- **Positive:** Zero extra Dhan API calls, zero DB migrations, `O(1)` per-cycle tracking, single-line config kill switch (`thin_liquidity_gate_enabled = False`), deterministic replay and unit testing.
- **Tradeoff:** Fast `< 10m` post-SL wins like `#1875` (`+4.0` opt) are skipped; extreme dead-session BE wins like `#3401` (`-1.60` opt_ref) are skipped.
- **Rollback:** Set `thin_liquidity_gate_enabled = False` or revert the PR.
