# ADR: TASK-20270101 — Thin-Liquidity Gate Alongside IV Gate & Strict 10m Cooldown

**Status:** Accepted — Implemented on PR #281 (Pending Merge to `staging`)  
**Directive:** [`directives/TASK-20270101_clear-cooldown-and-thin-liquidity-gate.md`](../TASK-20270101_clear-cooldown-and-thin-liquidity-gate.md)

---

## 1. Context & Design Goals

- Prevent instant stop-out re-entries (`< 10m`) caused by `AresEngine.clear_cooldown()` unconditionally clearing `self.last_signal_time = None` on any `SL_HIT` (confirmed live on `2026-12-09`: `12:05` trade `#9620` stopped at `12:30:51` while `12:25` trade `#9111` was still open, unlocking `12:32` `#4046`).
- Preserve the strict 10-minute spacing across mid-session restarts as well as live exits.
- Block dead-liquidity sessions (e.g., New Year's Day `2027-01-01`) for **every** candidate reaching the common entry gate (`engine.py` step `6a`), without hardcoding brittle absolute volume cutoffs, without extra Dhan API calls, and without any Supabase schema migration.

## 2. Measured Reference Figures (Historically Flagged Entries Only)

All figures reflect **P&L on historically flagged entries** — not guaranteed counterfactual net P&L, because blocking an entry changes subsequent cooldowns and detector state and ARES could emit different signals afterward.

- **Dhan 1m candle replay vs. `153` recorded production trades:** `14` flagged entries across `5` sessions totaling **`−82.20` option pts** and **`−85.00` option-reference pts**.
- **Original `ml_collection` audit (`ml_collection.timestamp` poll-time + `candle_features.volume`, `153` live prod trades):** `15` flagged entries (`4W / 11L`) across `5` sessions totaling `−133.69` spot, `−86.45` option pts, and `−91.70` option-reference pts (`12` entries / `−105.58` spot / `−66.10` opt / `−62.30` opt_ref in `Dec 1–Jan 1`; `16` entries / `−143.69` spot across `105` days including `reports/backups/2026-11-12/`).
- **Strict 10m cooldown (`ml_collection` / `trade_analytics`, `153` live prod trades):** `9` flagged entries (`2W / 7L`, all post-`SL_HIT`) across `7` sessions totaling `−79.52` spot, `−39.41` option pts, and `−102.20` option-reference pts.

## 3. Decisions

### 3.1 Strict Entry Cooldown + Mid-Session Restart Persistence
- Delete `AresEngine.clear_cooldown()` from `engine.py` and remove all 9 `SL_HIT` call sites (plus the unlock print) in `main.py`.
- `self.last_signal_time` is set exclusively upon signal emission to the emitted signal's completed candle start timestamp in IST, and checked against `settings.signal_cooldown_minutes` (`10`) on every bar:
  - Example (`2026-12-09`): `#9620` (`12:05`) hitting `SL_HIT` at `12:30:51` does not touch `last_signal_time = 12:25` (`#9111`); `12:32` (`#4046`) and `12:34` stay blocked; cooldown expires at **`12:35:00`**.
- **Restart recovery:** Add `Storage.fetch_latest_signal_timestamp(session_date, as_of=..., max_attempts=1, stop_event=...)` (1 indexed read on `ares_signals`: `select("timestamp").gte("timestamp", start_utc)` bounded by `.lte("timestamp", as_of_utc)` when `as_of` falls before next IST midnight, else `.lt("timestamp", end_utc)`, then `.order("timestamp", desc=True).limit(1)`). Filtering `<= as_of` in SQL ensures a future-dated row cannot hide an earlier valid active cooldown (e.g., `12:25` vs `12:31` at a `12:30` restart). In `main.py`, `tick_feed.start()` runs before this lookup inside the owning `try/finally`, using a single interruptible attempt serialized via `Storage._supabase_lock` (`threading.RLock`), to seed `engine.last_signal_time` (normalized to IST minute start, keeping the defensive `<= session_now` check). If the query fails or returns no row, log a warning (on error) and fail open (`last_signal_time = None`).

### 3.2 Canonical Timestamp Basis (`candle_features.candle_timestamp`)
- **Problem:** `main.py` currently writes poll time (`timestamp=now`, typically `M+1:01.5s`) into `ml_collection.timestamp`, and neither `raw_candle` nor `candle_features` stores `candle.timestamp`. Reading `ml_collection.timestamp` alone creates a ~1-minute shift relative to live `candle.timestamp` and cannot guarantee restart parity.
- **Fix:** In `ml_signal/collector.py`, record `candle_features["candle_timestamp"]` using the completed candle's start timestamp normalized to IST ISO-8601 (`minute` precision, e.g., `"2027-01-01T11:58:00+05:30"`).
  - **ML training compatibility:** `ml_signal/dataset.py::_numeric_only()` already strips non-numeric values, so adding a string key to `candle_features` JSONB does **not** alter XGBoost feature vectors and requires **zero DB migration**.
- **Legacy row fallback (pre-rollout rows lacking `candle_features.candle_timestamp`):**
  1. Convert `ml_collection.timestamp` to IST and truncate to the minute (`floor_to_minute`).
  2. Subtract **1 minute** to approximate the completed candle start minute (`poll_minute - 1m`).
  3. Discard any resulting timestamp outside session hours (`< 09:15 IST` or `> 15:39 IST`).
  4. Count legacy-mapped rows at startup for observability; legacy rows naturally exit the 10-trading-day window after 10 sessions.

### 3.3 Standalone `thin_liquidity_gate.py` Module
- `ThinLiquidityTracker` stores per-day `{minute_of_day: volume}` maps keyed strictly by the **completed candle's start minute in IST** (`hour * 60 + minute`), keeping only strictly positive finite volumes (`volume <= 0` glitch bars excluded; duplicate minutes overwrite idempotently).
- `seed_history(rows, current_date=...)` loads up to `baseline_days` (`10`) strictly prior IST dates into `_history` and seeds today's completed bars (`row_date == current_date`) into `_current_bars` for exact mid-session restart parity.
- `observe(timestamp, volume)` automatically promotes completed `_current_bars` into `_history` on date rollover and trims `_history` to `baseline_days`.
- `evaluate(timestamp, config=...)` computes using the exact completed candle start minute `cur_tod`:
  - **Session window (`rv10`):** all positive 1-minute candles in `[09:15, cur_tod]` for today vs. median across up to `10` prior trading days of each day's mean over `[09:15, cur_tod]`.
  - **Recent window (`rv30m`):** **last 30 strictly positive 1-minute candles** through `cur_tod` (exact Dhan replay definition — *not* calendar clock minutes, so zero-volume or missing bars do not shrink the sample below 30 when 30 positive bars exist) vs. median across up to `10` prior trading days of each day's mean of its last 30 strictly positive 1-minute candles through `cur_tod`.
- **Decision matrix (fail-open safety first):**
  - `< min_session_bars` (`15`) → `allowed=True`, `WARMUP_INSUFFICIENT_BARS`
  - `< min_baseline_days` (`3`) or non-positive session baseline median → `allowed=True`, `BASELINE_UNAVAILABLE`
  - `rv10 >= min_session_rel_vol` (`0.60`) → `allowed=True`, `VOLUME_HEALTHY`
  - `rv10 < 0.60` and (`< min_recent_bars` (`5`) or insufficient 30m baseline) → `allowed=True`, `BASELINE_UNAVAILABLE`
  - `rv10 < 0.60` and `rv30m >= min_recent_rel_vol` (`0.70`) → `allowed=True`, `RECENT_VOLUME_RECOVERY`
  - `rv10 < 0.60` and `rv30m < 0.70` → `allowed=False`, `THIN_LIQUIDITY_BLOCKED`

### 3.4 Common Entry Gate Placement & Setup Scope (`engine.py` step `6a`)
- `self.thin_liquidity_tracker.observe(candle.timestamp, candle.volume)` runs once per `OHLCVCandle` inside `tick()` alongside `iv_option_tracker.observe(...)`.
- Gate evaluation runs **immediately after** `evaluate_iv_option_gate()` so `latest_iv_gate_result` telemetry stays intact on every candidate.
- **Applies to ALL setup types** reaching step `6a` (`OI_WALL_REJECTION`, `TREND_CONTINUATION`, `EXHAUSTION_REVERSAL`, `FAILED_BREAKOUT`, `IV_GATED_BREAKOUT`, `TREND_EXPANSION_RECLAIM`, `TREND_EXPANSION_BREAKOUT`). The directive's out-of-scope note applies strictly to leaving the internal strategy logic of `FAILED_BREAKOUT`, `IV_GATED_BREAKOUT`, and `TREND_EXPANSION_*` untouched — **not** exempting them from this common entry gate.
- On block: records `self._latest_thin_liquidity_result` (also persisted via `main.py` into `ml_collection.meta_features["thin_liquidity_gate"]` for blocked-trade auditing), acknowledges OI Wall via `"REJECTED_BY_THIN_LIQUIDITY"` (added alongside `"REJECTED_BY_RR"` and `"REJECTED_BY_IV_GATE"` in `detectors/oi_wall_entry.py`), releases terminal wall + detector quota via `_suppress_signal()`, and suppresses emission.
- On allow: records `self._latest_thin_liquidity_result` (persisted into `meta_features["thin_liquidity_gate"]`), attaches `signal.market_context["thin_liquidity_gate"] = tl_res.to_dict()` (persists automatically in `trade_analytics.market_context` JSONB; zero DB migration), and appends a reason note on `RECENT_VOLUME_RECOVERY`.

### 3.5 Startup Baseline Loader (`storage.py` + `main.py`)
- `Storage.fetch_recent_volume_history(baseline_days=10)` paginates `ml_collection` (`select("id,timestamp,candle_features").order("timestamp", desc=True).order("id", desc=True)`, `.range()` pages of `1000`, `max_rows=15000`, `execute_with_retry`, stopping early on short final page) over `max(25, baseline_days * 2 + 5)` IST calendar days and reverses to chronological order.
- Parses `candle_features` whether `dict` or double-encoded JSON string; extracts `(completed_candle_start_ist, volume, used_legacy_fallback)` using Section 3.2 rules.
- Invoked once at startup as a non-blocking background `asyncio.create_task` in `main.py` (wrapping `asyncio.to_thread` with `stop_event` checked between pages and before retries, serialized on `Storage._supabase_lock` alongside `reports.fetch_closed_trades()`). On shutdown, `volume_seed_stop.set()` runs at the top of `finally:`, trades/quotes/reports drain first, and `volume_seed_task` is cancelled/awaited inside a final `try/finally` so even a `tick_feed.stop()` failure cannot leak it. While loading, the gate fails open; when seeding finishes, `seed_history()` merges missing minutes only so bars already observed live are preserved (including across date rollovers).

## 4. Configuration (`config_profiles.py` — `TuningConfig`)

| Field | Default | Meaning |
| :--- | :--- | :--- |
| `thin_liquidity_gate_enabled` | `True` | Master toggle (shared across `EXPIRY_CONFIG` & `NON_EXPIRY_CONFIG`). |
| `thin_liquidity_baseline_days` | `10` | Prior trading days retained for same-minute median baseline. |
| `thin_liquidity_min_baseline_days` | `3` | Minimum prior days required before blocking (otherwise fail open). |
| `thin_liquidity_min_session_bars` | `15` | Minimum positive current-session bars before evaluating (`>= 09:30 IST`). |
| `thin_liquidity_recent_window_bars` | `30` | Trailing **positive 1-minute candles** window for `rv30m`. |
| `thin_liquidity_min_recent_bars` | `5` | Minimum positive bars required for `rv30m` and each prior-day bucket. |
| `thin_liquidity_min_session_rel_vol` | `0.60` | Minimum `rv10` ratio (below triggers `rv30m` check). |
| `thin_liquidity_min_recent_rel_vol` | `0.70` | Minimum `rv30m` ratio required to override a dead `rv10`. |

## 5. Verification Plan (Targeted Acceptance Tests)
1. **`2027-01-01` Thin-Liquidity Replay:** Real `ml_collection` volume fixture (`tests/fixtures/task20270101_jan01_volumes.json`, `2026-12-17`–`2027-01-01 15:09 IST`, legacy `poll_minute - 1m` candle start): blocks `7/8` entries (`10:13`, `10:14`, `10:45`, `11:17`, `12:25`, `12:58`, `14:39`), allows `13:37` (`#3335`, `rv30m = 84.7% >= 70%`), and blocks `14:39` (`#4814`, `rv30m = 47.8% < 70%`).
2. **`2026-12-09` Cooldown Incident:** Emit `#9620` at `12:05` and `#9111` at `12:25`; trigger `SL_HIT` for `#9620` at `12:30:51` while `#9111` remains open; assert `12:32` (`#4046`) and `12:34` are blocked and `12:35:00` is allowed.
3. **Mid-Session Restart Parity:** Restart seeds both `engine.last_signal_time` (from `ares_signals`, preserving remaining cooldown `12:25 → 12:35`) and `engine.thin_liquidity_tracker` (from `ml_collection` using `candle_features.candle_timestamp`, with legacy fallback tests for pre-rollout rows).
4. **Setup-Scope Coverage:** Verify `FAILED_BREAKOUT`, `IV_GATED_BREAKOUT`, and `TREND_EXPANSION_*` candidates are all blocked at step `6a` when the Thin-Liquidity Gate returns `allowed=False`, without modifying those detectors' modules.

## 6. Consequences & Rollback
- **Positive:** Exact live-vs-restart timestamp parity, strict cooldown across restarts, zero extra Dhan API calls, zero DB migrations, single-line config kill switch (`thin_liquidity_gate_enabled = False`).
- **Tradeoff:** Fast `< 10m` post-SL wins (e.g., `#1875` `+4.0` opt) are skipped; extreme dead-session BE wins with weak option response (e.g., `#3401` `−1.60` opt_ref) are skipped.
- **Rollback:** Set `thin_liquidity_gate_enabled = False` or revert the PR.
