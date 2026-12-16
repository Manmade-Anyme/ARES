# Directive: TASK-20261216b — Trend Continuation 5-Gate Quality Filter

**Status:** APPROVED (Human approved 2026-12-16)
**Mode:** Design-First Mode (`.agents/AGENTS.md`)
**Base Branch:** `origin/staging` (`feature/TASK-20261216b-continuation-5-gate-filter`)
**Owner:** PM Agent → Architect → Code Generator → QA / PR Reviewer → Doc Sync

---

## 1. Problem Statement

Following PR #245 (`TASK-20261216`, pure 1-minute EMA9/EMA15 `TrendContinuationDetector`), live trading on low-IV / choppy sessions (notably `2026-12-16`) showed excessive signal frequency and weak net capture:
- Across 26 trading days (`2026-11-09` to `2026-12-16`), the baseline detector emitted **168 signals (6.5/day)** with `+462.3` gross / `+126.3` net spot points (after 2-pt brokerage/slippage), and **negative H2 performance (`-90.2` net pts)**.
- Two structural causes were identified:
  1. `continuation_min_score = 2` is vacuous because `ema_aligned` and `regime_confirmed` are unconditionally `True` at `_build_signal()`, leaving `vwap_aligned` and `resume_volume` non-blocking.
  2. The 1m EMA9/15 loop fires repeatedly inside flat/choppy sessions, late-day theta chop, counter-VWAP fades, and multiple retries on the same 1m EMA9/15 leg.

Reverting to the pre-PR #245 VWAP detector (`-122.9` to `-171.4` net spot pts over 25 days; `-49.0` option pts in Supabase) and angle/ADX slope filters (late-entry degradation) were both ruled out in prior evaluation.

---

## 2. Objective & Scope

Reduce trade frequency and restrict `TREND_CONTINUATION` entries to high-probability directional trend regimes by adding **five hard entry gates** while keeping the core 1m EMA9/15 state machine (`regime_candles -> armed -> EMA15 pullback -> 1-bar EMA9 resumption`) intact.

**Out of Scope (deferred to separate ticket):**
- Exit policy changes (`BOOK_FULL_AT_T1_SINGLE_LOT` vs trailing/option BE adjustments).
- Multi-detector portfolio priority changes or IV gate changes.

---

## 3. Functional Requirements (The 5 Gates)

All 5 gates are configurable via `TuningConfig` (`config_profiles.py`) and enforced on `TREND_CONTINUATION` signal emission (while `observe()` / cooldown / preemption still advance EMAs, 5m aggregation, session tracking, and leg state without emitting):

1. **Gate 1 — Session Directional Efficiency (`day_eff >= 0.35`)**
   - Track running intraday `session_open` (first bar's open of the session date), `session_high`, and `session_low` (reset on session date change).
   - Formula: `day_eff = abs(candle.close - session_open) / (session_high - session_low)`.
   - Block if `session_high <= session_low` or `day_eff < continuation_min_session_efficiency` (`0.35`).

2. **Gate 2 — Local 30-Candle Non-Chop Efficiency Ratio (`ER30 >= 0.15`)**
   - Maintain a rolling session buffer of recent 1m closes up to `continuation_chop_er_window` (`30` bars), reset on new session date.
   - Formula: `er = abs(closes[-1] - closes[0]) / sum(abs(closes[k] - closes[k - 1]))`.
   - Block if `sum_abs_moves <= 0` or `er < continuation_min_chop_er` (`0.15`).
   - *Warmup policy (confirm below):* Compute over available session closes once regime bars are met even when `len(closes) < 30` (e.g. `09:30–09:43` morning sessions) vs requiring full 30 bars.

3. **Gate 3 — Hard VWAP Alignment**
   - Require `candle.vwap > 0` and (`candle.close > candle.vwap` for bullish, `candle.close < candle.vwap` for bearish) as a hard gate on signal emission.
   - Transient pullback dips near/past VWAP without an EMA9/15 cross remain allowed (`state` is not aborted mid-pullback).

4. **Gate 4 — 5-Minute EMA9/EMA15 Regime Alignment**
   - Aggregate closed 1-minute candles into IST 5-minute bars (`minute // 5` buckets, closing a bucket on `:04/:09/:14...` or whenever the next bar enters a new 5m bucket; reset on session date change).
   - Compute 5m `EMA9` and `EMA15` on each completed 5m close.
   - Require active 5m alignment in signal direction (`ema9_5m > ema15_5m` for bullish; `ema9_5m < ema15_5m` for bearish). Block when 5m EMAs have not yet diverged (`< 2` completed 5m bars) or point against the trade.
   - *Note:* If `engine` startup backfills/warms intraday bars via `observe()`, 5m EMAs seed naturally across earlier completed 5m bars.

5. **Gate 5 — One Trade per 1m EMA9/15 Leg + IST Cutoff (`14:00` or `14:15`)**
   - **Per-leg limit:** Allow at most **1 emitted `TREND_CONTINUATION` signal** per directional 1m EMA9/15 leg.
     - Bull leg lock resets only when `_ema9 <= _ema15` or session changes.
     - Bear leg lock resets only when `_ema9 >= _ema15` or session changes.
     - Downstream gate rejection in `AresEngine` (`rollback_signal_quota` on R:R or IV gate rejection) releases the leg lock so a blocked candidate does not burn the leg.
   - **Late-session cutoff:** Block new `TREND_CONTINUATION` signals when candle IST time is `>= continuation_latest_entry_ist` (`"14:00"` or `"14:15"`). State machine tracking (`observe`) continues cleanly.

---

## 4. Open Decisions for Human Approval

Before moving to the Architect ADR phase, please confirm:

1. **Late-Session IST Cutoff (`continuation_latest_entry_ist`):**
   - **Option A (`"14:00"`):** Stricter cutoff; across 30 Supabase live trades allowed `8` (`+72.9` spot / `+17.9` option) and blocked `22` (blocks `2026-12-16 14:09` winner as afternoon chop risk).
   - **Option B (`"14:15"`):** Matches headline 26d replay (`45` trades, `76%` WR, `+460.0` net spot; Supabase `9` allowed `+60.2` spot / `+4.2` option).
2. **`ER30` Morning Warmup (`len(closes) < 30`):**
   - **Option A (Recommended):** Compute `ER` on available intraday closes (`2 <= len <= 30`) so early-morning `09:30–09:43` trend breakouts are not silently blocked by buffer length.
   - **Option B:** Strictly require all `30` bars (`len == 30`, effectively gating entries before `09:44`).
3. **`allow_signal=True` Gate Block State Reset:**
   - **Option A (Recommended):** If a pullback resumption is blocked by Gates 1–4, drop the pullback (`in_pullback = False`, `pullback_candles = 0`) while keeping `armed = True` and the leg **unlocked**, so if market conditions improve later in the *same* EMA9/15 leg, the next clean EMA15 pullback can trigger once.
   - **Option B:** Wipe `self.state = None` (requiring another `continuation_regime_min_candles` of alignment before re-arming).

---

## 5. Acceptance Criteria

- Existing and new unit tests pass (`python3 -m pytest tests/ -q`), including updated unit tests reflecting the 5 gates and legacy tests adjusted where synthetic fixtures intentionally tested removed behavior (e.g., `test_allows_counter_vwap_afternoon_recovery`).
- `EXPIRY_CONFIG` and `NON_EXPIRY_CONFIG` inherit/define explicit continuation gate settings with `continuation_enabled=True`.
- `CHANGELOG.md`, `docs/Ares Build Log.md`, and Obsidian vault synced upon implementation & PR submission to `staging`.
