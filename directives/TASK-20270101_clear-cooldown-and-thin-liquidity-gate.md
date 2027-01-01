# Directive: TASK-20270101 — Strict 10m Cooldown (`clear_cooldown()` Removal) & Thin-Liquidity Gate (`rv10` + `rv30m`)

**Status:** APPROVED (Human approved 2027-01-01)  
**Mode:** Design-First Mode (`.agents/AGENTS.md`)  
**Branch:** `feature/TASK-20270101-cooldown-and-thin-liquidity-gate` (base: `origin/staging`)  
**ADR:** [`directives/adr/TASK-20270101_thin-liquidity-gate-and-strict-cooldown.md`](adr/TASK-20270101_thin-liquidity-gate-and-strict-cooldown.md)  
**Workflow Owners:** PM Agent → Architect → Code Generator → Documentation Agent → QA / PR Reviewer

---

## 1. Problem Statement

Production audit across `2026-08-03`–`2027-01-01` (`105` trading days, `32,895+` 1m `ml_collection` bars, `552` closed trades: `399` archive + `153` live self-hosted Supabase prod) surfaced two structural loss leaks:

1. **Unconditional Stop-Out Cooldown Wipe (`clear_cooldown()`):**
   - `AresEngine.clear_cooldown()` (`engine.py`) was introduced in `TASK-171` (`a7f9c39`) to clear `self.last_signal_time = None` on any `SL_HIT` across 9 call sites in `main.py`.
   - **Cross-trade reset bug:** It wipes `self.last_signal_time` without checking *which* trade hit `SL_HIT` — confirmed live on `2026-12-09 12:32` (`#4046`, `-14.35` spot / `-11.50` opt), where an older stop-out cleared the cooldown for the newer `12:25` entry.
   - **Live production impact (`153` trades, `35` days):** `9` trades fired `< 10m` after the previous entry (all `9/9` post-`SL_HIT`), going **`2W / 7L` (`22.2%` WR), `-79.52` spot / `-39.41` opt / `-102.20` opt_ref**. Removing `clear_cooldown()` improves live totals to `+251.56` spot (`+46.2%`), `-50.51` opt (`-31.56` max DD), `-173.00` opt_ref, improving `6/7` affected days. *(Raw archive total appeared positive only because `29/34` archive `<10m` pairs were legacy pre-Nov-12 `EXHAUSTION_REVERSAL` spam; modern-detector archive pairs went `1W/4L`.)*

2. **Dead-Liquidity Holiday / Thin-Tape Sessions (`2027-01-01`):**
   - On `2027-01-01` (New Year's Day), NIFTY averaged `292k/m` in the morning (`213k–280k/m` midday), `0.41x–0.54x` of trailing 10-day same-TOD median. Full day (`8` trades): `3W / 5L`, **`-31.00` spot / `-18.20` opt / `-24.80` opt_ref** (2 of 3 afternoon BE wins had negative `opt_ref`: `-1.60`, `-1.25`).
   - Absolute 1m volume shifts **3×** across months (`2026-08` med `369k`, `2026-11` `1.11M`, `2026-12` `699k`, `2027-01-01` `292k`), so hardcoded absolute cutoffs wreck low-volume months (`< 400k` loses `+540.4` spot across `143` trades).

---

## 2. Finalized Decisions (Approved 2027-01-01)

1. **`clear_cooldown()` Policy — Option A:** Remove `AresEngine.clear_cooldown()` and all 9 `main.py` call sites. Enforce strict `signal_cooldown_minutes = 10` from the last emitted signal entry. Trades lasting `>= 10m` before stopping out already clear the timer naturally.
2. **Thin-Liquidity Gate — Combined `rv10 < 0.60x AND rv30m < 0.70x`:**
   - **Rule:** Block **all** setup types (hard block) only when **both**:
     - `rv10 < 0.60` (`session avg non-zero 1m vol` ÷ `trailing 10-day median same-TOD session avg`), **AND**
     - `rv30m < 0.70` (`last 30 non-zero 1m vol avg` ÷ `trailing 10-day median same-TOD 30m avg`).
   - **Escape hatch:** If `rv10 < 0.60` but `rv30m >= 0.70`, allow with `reason_code="RECENT_VOLUME_RECOVERY"` so a waking afternoon session unlocks automatically.
   - **Measured impact (without cooldown fix / combined with cooldown fix):**
     - **Volume gate alone (`Dec 1–Jan 1`, `23d`, `113`t):** blocks `12` (`3W/9L`), `1` day fully halted (`Dec 07`), saves **`+105.58` spot / `+66.10` opt / `+62.30` opt_ref**.
     - **Volume gate alone (all live prod, `35d`, `153`t):** blocks `15` (`4W/11L`), `2` days fully halted (`Nov 13`, `Dec 07`), saves **`+133.69` spot / `+86.45` opt / `+91.70` opt_ref** (opt `-89.93 → -3.48`).
     - **Volume gate alone (all `105d`, `552`t):** blocks `16` (`4W/12L`), saves **`+143.69` spot**.
     - **Combined CD + Volume (`Dec 1–Jan 1`):** blocks `16` (`5W/11L`), `1` day fully halted (`Dec 07`), saves **`+112.48` spot / `+75.05` opt / `+87.25` opt_ref**.
3. **Fail-Open Safety Policy:** Fail open (`allowed=True`) when `< 15` current-session non-zero bars (`WARMUP_INSUFFICIENT_BARS`), `< 3` prior baseline days, missing/insufficient `30m` window or baseline (`BASELINE_UNAVAILABLE`), or Supabase startup load failure. Ignore `volume <= 0` glitch bars. Seed today's completed bars on mid-session restarts from `ml_collection`.
4. **Statistical Caveats Retained:** `n = 9` live `< 10m` trades (`p = 0.1499` Fisher exact one-sided) and `n = 16` blocked volume trades across `105d`; `0.60x` sits conservatively inside the `< 0.65x` losing tail. Both thresholds are tunable in `TuningConfig`.

---

## 3. Scope

### In Scope
- Remove `AresEngine.clear_cooldown()` and all 9 `main.py` call sites; update 7 test files referencing it.
- Add standalone `thin_liquidity_gate.py` (`ThinLiquidityTracker`, `ThinLiquidityGateResult`).
- Add `thin_liquidity_*` fields to `TuningConfig` in `config_profiles.py` (no env overrides; shared across `EXPIRY_CONFIG` and `NON_EXPIRY_CONFIG` since expiry median `541k` ≈ non-expiry `592k`).
- Add `Storage.fetch_recent_volume_history()` in `storage.py` (paginated read of `ml_collection` `timestamp, candle_features`, zero extra Dhan API calls, zero DB migration).
- Wire startup seeding in `main.py` and step `6a` enforcement alongside `iv_option_gate` in `engine.py`.
- Support `"REJECTED_BY_THIN_LIQUIDITY"` in `detectors/oi_wall_entry.py` (`OIWallEntryFilter.acknowledge()`).
- Add unit tests in `tests/unit/test_thin_liquidity_gate.py` and update docs (`CHANGELOG.md`, `docs/Ares Build Log.md`, `README.md`, docstrings) on the same PR.

### Out of Scope
- Non-core strategies (`FAILED_BREAKOUT`, `IV_GATED_BREAKOUT`, `TREND_EXPANSION_*`) — deferred separately by user.
- Session chop gate (`er_s`) and VWAP-cross chop gate (`vwx`) — skipped by user.
- Naive daily loss/trade-count circuit breakers — ruled out by 35-day audit.

---

## 4. Acceptance Criteria
- [ ] Strict `10m` entry cooldown persists across all `SL_HIT` paths (WS ticks, REST, option lifecycle, ATR trailing, completed candles).
- [ ] Thin-liquidity gate blocks iff `rv10 < 0.60` AND `rv30m < 0.70`, allows `RECENT_VOLUME_RECOVERY` when `rv30m >= 0.70`, fails open on missing/insufficient history or warmup, handles mid-session restarts and day rollovers idempotently, and releases OI-wall/detector quotas cleanly on block.
- [ ] Zero extra Dhan API calls and zero Supabase schema migrations.
- [ ] `python3 -m pytest tests/ -q` green, `ruff check` clean on touched files, `system_one` coverage `100%`.
- [ ] Independent PR review completed and findings addressed; single PR targeting `staging` with `CHANGELOG.md`, `docs/Ares Build Log.md`, `README.md`, directive, and ADR.
