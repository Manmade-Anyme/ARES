# Directive: TASK-20270101 — Strict 10m Cooldown (`clear_cooldown()` Removal) & Thin-Liquidity Gate (`rv10` + `rv30m`)

**Status:** Implemented — Pending Human Review & Merge to `staging` (PR #281)  
**Mode:** Design-First Mode (`.agents/AGENTS.md`)  
**Branch:** `feature/TASK-20270101-cooldown-and-thin-liquidity-gate` (base: `origin/staging`, PR #281)  
**ADR:** [`directives/adr/TASK-20270101_thin-liquidity-gate-and-strict-cooldown.md`](adr/TASK-20270101_thin-liquidity-gate-and-strict-cooldown.md)  
**Workflow Owners:** PM Agent → Architect → Code Generator → Documentation Agent → QA / PR Reviewer

---

## 1. Problem Statement

Audit of live self-hosted production (`supabase-db`) plus historical archive (`reports/backups/2026-11-12/`) exposed two structural leaks:

1. **Unconditional Stop-Out Cooldown Wipe (`clear_cooldown()`):**
   - `AresEngine.clear_cooldown()` (`engine.py`) was introduced in `TASK-171` (`a7f9c39`) to clear `self.last_signal_time = None` on any `SL_HIT` across 9 call sites in `main.py`.
   - **Cross-trade reset bug (confirmed live on `2026-12-09`):** `#9620` (`12:05:00` `TREND_CONTINUATION BEARISH`) hit `SL_HIT` at **`12:30:51`** while `#9111` (`12:25:00` `TREND_CONTINUATION BEARISH`) was still open. That older `SL_HIT` cleared the cooldown started at `12:25`, allowing `#4046` (`12:32:00` `OI_WALL_REJECTION BEARISH`) to fire 3 minutes early (`-14.35` spot / `-11.50` opt / `-13.90` opt_ref).
   - **Mid-session restart gap:** Because `self.last_signal_time` lives only in memory today, a mid-session restart resets it to `None` and can break the strict 10-minute spacing unless seeded from persisted signal history at startup.

2. **Dead-Liquidity Holiday / Thin-Tape Sessions (`2027-01-01`):**
   - On `2027-01-01` (New Year's Day), NIFTY averaged `292k/m` in the morning (`213k–280k/m` midday), `0.41x–0.54x` of trailing 10-day same-TOD median. Full day (`8` recorded trades): `3W / 5L`, **`−31.00` spot / `−18.20` opt / `−24.80` opt_ref** (two of the three afternoon BE wins had negative `opt_ref`: `−1.60` and `−1.25`).
   - Absolute 1-minute volume shifts **3×** across months (`2026-08` med `369k`, `2026-11` `1.11M`, `2026-12` `699k`, `2027-01-01` `292k`), so a hardcoded absolute cutoff destroys low-volume months (`< 400k` flags `143` historical entries totaling `+540.4` spot).

---

## 2. Measured Impact (P&L on Historically Flagged Entries)

> **Important interpretation note:** All numbers below report **P&L on historically flagged entries** only — **not** guaranteed counterfactual net P&L. Blocking an entry alters downstream cooldowns, open positions, and detector state, so ARES could emit different signals afterward.

### 2.1 Thin-Liquidity Gate (`rv10 < 0.60x AND rv30m < 0.70x`)

| Data Source & Window | Flagged Entries | Sessions Touched | P&L on Historically Flagged Entries |
| :--- | :--- | :--- | :--- |
| **Dhan 1-minute candle replay vs. `153` recorded production trades (`2026-11-12`–`2027-01-01`)** *(authoritative reference)* | **`14` entries** | **`5` sessions** | **`−82.20` option pts, `−85.00` option-reference pts** |
| Original `ml_collection` audit (`timestamp` poll-time + `candle_features.volume`, live `supabase-db`, `153` trades, `35` days) | `15` entries (`4W / 11L`) | `5` sessions (`2` with zero unflagged entries: `Nov 13`, `Dec 07`) | `−133.69` spot, `−86.45` option pts, `−91.70` option-reference pts |
| Original `ml_collection` audit (last month, `2026-12-01`–`2027-01-01`, `113` trades, `23` days) | `12` entries (`3W / 9L`) | `3` sessions (`1` with zero unflagged entries: `Dec 07`) | `−105.58` spot, `−66.10` option pts, `−62.30` option-reference pts |
| Original `ml_collection` audit + archive (`reports/backups/2026-11-12/`, `552` trades, `105` days) | `16` entries (`4W / 12L`) | `6` sessions | `−143.69` spot *(archive rows lack option PnL)* |

### 2.2 Strict 10m Cooldown (`clear_cooldown()` Removal)

| Data Source & Window | Flagged Entries | Days Touched | P&L on Historically Flagged Entries |
| :--- | :--- | :--- | :--- |
| Live `supabase-db` (`2026-11-12`–`2027-01-01`, `153` trades, `35` days) | `9` entries (`2W / 7L`; all `9/9` post-`SL_HIT`) | `7` sessions | `−79.52` spot, `−39.41` option pts, `−102.20` option-reference pts |
| Modern detectors in archive (`reports/backups/2026-11-12/`, excl. legacy `EXHAUSTION_REVERSAL`) | `5` entries (`1W / 4L`) | — | `+5.5` spot *(includes single `+66.5` outlier on `2026-08-10`)* |

**Statistical caveat:** Sample sizes are small (`n = 9` live `< 10m` trades, Fisher exact one-sided `p = 0.1499`; `n = 14` Dhan-replayed thin-liquidity entries). `0.60x` is placed conservatively inside the `< 0.65x` losing tail in `ml_collection` data. Thresholds remain tunable in `TuningConfig`.

---

## 3. Finalized Decisions

1. **`clear_cooldown()` Policy — Option A + Restart Recovery:**
   - Remove `AresEngine.clear_cooldown()` and all 9 `main.py` call sites.
   - Enforce strict `signal_cooldown_minutes = 10` measured from the emitted signal's completed candle start timestamp in IST.
   - **Mid-session restart persistence:** Seed `AresEngine.last_signal_time` at startup from the latest same-IST-day `ares_signals.timestamp` so a restart preserves any remaining cooldown interval. (Fail open with a warning if Supabase is unreachable.)

2. **Thin-Liquidity Gate — `rv10 < 0.60x AND rv30m < 0.70x` (Common Entry Gate):**
   - **Setup scope (unambiguous):** Enforced on **every candidate signal reaching the common entry gate** (`engine.py` step `6a`, immediately after `iv_option_gate`) across **all setup types** — including `FAILED_BREAKOUT`, `IV_GATED_BREAKOUT`, and `TREND_EXPANSION_*`. *(Two of `2027-01-01`'s five losing entries came from `FAILED_BREAKOUT` `#4148` at `10:14` and `IV_GATED_BREAKOUT` `#2233` at `11:17`.)*
   - **Timestamp basis:** Both live evaluation and startup seeding use the **completed candle's start minute in IST** (never poll time).
   - **Exact volume windows:**
     - `rv10 = mean(positive 1m volume from 09:15 IST through current candle start minute) / median_over_prior_10_trading_days(mean(positive 1m volume from 09:15 IST through same IST minute))`
     - `rv30m = mean(last 30 positive 1m candles through current candle start minute) / median_over_prior_10_trading_days(mean(last 30 positive 1m candles through same IST minute))`
   - **Escape hatch:** If `rv10 < 0.60` but `rv30m >= 0.70`, allow the candidate with `reason_code = "RECENT_VOLUME_RECOVERY"`.
   - **Persistence & legacy rows:** Persist the completed candle's start minute in `candle_features["candle_timestamp"]` inside `ml_signal/collector.py` so startup seeding achieves exact restart parity with live evaluation. Documented fallback for older rows lacking `candle_timestamp` is detailed in the ADR (`floor_to_minute(ml_collection.timestamp_ist) - 1m`, discarded if outside `09:15–15:39 IST`).
   - **Fail-open safety:** Allow with telemetry when `< 15` positive current-session bars (`WARMUP_INSUFFICIENT_BARS`), `< 3` prior baseline days, `< 5` positive bars in the trailing 30m window / insufficient 30m baseline (`BASELINE_UNAVAILABLE`), or startup Supabase load failure. Ignore `volume <= 0` glitch bars.

---

## 4. Scope

### In Scope
- Remove `AresEngine.clear_cooldown()` and all 9 `main.py` call sites; update 8 test files referencing it.
- Seed `AresEngine.last_signal_time` at startup from `ares_signals` (`Storage.fetch_latest_signal_timestamp()`) to preserve remaining cooldown across mid-session restarts.
- Add standalone `thin_liquidity_gate.py` (`ThinLiquidityTracker`, `ThinLiquidityGateResult`).
- Persist `candle_timestamp` (completed candle start minute in IST) in `candle_features` inside `ml_signal/collector.py`.
- Add `thin_liquidity_*` fields to `TuningConfig` in `config_profiles.py` (no env overrides; shared across `EXPIRY_CONFIG` and `NON_EXPIRY_CONFIG`).
- Add `Storage.fetch_recent_volume_history()` in `storage.py` (paginated read of `ml_collection` `timestamp, candle_features`; zero extra Dhan API calls; zero DB schema migration).
- Wire startup seeding in `main.py` and step `6a` enforcement alongside `iv_option_gate` in `engine.py`.
- Support `"REJECTED_BY_THIN_LIQUIDITY"` in `detectors/oi_wall_entry.py` (`OIWallEntryFilter.acknowledge()`).
- Unit tests (`tests/unit/test_thin_liquidity_gate.py`, cooldown regressions) + repo docs (`CHANGELOG.md`, `docs/Ares Build Log.md`, `README.md`, docstrings) on this same PR #281.

### Out of Scope
- **Internal detector logic** of `FAILED_BREAKOUT`, `IV_GATED_BREAKOUT`, and `TREND_EXPANSION_*` is left untouched in this PR (the user will work on those detectors separately). **Clarification:** their emitted candidates *still* pass through the common Thin-Liquidity Gate and strict 10m cooldown at `engine.py` step `6a` like every other setup.
- Session chop gate (`er_s`) and VWAP-cross chop gate (`vwx`).
- Daily loss / trade-count circuit breakers.

---

## 5. Acceptance Criteria

### Thin-Liquidity Gate
- [x] Live evaluation and startup seeding both key bars by the **completed candle's start minute in IST** (`candle_timestamp`), never poll time.
- [x] `ml_signal/collector.py` persists `candle_features["candle_timestamp"]` (string ISO-8601 IST minute start; excluded automatically from numeric ML training features via `ml_signal/dataset.py::_numeric_only()`) and `meta_features["thin_liquidity_gate"]` (including blocked evaluations).
- [x] Pre-rollout rows missing `candle_timestamp` use the documented legacy fallback (`floor_to_minute(ml_collection.timestamp_ist) - 1m`, skipping rows `< 09:15 IST`).
- [x] `rv30m` uses the **last 30 strictly positive (`> 0`) 1-minute candles** up to and including the current completed candle start minute (matching the Dhan replay definition).
- [x] **`2027-01-01` replay acceptance test:** Against the committed `tests/fixtures/task20270101_jan01_volumes.json` fixture (real `ml_collection` `2026-12-17`–`2027-01-01 15:09 IST` volumes, legacy `poll_minute - 1m` candle start), the gate:
  - **Blocks `7` of `8` recorded entries** (`10:13`, `10:14`, `10:45`, `11:17`, `12:25`, `12:58`, `14:39`),
  - **Allows `13:37` (`#3335`)** via `RECENT_VOLUME_RECOVERY` when trailing 30-positive-candle volume recovers to **`84.7%`** (`~85% >= 0.70x`),
  - **Blocks `14:39` (`#4814`)** when trailing 30-positive-candle volume falls back to **`47.8%`** (`~48% < 0.70x`).
- [x] Gate applies to every candidate reaching `engine.py` step `6a` (including `FAILED_BREAKOUT`, `IV_GATED_BREAKOUT`, `TREND_EXPANSION_*`), acknowledges OI-wall rejection as `"REJECTED_BY_THIN_LIQUIDITY"`, and releases detector quota cleanly on block.
- [x] Fail-open unit tests cover `< 15` session bars, `< 3` prior days, `< 5` trailing positive bars / missing 30m baseline, zero-volume glitch filtering, mid-session restart seeding parity, day rollover, and Supabase error fallback.

### Strict 10m Cooldown
- [x] `AresEngine.clear_cooldown()` and all 9 `main.py` call sites are removed.
- [x] **`2026-12-09` production incident acceptance test:** With `#9620` emitted at `12:05` and `#9111` emitted at `12:25`, when `#9620` hits `SL_HIT` at `12:30:51` while `#9111` is still open:
  - The **`12:32`** candidate (`#4046`) **remains blocked** by cooldown,
  - A candidate at **`12:34`** remains blocked,
  - Cooldown **expires at `12:35:00`** (allowing a `12:35` candidate).
- [x] **Mid-session restart acceptance test:** Restarting after emitting `#9111` at `12:25` seeds `engine.last_signal_time = 12:25 IST` from `ares_signals`, so the `12:32` candidate stays blocked and cooldown still expires at `12:35:00`. (If startup lookup fails, log warning and fail open.)

### Quality & Delivery Gates
- [x] `python3 -m pytest tests/ -q` passes, `ruff check` clean on touched files, and `system_one` coverage remains `100%`.
- [x] Independent PR review completed and findings fixed; `CHANGELOG.md`, `docs/Ares Build Log.md`, `README.md`, and docstrings updated on this same PR #281.
